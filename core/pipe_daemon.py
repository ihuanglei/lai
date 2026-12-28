"""Local shared Colab pipe daemon (127.0.0.1 NDJSON multiplexer).

Holds a single persistent `colab ssh` connection per Colab session so multiple local
frontends (TUI, Feishu/chat connectors, CLI) share the same tunnel safely without
competing SSH sessions.
"""

from __future__ import annotations

import argparse
import collections
import contextlib
import importlib
import json
import os
import secrets
import socket
import socketserver
import subprocess
import sys
import threading
import time
from collections.abc import Generator, Iterator
from pathlib import Path
from typing import Any, Protocol

from core.scheduler import SchedulerService
from core.workspace import PROJECT_ROOT, get_workspace_dir

_DEFAULT_TIMEOUT = 15.0


class ConnectorPlugin(Protocol):
    """Abstract plugin contract bridging optional chat connectors into `lai-daemon`."""

    def list_platforms(self) -> list[str]: ...

    def create(
        self,
        platform: str,
        *,
        session_name: str,
        remote_dir: str,
        think: bool = True,
    ) -> Any: ...

    def send_message(self, platform: str, text: str, target: str = "") -> dict[str, Any]: ...


_CONNECTOR_PLUGIN: ConnectorPlugin | None = None


def register_connector_plugin(plugin: ConnectorPlugin) -> None:
    """Register the optional chat connector plugin used by `PipeDaemonServer`."""
    global _CONNECTOR_PLUGIN
    _CONNECTOR_PLUGIN = plugin


def _load_optional_daemon_plugins() -> None:
    """Load optional external daemon plugin modules (defaults to `connectors.manager`)."""
    raw = os.getenv("LAI_DAEMON_PLUGINS", "connectors.manager").strip()
    for mod_name in (m.strip() for m in raw.split(",") if m.strip()):
        try:
            importlib.import_module(mod_name)
        except Exception:
            pass


