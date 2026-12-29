"""Core remote transport: reuses a single persistent `colab ssh` pipe running `infer.py --stdio`."""

from __future__ import annotations

import collections
import json
import os
import signal
import socket
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any, TypeVar

from core.i18n import t
from core.pipe_daemon import ensure_pipe_daemon, is_pid_alive, ping_daemon, read_daemon_info

T = TypeVar("T")


def _passthrough(label: str, fn: Callable[[], T]) -> T:
    return fn()


def _default_use_daemon() -> bool:
    return os.getenv("LAI_PIPE_DAEMON", "1").strip().lower() not in ("0", "false", "no", "off")


class PersistentColabPipe:
    """Reuses a single `colab ssh` connection (via local shared pipe daemon by default)."""

    def __init__(
        self,
        session: str,
        remote_dir: str = "/content/lai",
        *,
        use_daemon: bool | None = None,
    ) -> None:
        self.session = session
        self.remote_dir = remote_dir
        self.use_daemon = _default_use_daemon() if use_daemon is None else bool(use_daemon)
        self._proc: subprocess.Popen[str] | None = None
        self._daemon_info: dict[str, Any] | None = None
        self._daemon_ssh_alive: bool = False
        self._daemon_checked_at: float = 0.0
        self._lock = threading.Lock()
        self._connect_lock = threading.Lock()
        self._io_lock = threading.Lock()
        self._stderr_lock = threading.Lock()
        self._stderr_thread: threading.Thread | None = None
        self._active_socks: set[socket.socket] = set()
        self._stderr_tail: collections.deque[str] = collections.deque(maxlen=64)
        self._closed_intentionally = False
        self.remote_model: str = ""
        self.remote_gpu: str = ""

    def is_alive(self) -> bool:
        if self.use_daemon and self._proc is None:
            info = self._daemon_info
            if not info or not is_pid_alive(int(info.get("pid", 0))):
                self._daemon_ssh_alive = False
                return False
            # Re-verify remote SSH liveness via lightweight local ping every 5s
            now = time.monotonic()
            if now - self._daemon_checked_at >= 5.0:
                pong = ping_daemon(info, connect_remote=False, timeout=0.5)
                self._daemon_checked_at = now
                self._daemon_ssh_alive = bool(pong and pong.get("type") == "pong" and pong.get("alive"))
            return self._daemon_ssh_alive
        proc = self._proc
        return proc is not None and proc.poll() is None

    def _start_stderr_drain(self, proc: subprocess.Popen[str]) -> None:
        """Continuously drain stderr in a daemon thread to prevent OS pipe buffer deadlocks."""
        if proc.stderr is None:
            return
        with self._stderr_lock:
            self._stderr_tail.clear()
        stderr_pipe = proc.stderr

        def _reader() -> None:
            try:
                for line in stderr_pipe:
                    text = line.rstrip("\r\n")
                    if text:
                        with self._stderr_lock:
                            self._stderr_tail.append(text)
            except Exception:
                pass

        th = threading.Thread(target=_reader, daemon=True, name="lai-ssh-stderr")
        self._stderr_thread = th
        th.start()

    def _recent_stderr(self) -> str:
        with self._stderr_lock:
            return "\n".join(list(self._stderr_tail)).strip()

    def connect(
        self,
        progress_runner: Callable[[str, Callable[[], Any]], Any] = _passthrough,
        timeout: float | None = 15.0,
    ) -> None:
        if self.is_alive():
            return
        with self._connect_lock:
            if self.is_alive():
                return
            if self.use_daemon:
                self._closed_intentionally = False

                def _connect_daemon() -> None:
                    info = ensure_pipe_daemon(
                        self.session,
                        self.remote_dir,
                        connect_remote=True,
                        timeout=timeout if (timeout is not None and timeout > 0) else 15.0,
                    )
                    if self._closed_intentionally:
                        return
                    self._daemon_info = info
                    self._daemon_ssh_alive = True
                    self._daemon_checked_at = time.monotonic()
                    if info.get("model"):
                        self.remote_model = str(info["model"])
                    if info.get("gpu"):
                        self.remote_gpu = str(info["gpu"])

                progress_runner(t("pipe.connecting", session=self.session), _connect_daemon)
                return

            self._cleanup_proc(intentional=False)
            self._closed_intentionally = False

            def _attempt_ssh(*, force: bool, attempt_timeout: float | None) -> str | None:
                """Try one `colab ssh` connection. Returns `None` on ready, or stderr text on 429 retry."""
                cmd = ["colab", "ssh"]
                if force:
                    cmd.append("--force")
                cmd.extend(
                    [
                        "-s",
                        self.session,
                        "--",
                        f"python3 -u {self.remote_dir}/infer.py --stdio",
                    ]
                )
                popen_kwargs: dict[str, Any] = {
                    "stdin": subprocess.PIPE,
                    "stdout": subprocess.PIPE,
                    "stderr": subprocess.PIPE,
                    "text": True,
                    "encoding": "utf-8",
                    "errors": "replace",
                    "bufsize": 1,
                }
                if os.name == "nt":
                    popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                else:
                    popen_kwargs["start_new_session"] = True
                proc = subprocess.Popen(cmd, **popen_kwargs)
                with self._lock:
                    self._proc = proc
                self._start_stderr_drain(proc)

                timed_out = False

                def _on_timeout() -> None:
                    nonlocal timed_out
                    timed_out = True
                    self._kill_proc_group(proc)

                timer: threading.Timer | None = None
                if attempt_timeout is not None and attempt_timeout > 0:
                    timer = threading.Timer(attempt_timeout, _on_timeout)
                    timer.daemon = True
                    timer.start()

                try:
                    assert proc.stdout is not None
                    while True:
                        line = proc.stdout.readline()
                        if not line:
                            try:
                                proc.wait(timeout=0.5)
                            except Exception:
                                pass
                            stderr_th = self._stderr_thread
                            if stderr_th is not None:
                                stderr_th.join(timeout=0.5)
                            err = self._recent_stderr()
                            self._cleanup_proc(intentional=False)
                            if timed_out:
                                raise RuntimeError(
                                    t("pipe.connect_timeout", seconds=int(timeout or 0))
                                )
                            if "unrecognized arguments: --stdio" in err:
                                raise RuntimeError(
                                    t(
                                        "pipe.old_infer",
                                        session=self.session,
                                        remote_dir=self.remote_dir,
                                    )
                                )
                            if (
                                not force
                                and err
                                and (
                                    "Already-active SSH session" in err
                                    or "HTTP 429" in err
                                    or "--force" in err
                                )
                            ):
                                return err
                            raise RuntimeError(
                                t("pipe.connect_failed", err=err or t("pipe.unexpected_close"))
                            )
                        line = line.strip()
                        if not line.startswith("{"):
                            continue
                        try:
                            ev = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if ev.get("type") == "ready":
                            self.remote_model = str(ev.get("model", ""))
                            self.remote_gpu = str(ev.get("gpu", ""))
                            return None
                        if ev.get("type") == "error":
                            self._cleanup_proc(intentional=False)
                            raise RuntimeError(ev.get("message", t("pipe.startup_error")))
                finally:
                    if timer is not None:
                        timer.cancel()

            def _do_connect() -> None:
                started = time.monotonic()
                retry_err = _attempt_ssh(force=False, attempt_timeout=timeout)
                if retry_err is not None:
                    time.sleep(0.5)
                    remaining = (
                        max(5.0, timeout - (time.monotonic() - started))
                        if (timeout is not None and timeout > 0)
                        else timeout
                    )
                    _attempt_ssh(force=True, attempt_timeout=remaining)

            progress_runner(t("pipe.connecting", session=self.session), _do_connect)

    @staticmethod
    def _kill_proc_group(proc: subprocess.Popen[str]) -> None:
        """Kill the subprocess and any child processes (e.g. ssh tunnels) in its session."""
        if os.name != "nt" and hasattr(os, "killpg"):
            try:
                os.killpg(proc.pid, signal.SIGKILL)
                return
            except Exception:
                pass
        try:
            proc.kill()
        except Exception:
            pass

    def _cleanup_proc(self, *, intentional: bool) -> None:
        if intentional:
            self._closed_intentionally = True
        with self._lock:
            proc = self._proc
            self._proc = None
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
        except Exception:
            pass
        try:
            proc.terminate()
            proc.wait(timeout=1.5)
        except Exception:
            self._kill_proc_group(proc)
            try:
                proc.wait(timeout=1)
            except Exception:
                pass
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass

    def close(self) -> None:
        self._closed_intentionally = True
        self._daemon_info = None
        self._daemon_ssh_alive = False
        with self._lock:
            socks = list(self._active_socks)
            self._active_socks.clear()
        for sock in socks:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                sock.close()
            except Exception:
                pass
        if self._proc is not None:
            self._cleanup_proc(intentional=True)

    def _send_json(self, proc: subprocess.Popen[str], payload: dict[str, Any]) -> None:
        assert proc.stdin is not None
        proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
        proc.stdin.flush()

    def _daemon_request_lines(
        self,
        cmd: str,
        *,
        payload: dict[str, Any] | None = None,
        progress_runner: Callable[[str, Callable[[], Any]], Any] = _passthrough,
    ) -> Iterator[dict[str, Any]]:
        self._closed_intentionally = False
        for attempt in range(2):
            if self._daemon_info is None:
                self._daemon_info = read_daemon_info(self.session)
            if self._daemon_info is None or not is_pid_alive(int(self._daemon_info.get("pid", 0))):
                self.connect(progress_runner)
            info = self._daemon_info
            if not info:
                raise RuntimeError(t("pipe.disconnected"))

            req: dict[str, Any] = {"auth": info["token"], "cmd": cmd}
            if payload is not None:
                req["payload"] = payload

            got_any = False
            saw_terminal = False
            try:
                with socket.create_connection(("127.0.0.1", int(info["port"])), timeout=15.0) as sock:
                    sock.settimeout(None)
                    with self._lock:
                        if self._closed_intentionally:
                            return
                        self._active_socks.add(sock)
                    try:
                        sock.sendall((json.dumps(req, ensure_ascii=False) + "\n").encode("utf-8"))
                        with sock.makefile("r", encoding="utf-8", errors="replace") as rfile:
                            for line in rfile:
                                if self._closed_intentionally:
                                    return
                                line = line.strip()
                                if not line.startswith("{"):
                                    continue
                                try:
                                    ev = json.loads(line)
                                except json.JSONDecodeError:
                                    continue
                                got_any = True
                                if ev.get("type") in ("done", "error", "status"):
                                    saw_terminal = True
                                yield ev
                                if saw_terminal:
                                    return
                    finally:
                        with self._lock:
                            self._active_socks.discard(sock)
                    if self._closed_intentionally:
                        return
                    if not got_any:
                        raise ConnectionError(t("pipe.disconnected"))
                    if not saw_terminal:
                        raise RuntimeError(t("pipe.connection_lost", err="EOF"))
                    return
            except OSError as exc:
                if self._closed_intentionally:
                    return
                self._daemon_info = None
                if not got_any and attempt == 0:
                    continue
                raise RuntimeError(t("pipe.connection_lost", err=str(exc))) from exc

    def request_status(
        self,
        progress_runner: Callable[[str, Callable[[], Any]], Any] = _passthrough,
    ) -> str:
        self.connect(progress_runner)

        if self.use_daemon:
            def _fetch_daemon() -> str:
                for ev in self._daemon_request_lines("status", progress_runner=progress_runner):
                    if ev.get("type") == "status":
                        return str(ev.get("text", ""))
                    if ev.get("type") == "error":
                        raise RuntimeError(str(ev.get("message", t("pipe.status_failed"))))
                raise RuntimeError(t("pipe.disconnected"))

            return progress_runner(t("pipe.fetching_status"), _fetch_daemon)

        def _fetch() -> str:
            with self._io_lock:
                proc = self._proc
                if proc is None or proc.stdout is None:
                    raise RuntimeError(t("pipe.disconnected"))
                self._send_json(proc, {"cmd": "status"})
                while True:
                    line = proc.stdout.readline()
                    if not line:
                        self._cleanup_proc(intentional=False)
                        raise RuntimeError(t("pipe.disconnected"))
                    line = line.strip()
                    if not line.startswith("{"):
                        continue
                    try:
                        ev = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if ev.get("type") == "status":
                        return str(ev.get("text", ""))
                    if ev.get("type") == "error":
                        raise RuntimeError(str(ev.get("message", t("pipe.status_failed"))))

        return progress_runner(t("pipe.fetching_status"), _fetch)

    def stream_chat(
        self,
        payload: dict[str, Any],
        progress_runner: Callable[[str, Callable[[], Any]], Any] = _passthrough,
    ) -> Iterator[dict[str, Any]]:
        """Send a chat turn request and yield NDJSON events; reconnects once automatically if dropped."""
        if self.use_daemon:
            yield from self._daemon_request_lines(
                "chat", payload=payload, progress_runner=progress_runner
            )
            return

        with self._io_lock:
            for attempt in range(2):
                self.connect(progress_runner)
                proc = self._proc
                if proc is None or proc.stdout is None:
                    if self._closed_intentionally:
                        return
                    raise RuntimeError(t("pipe.write_failed"))
                try:
                    self._send_json(proc, payload)
                except (BrokenPipeError, OSError, ValueError):
                    if self._closed_intentionally:
                        return
                    self._cleanup_proc(intentional=False)
                    if attempt == 0:
                        continue
                    raise RuntimeError(t("pipe.write_failed"))

                got_any = False
                while True:
                    line = proc.stdout.readline()
                    if not line:
                        if self._closed_intentionally:
                            return
                        err = self._recent_stderr()
                        self._cleanup_proc(intentional=False)
                        if not got_any and attempt == 0:
                            break
                        raise RuntimeError(t("pipe.connection_lost", err=err or "EOF"))
                    line = line.strip()
                    if not line.startswith("{"):
                        continue
                    try:
                        ev = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    got_any = True
                    yield ev
                    if ev.get("type") in ("done", "error"):
                        return
