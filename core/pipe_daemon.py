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
import signal
import socket
import socketserver
import subprocess
import sys
import threading
import time
from collections.abc import Generator, Iterator
from pathlib import Path
from typing import Any, Protocol

from core.fs import atomic_write_json, file_lock
from core.logging import append_error_log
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
        except Exception as exc:
            from core.session import append_error_log

            append_error_log("daemon.plugins", f"Failed to load plugin `{mod_name}`: {exc}")


@contextlib.contextmanager
def _daemon_start_lock(session: str) -> Generator[None, None, None]:
    """Cross-process file lock preventing concurrent clients from spawning duplicate daemons."""
    safe = "".join(ch if (ch.isalnum() or ch in ("-", "_")) else "_" for ch in (session or "lai"))
    lock_path = get_workspace_dir() / f"pipe_{safe}.lock"
    with file_lock(lock_path):
        yield


def _state_file(session: str) -> Path:
    safe = "".join(ch if (ch.isalnum() or ch in ("-", "_")) else "_" for ch in (session or "lai"))
    d = get_workspace_dir()
    d.mkdir(parents=True, exist_ok=True)
    return d / f"pipe_{safe}.json"


def daemon_log_file(session: str) -> Path:
    """Return the sanitized daemon log file path for `session`."""
    safe = "".join(ch if (ch.isalnum() or ch in ("-", "_")) else "_" for ch in (session or "lai"))
    d = get_workspace_dir() / "logs"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"pipe_{safe}.log"


_log_file = daemon_log_file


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
        atomic_write_json(_services_state_file(session), services)
    except Exception as exc:
        append_error_log("daemon.services_state", f"Failed to write desired services: {exc}")