@contextlib.contextmanager
def _daemon_start_lock(session: str) -> Generator[None, None, None]:
    """Cross-process file lock preventing concurrent clients from spawning duplicate daemons."""
    safe = "".join(ch if (ch.isalnum() or ch in ("-", "_")) else "_" for ch in (session or "lai"))
    lock_path = get_workspace_dir() / f"pipe_{safe}.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        yield
        return
    import fcntl

    with open(lock_path, "a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _state_file(session: str) -> Path:
    safe = "".join(ch if (ch.isalnum() or ch in ("-", "_")) else "_" for ch in (session or "lai"))
    d = get_workspace_dir()
    d.mkdir(parents=True, exist_ok=True)
    return d / f"pipe_{safe}.json"


def _log_file(session: str) -> Path:
    safe = "".join(ch if (ch.isalnum() or ch in ("-", "_")) else "_" for ch in (session or "lai"))
    d = get_workspace_dir() / "logs"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"pipe_{safe}.log"


def _services_state_file(session: str) -> Path:
    safe = "".join(ch if (ch.isalnum() or ch in ("-", "_")) else "_" for ch in (session or "lai"))
    d = get_workspace_dir()
    d.mkdir(parents=True, exist_ok=True)
    return d / f"daemon_services_{safe}.json"


def read_desired_services(session: str) -> dict[str, dict[str, Any]]:
    """Return persisted desired daemon connector services `{svc_name: options}`."""
    path = _services_state_file(session)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {
                str(k): (v if isinstance(v, dict) else {})
                for k, v in data.items()
                if str(k).startswith("connector:")
            }
    except Exception:
        pass
    return {}


def _write_desired_services(session: str, services: dict[str, dict[str, Any]]) -> None:
    try:
        path = _services_state_file(session)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(services, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except Exception:
        pass


def read_daemon_info(session: str) -> dict[str, Any] | None:
    """Read local pipe daemon connection metadata (`pid`, `port`, `token`) if present."""
    path = _state_file(session)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("port") and data.get("token"):
            return data
    except Exception:
        pass
    return None


def _write_daemon_info(session: str, info: dict[str, Any]) -> Path:
    path = _state_file(session)
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        path.write_text(json.dumps(info, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    else:
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(info, fh, ensure_ascii=False, indent=2)
                fh.write("\n")
        finally:
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
    return path


def _remove_daemon_info(session: str, expected_pid: int | None = None) -> None:
    path = _state_file(session)
    if not path.is_file():
        return
    if expected_pid is not None:
        cur = read_daemon_info(session)
        if cur and cur.get("pid") != expected_pid:
            return
    try:
        path.unlink()
    except OSError:
        pass


def is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            res = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                capture_output=True,
                text=True,
                timeout=3,
            )
            return str(pid) in res.stdout
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def ping_daemon(info: dict[str, Any], *, connect_remote: bool = False, timeout: float = 2.0) -> dict[str, Any] | None:
    """Ping a running local pipe daemon. Returns the JSON response dict, or None if unreachable."""
    sock_timeout = (timeout + 2.0) if connect_remote else timeout
    try:
        with socket.create_connection(("127.0.0.1", int(info["port"])), timeout=sock_timeout) as sock:
            sock.settimeout(sock_timeout)
            req = {
                "auth": info["token"],
                "cmd": "connect" if connect_remote else "ping",
                "timeout": timeout,
            }
            sock.sendall((json.dumps(req, ensure_ascii=False) + "\n").encode("utf-8"))
            with sock.makefile("r", encoding="utf-8", errors="replace") as rfile:
                line = rfile.readline()
            if not line:
                return None
            resp = json.loads(line)
            return resp if isinstance(resp, dict) else None
    except Exception:
        return None


def daemon_rpc(
    session: str,
    req: dict[str, Any],
    *,
    remote_dir: str = "/content/lai",
    auto_start: bool = False,
    timeout: float = 5.0,
) -> dict[str, Any] | None:
    """Send a single authenticated control RPC to the unified `lai-daemon`."""
    info = read_daemon_info(session)
    if (not info or not is_pid_alive(int(info.get("pid", 0)))) and auto_start:
        info = ensure_pipe_daemon(session, remote_dir, connect_remote=False, timeout=timeout)
    if not info:
        return None
    try:
        with socket.create_connection(("127.0.0.1", int(info["port"])), timeout=timeout) as sock:
            sock.settimeout(timeout)
            payload = {"auth": info["token"], **req}
            sock.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
            with sock.makefile("r", encoding="utf-8", errors="replace") as rfile:
                line = rfile.readline()
            if not line:
                return None
            resp = json.loads(line)
            return resp if isinstance(resp, dict) else None
    except Exception:
        return None


class _LockedPipeProxy:
    """Thread-safe in-process view of the daemon's single Colab pipe (never closes the shared SSH)."""

    def __init__(self, pipe: Any, lock: threading.Lock) -> None:
        self._pipe = pipe
        self._lock = lock

    @property
    def remote_model(self) -> str:
        return str(getattr(self._pipe, "remote_model", ""))

    @property
    def remote_gpu(self) -> str:
        return str(getattr(self._pipe, "remote_gpu", ""))

    def is_alive(self) -> bool:
        return bool(self._pipe.is_alive())

    def connect(self, progress_runner: Any = None, timeout: float | None = 15.0) -> None:
        with self._lock:
            self._pipe.connect(timeout=timeout)

    def request_status(self, progress_runner: Any = None) -> str:
        with self._lock:
            return str(self._pipe.request_status())

    def stream_chat(self, payload: dict[str, Any], progress_runner: Any = None) -> Iterator[dict[str, Any]]:
        with self._lock:
            yield from self._pipe.stream_chat(payload)

    def close(self) -> None:
        # Never close the shared SSH pipe when an individual service stops.
        return None


class _ManagedConnectorService:
    """Isolated supervisor wrapper running a chat connector inside the unified `lai-daemon`."""

    def __init__(
        self,
        name: str,
        factory: Any,
        *,
        log_buf: collections.deque[str],
    ) -> None:
        self.name = name
        self._factory = factory
        self._log_buf = log_buf
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._instance: Any = None
        self.last_error: str = ""

    def _log(self, line: str) -> None:
        ts = time.strftime("%H:%M:%S")
        self._log_buf.append(f"[{ts}] {line}")

    def is_running(self) -> bool:
        t = self._thread
        return t is not None and t.is_alive()

    def status(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "running": self.is_running(),
            "last_error": self.last_error,
        }

    def start(self, options: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            if self.is_running():
                return {"status": "already_running", "name": self.name}
            self.last_error = ""
            try:
                inst = self._factory(options)
            except Exception as exc:
                self.last_error = str(exc)
                self._log(f"Init error: {exc}")
                return {"status": "failed", "error": str(exc)}

            self._instance = inst
            started_err: list[str] = []

            def _runner() -> None:
                self._log(f"Starting service `{self.name}`...")
                try:
                    inst.run_forever()
                except Exception as exc:
                    self.last_error = str(exc)
                    started_err.append(str(exc))
                    self._log(f"Service error: {exc}")
                finally:
                    self._log(f"Service `{self.name}` exited.")

            self._thread = threading.Thread(
                target=_runner,
                daemon=True,
                name=f"lai-svc-{self.name}",
            )
            self._thread.start()

        time.sleep(0.35)
        if not self.is_running() and started_err:
            return {"status": "failed", "error": started_err[-1]}
        return {"status": "started", "name": self.name}

    def stop(self) -> dict[str, Any]:
        with self._lock:
            inst = self._instance
            t = self._thread
            if not self.is_running() and inst is None:
                return {"status": "not_running", "name": self.name}
            self._instance = None
            self._thread = None
        if inst is not None and hasattr(inst, "stop"):
            try:
                inst.stop()
            except Exception as exc:
                self._log(f"Stop error: {exc}")
        if t is not None:
            t.join(timeout=2.0)
        return {"status": "stopped", "name": self.name}


class PipeDaemonServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    """Unified local `lai-daemon`: multiplexes the single Colab SSH pipe and supervises services."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        session: str,
        remote_dir: str,
        *,
        port: int = 0,
        token: str | None = None,
        pipe: Any | None = None,
        start_scheduler: bool = True,
        restore_services: bool = False,
        connector_plugin: ConnectorPlugin | None = None,
    ) -> None:
        from core.pipe import PersistentColabPipe

        self.session_name = session
        self.remote_dir = remote_dir
        self.token = token or secrets.token_hex(24)
        self.pipe = pipe if pipe is not None else PersistentColabPipe(session, remote_dir, use_daemon=False)
        self.pipe_lock = threading.Lock()
        self._locked_pipe = _LockedPipeProxy(self.pipe, self.pipe_lock)
        self._connector_plugin = connector_plugin
        self.services_lock = threading.Lock()
        self._service_logs: dict[str, collections.deque[str]] = {}
        self._connector_services: dict[str, _ManagedConnectorService] = {}

        sched_buf: collections.deque[str] = collections.deque(maxlen=200)
        self._service_logs["scheduler"] = sched_buf
        self.scheduler = SchedulerService(
            session_name=session,
            remote_dir=remote_dir,
            pipe_provider=lambda: self._locked_pipe,
            sender=self._send_via_connector_plugin,
            log_fn=lambda msg: sched_buf.append(f"[{time.strftime('%H:%M:%S')}] {msg}"),
        )
        if start_scheduler:
            self.scheduler.start()

        super().__init__(("127.0.0.1", port), _PipeRequestHandler)
        self.bound_port = int(self.server_address[1])
        if restore_services:
            threading.Thread(
                target=self._restore_desired_services,
                daemon=True,
                name="lai-svc-restore",
            ).start()

    def _restore_desired_services(self) -> None:
        for svc_name, opts in read_desired_services(self.session_name).items():
            try:
                self.start_service(svc_name, opts, persist=False)
            except Exception:
                pass

    def _active_connector_plugin(self) -> ConnectorPlugin | None:
        return self._connector_plugin or _CONNECTOR_PLUGIN

    def _send_via_connector_plugin(self, platform: str, text: str, target: str) -> dict[str, Any]:
        """Dispatch outbound messages through the registered connector plugin."""
        plugin = self._active_connector_plugin()
        if plugin is None:
            raise RuntimeError("No chat connector plugin is registered in lai-daemon.")
        return plugin.send_message(platform=platform, text=text, target=target)

    def _get_or_create_connector_service(self, platform: str) -> _ManagedConnectorService:
        key = f"connector:{platform}"
        with self.services_lock:
            svc = self._connector_services.get(key)
            if svc is not None:
                return svc
            buf = self._service_logs.setdefault(key, collections.deque(maxlen=200))

            def _factory(opts: dict[str, Any]) -> Any:
                plugin = self._active_connector_plugin()
                if plugin is None:
                    raise RuntimeError("No chat connector plugin is registered in lai-daemon.")
                conn = plugin.create(
                    platform,
                    session_name=str(opts.get("session_name") or self.session_name),
                    remote_dir=str(opts.get("remote_dir") or self.remote_dir),
                    think=bool(opts.get("think", True)),
                )
                # Provide the in-process locked Colab pipe proxy only when the active model uses the local daemon
                if hasattr(conn, "bridge") and hasattr(conn.bridge, "set_local_daemon_pipe_provider"):
                    conn.bridge.set_local_daemon_pipe_provider(lambda: self._locked_pipe)
                return conn

            svc = _ManagedConnectorService(key, _factory, log_buf=buf)
            self._connector_services[key] = svc
            return svc

    def list_services_status(self) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = [
            {
                "name": "pipe",
                "running": self.pipe.is_alive(),
                "model": getattr(self.pipe, "remote_model", ""),
                "gpu": getattr(self.pipe, "remote_gpu", ""),
            },
            self.scheduler.status(),
        ]
        seen: set[str] = set()
        with self.services_lock:
            for key, svc in self._connector_services.items():
                items.append(svc.status())
                seen.add(key)
        plugin = self._active_connector_plugin()
        if plugin is not None:
            try:
                for pname in plugin.list_platforms():
                    key = f"connector:{pname}"
                    if key not in seen:
                        items.append({"name": key, "running": False, "last_error": ""})
                        seen.add(key)
            except Exception:
                pass
        return items

    def start_service(
        self,
        name: str,
        options: dict[str, Any] | None = None,
        *,
        persist: bool = True,
    ) -> dict[str, Any]:
        opts = options or {}
        if name == "scheduler":
            started = self.scheduler.start()
            return {"status": "started" if started else "already_running", "name": "scheduler"}
        if name.startswith("connector:"):
            platform = name.split(":", 1)[1].strip().lower()
            svc = self._get_or_create_connector_service(platform)
            res = svc.start(opts)
            if persist and res.get("status") in ("started", "already_running"):
                desired = read_desired_services(self.session_name)
                desired[name] = dict(opts)
                _write_desired_services(self.session_name, desired)
            return res
        return {"status": "unknown", "error": f"Unknown service: {name}"}

    def stop_service(self, name: str, *, persist: bool = True) -> dict[str, Any]:
        if name == "scheduler":
            stopped = self.scheduler.stop()
            return {"status": "stopped" if stopped else "not_running", "name": "scheduler"}
        if name == "pipe":
            with self.pipe_lock:
                self.pipe.close()
            return {"status": "stopped", "name": "pipe"}
        if name.startswith("connector:"):
            if persist:
                desired = read_desired_services(self.session_name)
                if name in desired:
                    desired.pop(name, None)
                    _write_desired_services(self.session_name, desired)
            with self.services_lock:
                svc = self._connector_services.get(name)
            if svc is None:
                return {"status": "not_running", "name": name}
            return svc.stop()
        return {"status": "unknown", "error": f"Unknown service: {name}"}

    def get_service_logs(self, name: str, lines: int = 30) -> str:
        buf = self._service_logs.get(name)
        if not buf:
            return ""
        return "\n".join(list(buf)[-max(1, lines) :])

    def _send_line(self, wfile: Any, obj: dict[str, Any]) -> None:
        wfile.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
        wfile.flush()

    def close_all(self) -> None:
        try:
            self.scheduler.stop()
        except Exception:
            pass
        with self.services_lock:
            svcs = list(self._connector_services.values())
        for svc in svcs:
            try:
                svc.stop()
            except Exception:
                pass
        try:
            self.pipe.close()
        except Exception:
            pass
        try:
            self.server_close()
        except Exception:
            pass


class _PipeRequestHandler(socketserver.StreamRequestHandler):
    server: PipeDaemonServer  # type: ignore[assignment]

    def handle(self) -> None:
        raw = self.rfile.readline()
        if not raw:
            return
        try:
            req = json.loads(raw.decode("utf-8", errors="replace"))
        except json.JSONDecodeError:
            self.server._send_line(self.wfile, {"type": "error", "message": "Invalid JSON request"})
            return

        if not isinstance(req, dict) or req.get("auth") != self.server.token:
            self.server._send_line(self.wfile, {"type": "error", "message": "Unauthorized"})
            return

        cmd = str(req.get("cmd", ""))
        if cmd == "ping":
            self.server._send_line(
                self.wfile,
                {
                    "type": "pong",
                    "alive": self.server.pipe.is_alive(),
                    "model": getattr(self.server.pipe, "remote_model", ""),
                    "gpu": getattr(self.server.pipe, "remote_gpu", ""),
                    "session": self.server.session_name,
                },
            )
            return

        if cmd == "shutdown":
            self.server._send_line(self.wfile, {"type": "bye"})
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return

        if cmd == "svc_list":
            self.server._send_line(
                self.wfile,
                {"type": "services", "pid": os.getpid(), "services": self.server.list_services_status()},
            )
            return

        if cmd == "svc_start":
            name = str(req.get("name", ""))
            opts = req.get("options") if isinstance(req.get("options"), dict) else {}
            res = self.server.start_service(name, opts)
            self.server._send_line(self.wfile, {"type": "svc_result", "pid": os.getpid(), **res})
            return

        if cmd == "svc_stop":
            name = str(req.get("name", ""))
            res = self.server.stop_service(name)
            self.server._send_line(self.wfile, {"type": "svc_result", "pid": os.getpid(), **res})
            return

        if cmd == "svc_logs":
            name = str(req.get("name", ""))
            lines = int(req.get("lines", 30))
            self.server._send_line(
                self.wfile,
                {"type": "svc_logs", "text": self.server.get_service_logs(name, lines=lines)},
            )
            return

        if cmd == "connect":
            timeout = req.get("timeout", _DEFAULT_TIMEOUT)
            with self.server.pipe_lock:
                try:
                    self.server.pipe.connect(timeout=timeout)
                    self.server._send_line(
                        self.wfile,
                        {
                            "type": "ready",
                            "model": getattr(self.server.pipe, "remote_model", ""),
                            "gpu": getattr(self.server.pipe, "remote_gpu", ""),
                        },
                    )
                except Exception as exc:
                    self.server._send_line(self.wfile, {"type": "error", "message": str(exc)})
            return

        if cmd == "status":
            with self.server.pipe_lock:
                try:
                    text = self.server.pipe.request_status()
                    self.server._send_line(self.wfile, {"type": "status", "text": text})
                except Exception as exc:
                    self.server._send_line(self.wfile, {"type": "error", "message": str(exc)})
            return

        if cmd == "chat":
            payload = req.get("payload")
            if not isinstance(payload, dict):
                self.server._send_line(self.wfile, {"type": "error", "message": "Missing chat payload"})
                return
            with self.server.pipe_lock:
                client_gone = False
                try:
                    for ev in self.server.pipe.stream_chat(payload):
                        if client_gone:
                            # Keep draining until `done`/`error` so the shared SSH stream
                            # stays aligned and never leaks stale tokens to the next client.
                            continue
                        try:
                            self.server._send_line(self.wfile, ev)
                        except (BrokenPipeError, ConnectionResetError, OSError):
                            client_gone = True
                except Exception as exc:
                    if not client_gone:
                        try:
                            self.server._send_line(self.wfile, {"type": "error", "message": str(exc)})
                        except OSError:
                            pass
            return

        self.server._send_line(self.wfile, {"type": "error", "message": f"Unknown command: {cmd}"})


def ensure_pipe_daemon(
    session: str,
    remote_dir: str = "/content/lai",
    *,
    connect_remote: bool = True,
    timeout: float = _DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """Ensure the shared local pipe daemon is running (and optionally connected to Colab).

    Returns `{pid, port, token, model, session, remote_dir}`.
    """
    # Fast path without lock if daemon is already alive and ready
    info = read_daemon_info(session)
    if info and is_pid_alive(int(info.get("pid", 0))):
        pong = ping_daemon(info, connect_remote=False, timeout=1.5)
        if pong and pong.get("type") == "pong" and (not connect_remote or pong.get("alive")):
            return {**info, "model": str(pong.get("model", "")), "gpu": str(pong.get("gpu", ""))}

    with _daemon_start_lock(session):
        info = read_daemon_info(session)
        if info and is_pid_alive(int(info.get("pid", 0))):
            pong = ping_daemon(info, connect_remote=False, timeout=1.5)
            if pong and pong.get("type") == "pong":
                if not connect_remote or pong.get("alive"):
                    return {**info, "model": str(pong.get("model", "")), "gpu": str(pong.get("gpu", ""))}
                resp = ping_daemon(info, connect_remote=True, timeout=timeout)
                if resp and resp.get("type") == "ready":
                    return {**info, "model": str(resp.get("model", "")), "gpu": str(resp.get("gpu", ""))}
                if resp and resp.get("type") == "error":
                    raise RuntimeError(str(resp.get("message", "Remote connection failed")))

        # Spawn a detached background pipe daemon process
        _remove_daemon_info(session)
        log_path = _log_file(session)
        cmd = [
            sys.executable,
            "-m",
            "core.pipe_daemon",
            "serve",
            "--session",
            session,
            "--remote-dir",
            remote_dir,
        ]
        env = dict(os.environ)
        env["PYTHONPATH"] = (
            f"{PROJECT_ROOT}{os.pathsep}{env['PYTHONPATH']}"
            if env.get("PYTHONPATH")
            else str(PROJECT_ROOT)
        )
        popen_kwargs: dict[str, Any] = {
            "cwd": str(PROJECT_ROOT),
            "env": env,
            "stdin": subprocess.DEVNULL,
        }
        if os.name == "nt":
            flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
                subprocess, "CREATE_NEW_PROCESS_GROUP", 0
            )
            popen_kwargs["creationflags"] = flags
        else:
            popen_kwargs["start_new_session"] = True

        with open(log_path, "a", encoding="utf-8") as log_fh:
            popen_kwargs["stdout"] = log_fh
            popen_kwargs["stderr"] = log_fh
            subprocess.Popen(cmd, **popen_kwargs)

        # Wait up to 4s for the local daemon socket to become ready
        deadline = time.monotonic() + min(4.0, max(2.0, timeout))
        started_info: dict[str, Any] | None = None
        while time.monotonic() < deadline:
            cand = read_daemon_info(session)
            if cand and is_pid_alive(int(cand.get("pid", 0))):
                pong = ping_daemon(cand, connect_remote=False, timeout=0.8)
                if pong and pong.get("type") == "pong":
                    started_info = cand
                    break
            time.sleep(0.08)

        if started_info is None:
            raise RuntimeError(f"Local pipe daemon failed to start (see {log_path})")

        if not connect_remote:
            return {**started_info, "model": "", "gpu": ""}

        resp = ping_daemon(started_info, connect_remote=True, timeout=timeout)
        if resp and resp.get("type") == "ready":
            return {**started_info, "model": str(resp.get("model", "")), "gpu": str(resp.get("gpu", ""))}
        err = resp.get("message", "Remote connection failed") if resp else "Pipe daemon timed out"
        raise RuntimeError(str(err))


def stop_pipe_daemon(session: str) -> bool:
    """Gracefully stop the shared local pipe daemon for `session` and wait for exit."""
    info = read_daemon_info(session)
    if not info:
        return False
    pid = int(info.get("pid", 0))
    try:
        with socket.create_connection(("127.0.0.1", int(info["port"])), timeout=1.5) as sock:
            req = {"auth": info["token"], "cmd": "shutdown"}
            sock.sendall((json.dumps(req) + "\n").encode("utf-8"))
            sock.recv(256)
    except Exception:
        if pid > 0 and is_pid_alive(pid):
            try:
                os.kill(pid, 15)
            except OSError:
                pass

    # Wait for the old daemon (and its child `colab ssh` process) to terminate so
    # an immediate restart does not collide with an already-active Colab SSH session.
    if pid > 0 and pid != os.getpid():
        deadline = time.monotonic() + 4.0
        sent_term = False
        while is_pid_alive(pid) and time.monotonic() < deadline:
            if not sent_term and time.monotonic() > deadline - 1.5:
                sent_term = True
                try:
                    os.kill(pid, 15)
                except OSError:
                    break
            time.sleep(0.08)
        if is_pid_alive(pid):
            try:
                os.kill(pid, 9)
            except OSError:
                pass
            time.sleep(0.1)

    _remove_daemon_info(session)
    return True


def _serve_forever(session: str, remote_dir: str) -> int:
    _load_optional_daemon_plugins()
    server = PipeDaemonServer(session=session, remote_dir=remote_dir, restore_services=True)
    pid = os.getpid()
    _write_daemon_info(
        session,
        {
            "pid": pid,
            "port": server.bound_port,
            "token": server.token,
            "session": session,
            "remote_dir": remote_dir,
        },
    )
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.close_all()
        _remove_daemon_info(session, expected_pid=pid)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Shared local Colab SSH pipe daemon.")
    parser.add_argument("action", choices=["serve", "start", "stop", "status"])
    parser.add_argument("-s", "--session", default=os.getenv("LAI_SESSION", "lai"))
    parser.add_argument("--remote-dir", default="/content/lai")
    parser.add_argument("--timeout", type=float, default=15.0)
    args = parser.parse_args(argv)

    if args.action == "serve":
        return _serve_forever(args.session, args.remote_dir)
    if args.action == "start":
        try:
            info = ensure_pipe_daemon(
                args.session,
                args.remote_dir,
                connect_remote=True,
                timeout=args.timeout,
            )
            print(f"[lai] Shared Colab pipe ready (pid={info['pid']}, model={info.get('model') or '-'})")
            return 0
        except Exception as exc:
            print(f"[lai] Failed to start shared pipe: {exc}", file=sys.stderr)
            return 1
    if args.action == "stop":
        stopped = stop_pipe_daemon(args.session)
        print(f"[lai] Shared pipe {'stopped' if stopped else 'was not running'}.")
        return 0
    if args.action == "status":
        info = read_daemon_info(args.session)
        pong = ping_daemon(info, connect_remote=False, timeout=1.5) if info else None
        if info and pong and pong.get("type") == "pong":
            print(
                f"[lai] Shared pipe running (pid={info['pid']}, port={info['port']}, "
                f"ssh_alive={pong.get('alive')}, model={pong.get('model') or '-'})"
            )
            return 0
        print("[lai] Shared pipe is not running.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
