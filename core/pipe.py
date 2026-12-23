"""Core remote transport: reuses a single persistent `colab ssh` pipe running `infer.py --stdio`."""

from __future__ import annotations

import collections
import json
import os
import signal
import subprocess
import threading
from collections.abc import Callable, Iterator
from typing import Any, TypeVar

from core.i18n import t

T = TypeVar("T")


def _passthrough(label: str, fn: Callable[[], T]) -> T:
    return fn()


class PersistentColabPipe:
    """Reuses a single `colab ssh` connection to exchange NDJSON lines with remote `infer.py --stdio`."""

    def __init__(self, session: str, remote_dir: str = "/content/lai") -> None:
        self.session = session
        self.remote_dir = remote_dir
        self._proc: subprocess.Popen[str] | None = None
        self._lock = threading.Lock()
        self._connect_lock = threading.Lock()
        self._stderr_tail: collections.deque[str] = collections.deque(maxlen=64)
        self._closed_intentionally = False
        self.remote_model: str = ""

    def is_alive(self) -> bool:
        proc = self._proc
        return proc is not None and proc.poll() is None

    def _start_stderr_drain(self, proc: subprocess.Popen[str]) -> None:
        """Continuously drain stderr in a daemon thread to prevent OS pipe buffer deadlocks."""
        if proc.stderr is None:
            return
        self._stderr_tail.clear()
        stderr_pipe = proc.stderr

        def _reader() -> None:
            try:
                for line in stderr_pipe:
                    text = line.rstrip("\r\n")
                    if text:
                        self._stderr_tail.append(text)
            except Exception:
                pass

        threading.Thread(target=_reader, daemon=True, name="lai-ssh-stderr").start()

    def _recent_stderr(self) -> str:
        return "\n".join(self._stderr_tail).strip()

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
            self._cleanup_proc(intentional=False)
            self._closed_intentionally = False

            def _do_connect() -> None:
                cmd = [
                    "colab",
                    "ssh",
                    "-s",
                    self.session,
                    "--",
                    f"python3 -u {self.remote_dir}/infer.py --stdio",
                ]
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
                if timeout is not None and timeout > 0:
                    timer = threading.Timer(timeout, _on_timeout)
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
                            return
                        if ev.get("type") == "error":
                            self._cleanup_proc(intentional=False)
                            raise RuntimeError(ev.get("message", t("pipe.startup_error")))
                finally:
                    if timer is not None:
                        timer.cancel()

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
        self._cleanup_proc(intentional=True)

    def _send_json(self, proc: subprocess.Popen[str], payload: dict[str, Any]) -> None:
        assert proc.stdin is not None
        proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
        proc.stdin.flush()

    def request_status(
        self,
        progress_runner: Callable[[str, Callable[[], Any]], Any] = _passthrough,
    ) -> str:
        self.connect(progress_runner)

        def _fetch() -> str:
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
                ev = json.loads(line)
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