def remove_desired_service(session: str, name: str) -> bool:
    """Remove a persisted desired service entry directly (safe even when daemon is stopped)."""
    key = name.strip().lower()
    path = _services_state_file(session)
    with file_lock(path.with_suffix(".lock")):
        desired = read_desired_services(session)
        matched = [k for k in desired if k.lower() == key]
        if not matched:
            return False
        for k in matched:
            desired.pop(k, None)
        _write_desired_services(session, desired)
        return True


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
    return atomic_write_json(_state_file(session), info, mode=0o600)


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
    """Thread-safe in-process view of the daemon's shared pipe (never closes the underlying tunnel)."""

    def __init__(self, pipe: Any, lock: threading.Lock) -> None:
        self._pipe = pipe
        self._lock = lock

    @property
    def provider(self) -> str:
        return str(getattr(self._pipe, "provider", "colab"))

    @property
    def profile_name(self) -> str:
        return str(getattr(self._pipe, "profile_name", self.provider))

    @property
    def remote_model(self) -> str:
        return str(getattr(self._pipe, "remote_model", ""))

    @property
    def remote_gpu(self) -> str:
        return str(getattr(self._pipe, "remote_gpu", ""))

    @property
    def ctx_size(self) -> int:
        return int(getattr(self._pipe, "ctx_size", 0) or 0)

    @property
    def is_closed(self) -> bool:
        return bool(getattr(self._pipe, "is_closed", False))

    @property
    def short_name(self) -> str:
        if hasattr(self._pipe, "short_name"):
            return str(self._pipe.short_name)
        return self.remote_model or self.profile_name

    def display_label(self, *, connected: bool = False) -> str:
        if hasattr(self._pipe, "display_label"):
            return str(self._pipe.display_label(connected=connected))
        return f"Colab ({getattr(self._pipe, 'session', 'lai')})"

    def display_model(self, *, connected: bool = False) -> str:
        if hasattr(self._pipe, "display_model"):
            return str(self._pipe.display_model(connected=connected))
        return self.remote_model

    def offline_hint(self, error: str = "") -> str:
        if hasattr(self._pipe, "offline_hint"):
            return str(self._pipe.offline_hint(error))
        return ""

    def usage_summary(self, progress_runner: Any = None) -> str | None:
        if hasattr(self._pipe, "usage_summary"):
            return self._pipe.usage_summary(progress_runner=progress_runner)
        return None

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
            gen = self._pipe.stream_chat(payload)
            finished = False
            try:
                for ev in gen:
                    if ev.get("type") in ("done", "error"):
                        finished = True
                    yield ev
            finally:
                if not finished:
                    # Reset the shared pipe if a consumer aborts mid-stream so stale tokens never leak.
                    try:
                        self._pipe.close()
                    except Exception:
                        pass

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
        log_lock: threading.Lock | None = None,
    ) -> None:
        self.name = name
        self._factory = factory
        self._log_buf = log_buf
        self._log_lock = log_lock if log_lock is not None else threading.Lock()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._instance: Any = None
        self._generation: int = 0
        self.last_error: str = ""

    def _log(self, line: str) -> None:
        ts = time.strftime("%H:%M:%S")
        with self._log_lock:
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

            self._generation += 1
            my_gen = self._generation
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
        with self._lock:
            if self._generation != my_gen:
                return {"status": "stopped", "name": self.name}
            still_running = self.is_running()
        if not still_running and started_err:
            return {"status": "failed", "error": started_err[-1]}
        return {"status": "started", "name": self.name}

    def stop(self) -> dict[str, Any]:
        with self._lock:
            inst = self._instance
            t = self._thread
            if not self.is_running() and inst is None:
                return {"status": "not_running", "name": self.name}
            self._generation += 1
            self._instance = None
        if inst is not None and hasattr(inst, "stop"):
            try:
                inst.stop()
            except Exception as exc:
                self._log(f"Stop error: {exc}")
        if t is not None:
            t.join(timeout=3.0)
            with self._lock:
                if self._thread is t and not t.is_alive():
                    self._thread = None
                elif t.is_alive():
                    return {"status": "stopping", "name": self.name}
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
        self.session_name = session
        self.remote_dir = remote_dir
        self.token = token or secrets.token_hex(24)
        self._pipe: Any | None = pipe
        self._pipe_init_lock = threading.Lock()
        self.pipe_lock = threading.Lock()
        self._locked_pipe_cache: _LockedPipeProxy | None = (
            _LockedPipeProxy(pipe, self.pipe_lock) if pipe is not None else None
        )
        self._connector_plugin = connector_plugin
        self.services_lock = threading.Lock()
        self._log_lock = threading.Lock()
        self._service_logs: dict[str, collections.deque[str]] = {}
        self._connector_services: dict[str, _ManagedConnectorService] = {}

        sched_buf: collections.deque[str] = collections.deque(maxlen=200)
        self._service_logs["scheduler"] = sched_buf

        def _sched_log(msg: str) -> None:
            with self._log_lock:
                sched_buf.append(f"[{time.strftime('%H:%M:%S')}] {msg}")

        self.scheduler = SchedulerService(
            session_name=session,
            remote_dir=remote_dir,
            pipe_provider=self._get_locked_pipe,
            sender=self._send_via_connector_plugin,
            agent_runner=self._run_scheduled_agent_turn,
            log_fn=_sched_log,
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
            except Exception as exc:
                append_error_log("daemon.restore", f"Failed to restore `{svc_name}`: {exc}")

    @property
    def pipe(self) -> Any:
        """Lazily instantiate the underlying Colab SSH pipe only when requested."""
        if self._pipe is None:
            with self._pipe_init_lock:
                if self._pipe is None:
                    from core.pipe import PersistentColabPipe

                    self._pipe = PersistentColabPipe(
                        self.session_name, self.remote_dir, use_daemon=False
                    )
        return self._pipe

    def _get_locked_pipe(self) -> _LockedPipeProxy:
        if self._locked_pipe_cache is None:
            with self._pipe_init_lock:
                if self._locked_pipe_cache is None:
                    self._locked_pipe_cache = _LockedPipeProxy(self.pipe, self.pipe_lock)
        return self._locked_pipe_cache

    def _run_scheduled_agent_turn(self, prompt: str) -> str:
        """Execute a scheduled `agent` task using the active model backend."""
        from core.backends import get_active_model_name, resolve_model_target
        from core.engine import AgentEngine
        from core.hooks import default_hooks
        from core.protocols import HeadlessUIAdapter
        from core.session import ChatSession

        sess = ChatSession(
            session=self.session_name,
            remote_dir=self.remote_dir,
            think=False,
            persist=False,
        )
        try:
            resolved = resolve_model_target(get_active_model_name())
            active_spec = resolved[0] if resolved is not None else None
            if active_spec and active_spec.uses_local_daemon:
                sess.remote_pipe = self._get_locked_pipe()
            ui = HeadlessUIAdapter(auto_approve=False)
            engine = AgentEngine(sess, ui, hooks=default_hooks(interactive=False))
            return engine.run_turn(prompt)
        finally:
            sess.close()

    def _active_connector_plugin(self) -> ConnectorPlugin | None:
        return self._connector_plugin or _CONNECTOR_PLUGIN

    def _resolve_default_platform(self, plugin: ConnectorPlugin) -> str:
        with self.services_lock:
            for key, svc in self._connector_services.items():
                if key.startswith("connector:") and svc.is_running():
                    return key.split(":", 1)[1]
        for entry in plugin.list_platforms() or []:
            if isinstance(entry, str) and entry.strip():
                return entry.strip().lower()
            if isinstance(entry, dict) and entry.get("platform"):
                return str(entry["platform"]).strip().lower()
        raise RuntimeError("No chat connector platform available in lai-daemon.")

    def _send_via_connector_plugin(self, platform: str, text: str, target: str) -> dict[str, Any]:
        """Dispatch outbound messages via a live running connector if available, else the plugin."""
        plugin = self._active_connector_plugin()
        if plugin is None:
            raise RuntimeError("No chat connector plugin is registered in lai-daemon.")
        resolved_platform = (platform or "").strip().lower() or self._resolve_default_platform(plugin)
        # Prefer the live in-process connector instance so single-connection WebSocket bots
        # (e.g. WeCom AI Bot) reuse their open tunnel instead of kicking off the active session.
        with self.services_lock:
            svc = self._connector_services.get(f"connector:{resolved_platform}")
            live_inst = getattr(svc, "_instance", None) if (svc is not None and svc.is_running()) else None
        if live_inst is not None and hasattr(live_inst, "send_message"):
            resolved_target = (target or "").strip() or (
                live_inst.default_target() if hasattr(live_inst, "default_target") else ""
            )
            if resolved_target:
                msg_id = live_inst.send_message(resolved_target, text)
                return {
                    "status": "sent",
                    "platform": resolved_platform,
                    "target": resolved_target,
                    "message_id": msg_id,
                }
        return plugin.send_message(platform=resolved_platform, text=text, target=target)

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
                # Provide the in-process locked pipe proxy lazily only when the active model uses the local daemon
                if hasattr(conn, "bridge") and hasattr(conn.bridge, "set_local_daemon_pipe_provider"):
                    conn.bridge.set_local_daemon_pipe_provider(self._get_locked_pipe)
                return conn

            svc = _ManagedConnectorService(key, _factory, log_buf=buf, log_lock=self._log_lock)
            self._connector_services[key] = svc
            return svc

    def list_services_status(self) -> list[dict[str, Any]]:
        p = self._pipe
        items: list[dict[str, Any]] = [
            {
                "name": "pipe",
                "running": bool(p is not None and p.is_alive()),
                "model": getattr(p, "remote_model", "") if p is not None else "",
                "gpu": getattr(p, "remote_gpu", "") if p is not None else "",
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
            norm_name = f"connector:{platform}"
            svc = self._get_or_create_connector_service(platform)
            res = svc.start(opts)
            if persist and res.get("status") in ("started", "already_running"):
                state_path = _services_state_file(self.session_name)
                with self.services_lock, file_lock(state_path.with_suffix(".lock")):
                    desired = read_desired_services(self.session_name)
                    desired[norm_name] = dict(opts)
                    _write_desired_services(self.session_name, desired)
            return res
        return {"status": "unknown", "error": f"Unknown service: {name}"}

    def stop_service(self, name: str, *, persist: bool = True) -> dict[str, Any]:
        if name == "scheduler":
            stopped = self.scheduler.stop()
            return {"status": "stopped" if stopped else "not_running", "name": "scheduler"}
        if name == "pipe":
            # Close without acquiring `pipe_lock` so stopping a stuck/draining stream never deadlocks.
            if self._pipe is not None:
                self._pipe.close()
            return {"status": "stopped", "name": "pipe"}
        if name.startswith("connector:"):
            platform = name.split(":", 1)[1].strip().lower()
            norm_name = f"connector:{platform}"
            state_path = _services_state_file(self.session_name)
            with self.services_lock:
                if persist:
                    with file_lock(state_path.with_suffix(".lock")):
                        desired = read_desired_services(self.session_name)
                        matched = [k for k in desired if k.lower() == norm_name]
                        if matched:
                            for k in matched:
                                desired.pop(k, None)
                            _write_desired_services(self.session_name, desired)
                svc = self._connector_services.get(norm_name)
            if svc is None:
                return {"status": "not_running", "name": norm_name}
            return svc.stop()
        return {"status": "unknown", "error": f"Unknown service: {name}"}

    def get_service_logs(self, name: str, lines: int = 30) -> str:
        norm = name.strip().lower() if name.startswith("connector:") else name
        buf = self._service_logs.get(norm)
        if not buf:
            return ""
        with self._log_lock:
            snap = list(buf)
        return "\n".join(snap[-max(1, lines) :])

    def _send_line(self, wfile: Any, obj: dict[str, Any]) -> None:
        wfile.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
        wfile.flush()

    def close_all(self) -> None:
        # Close the shared Colab SSH pipe first (if initialized) so child `colab ssh` processes exit immediately.
        if self._pipe is not None:
            try:
                self._pipe.close()
            except Exception:
                pass
        with self.services_lock:
            svcs = list(self._connector_services.values())

        stop_targets: list[Any] = [self.scheduler.stop, *(svc.stop for svc in svcs)]
        threads: list[threading.Thread] = []
        for fn in stop_targets:
            def _run(target: Any = fn) -> None:
                try:
                    target()
                except Exception:
                    pass

            th = threading.Thread(target=_run, daemon=True)
            th.start()
            threads.append(th)
        for th in threads:
            th.join(timeout=3.5)
        try:
            self.server_close()
        except Exception:
            pass


class _PipeRequestHandler(socketserver.StreamRequestHandler):
    server: PipeDaemonServer  # type: ignore[assignment]

    def handle(self) -> None:
        try:
            self.connection.settimeout(10.0)
            raw = self.rfile.readline()
            self.connection.settimeout(None)
        except OSError:
            return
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
            p = self.server._pipe
            self.server._send_line(
                self.wfile,
                {
                    "type": "pong",
                    "alive": bool(p is not None and p.is_alive()),
                    "model": getattr(p, "remote_model", "") if p is not None else "",
                    "gpu": getattr(p, "remote_gpu", "") if p is not None else "",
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
            try:
                lines = int(req.get("lines", 30))
            except (TypeError, ValueError):
                lines = 30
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
                drain_deadline = 0.0
                try:
                    for ev in self.server.pipe.stream_chat(payload):
                        if client_gone:
                            if time.monotonic() >= drain_deadline:
                                # Bound abandoned-stream drain so `pipe_lock` is not held forever.
                                try:
                                    self.server.pipe.close()
                                except Exception:
                                    pass
                                break
                            continue
                        try:
                            self.server._send_line(self.wfile, ev)
                        except (BrokenPipeError, ConnectionResetError, OSError):
                            client_gone = True
                            drain_deadline = time.monotonic() + 2.0
                except Exception as exc:
                    if not client_gone:
                        try:
                            self.server._send_line(self.wfile, {"type": "error", "message": str(exc)})
                        except OSError:
                            pass
            return

        self.server._send_line(self.wfile, {"type": "error", "message": f"Unknown command: {cmd}"})


def _terminate_pid(pid: int, *, force: bool = False) -> None:
    """Terminate a local process cross-platform."""
    if pid <= 0 or pid == os.getpid():
        return
    if os.name == "nt":
        args = ["taskkill", "/PID", str(pid), "/T"]
        if force:
            args.append("/F")
        try:
            subprocess.run(args, capture_output=True, timeout=5, check=False)
        except Exception:
            pass
        return
    sig = signal.SIGKILL if force else signal.SIGTERM
    try:
        os.kill(pid, sig)
    except OSError:
        pass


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
            old_pid = int(info.get("pid", 0))
            pong = ping_daemon(info, connect_remote=False, timeout=1.5)
            if pong and pong.get("type") == "pong":
                if not connect_remote or pong.get("alive"):
                    return {**info, "model": str(pong.get("model", "")), "gpu": str(pong.get("gpu", ""))}
                resp = ping_daemon(info, connect_remote=True, timeout=timeout)
                if resp and resp.get("type") == "ready":
                    return {**info, "model": str(resp.get("model", "")), "gpu": str(resp.get("gpu", ""))}
                err = (
                    str(resp.get("message", "Remote connection failed"))
                    if resp
                    else f"Pipe daemon timed out connecting to remote after {int(timeout)}s"
                )
                raise RuntimeError(err)
            # Existing daemon PID is alive but unresponsive: terminate it before spawning a replacement.
            _terminate_pid(old_pid, force=False)
            term_deadline = time.monotonic() + 2.0
            while is_pid_alive(old_pid) and time.monotonic() < term_deadline:
                time.sleep(0.08)
            if is_pid_alive(old_pid):
                _terminate_pid(old_pid, force=True)
                time.sleep(0.1)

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
            proc = subprocess.Popen(cmd, **popen_kwargs)

        # Wait up to 6s for the local daemon socket to become ready
        deadline = time.monotonic() + min(6.0, max(3.0, timeout))
        started_info: dict[str, Any] | None = None
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            cand = read_daemon_info(session)
            if cand and is_pid_alive(int(cand.get("pid", 0))):
                pong = ping_daemon(cand, connect_remote=False, timeout=0.8)
                if pong and pong.get("type") == "pong":
                    started_info = cand
                    break
            time.sleep(0.08)

        if started_info is None:
            if proc.poll() is None:
                _terminate_pid(proc.pid, force=True)
            _remove_daemon_info(session, expected_pid=proc.pid)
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
    with _daemon_start_lock(session):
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
                _terminate_pid(pid, force=False)

        # Wait for the old daemon (and its child `colab ssh` process) to terminate so
        # an immediate restart does not collide with an already-active Colab SSH session.
        if pid > 0 and pid != os.getpid():
            deadline = time.monotonic() + 6.0
            sent_term = False
            while is_pid_alive(pid) and time.monotonic() < deadline:
                if not sent_term and time.monotonic() > deadline - 2.0:
                    sent_term = True
                    _terminate_pid(pid, force=False)
                time.sleep(0.08)
            if is_pid_alive(pid):
                _terminate_pid(pid, force=True)
                time.sleep(0.1)

        _remove_daemon_info(session, expected_pid=pid if pid > 0 else None)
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

    def _handle_sigterm(_signum: int, _frame: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True, name="lai-sigterm-shutdown").start()

    if hasattr(signal, "SIGTERM"):
        try:
            signal.signal(signal.SIGTERM, _handle_sigterm)
        except (ValueError, OSError):
            pass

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
    # Re-enter via the canonical `core.pipe_daemon` module so plugins importing
    # `core.pipe_daemon.register_connector_plugin` share the exact same module globals.
    from core.pipe_daemon import main as _canonical_main

    raise SystemExit(_canonical_main())
