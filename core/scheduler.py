"""Lightweight local task scheduler (`.lai/schedules.json`, stdlib-only).

Supports one-shot (`once`) and recurring (`daily`, `weekdays`) tasks with two actions:
- `notify`: send a reminder message directly via a configured chat connector (zero LLM cost).
- `agent`: run an AgentEngine prompt using the shared Colab pipe and deliver the result.
"""

from __future__ import annotations

import contextlib
import datetime
import json
import threading
import traceback
from collections.abc import Callable, Generator
from pathlib import Path
from typing import Any

from core.fs import atomic_write_json, file_lock
from core.workspace import get_workspace_dir

VALID_KINDS = ("once", "daily", "weekdays")
VALID_ACTIONS = ("notify", "agent")
DEFAULT_POLL_INTERVAL_SEC = 30.0
_FILE_LOCK = threading.Lock()


@contextlib.contextmanager
def _schedules_lock() -> Generator[None, None, None]:
    """Thread-safe and cross-process lock guarding reads/writes to `.lai/schedules.json`."""
    with file_lock(get_workspace_dir() / "schedules.lock", thread_lock=_FILE_LOCK):
        yield


def get_schedules_file() -> Path:
    d = get_workspace_dir()
    d.mkdir(parents=True, exist_ok=True)
    return d / "schedules.json"


def _load_raw(*, strict: bool = False) -> list[dict[str, Any]]:
    path = get_schedules_file()
    if not path.is_file():
        return []
    try:
        raw = path.read_text(encoding="utf-8")
        if not raw.strip():
            return []
        data = json.loads(raw)
        if not isinstance(data, list):
            if strict:
                raise RuntimeError(f"Invalid schedules file format (expected JSON array): {path}")
            return []
        return [item for item in data if isinstance(item, dict)]
    except Exception as exc:
        if strict:
            raise RuntimeError(f"Failed to read schedules file {path}: {exc}") from exc
        return []


def _save_raw(items: list[dict[str, Any]]) -> Path:
    return atomic_write_json(get_schedules_file(), items)


def _normalize_run_at(kind: str, when: str) -> str:
    clean = (when or "").strip()
    if kind == "once":
        for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%Y/%m/%d %H:%M"):
            try:
                dt = datetime.datetime.strptime(clean, fmt)
                return dt.strftime("%Y-%m-%d %H:%M")
            except ValueError:
                continue
        raise ValueError(f"Invalid one-shot datetime `{when}`. Use `YYYY-MM-DD HH:MM`.")

    # daily / weekdays -> HH:MM
    for fmt in ("%H:%M", "%H:%M:%S"):
        try:
            tm = datetime.datetime.strptime(clean, fmt)
            return tm.strftime("%H:%M")
        except ValueError:
            continue
    raise ValueError(f"Invalid recurring time `{when}`. Use `HH:MM` (24-hour format).")


def list_schedules(*, include_disabled: bool = True) -> list[dict[str, Any]]:
    """Return all saved scheduled tasks."""
    items = _load_raw()
    if include_disabled:
        return items
    return [it for it in items if it.get("enabled", True)]


def add_schedule(
    *,
    kind: str,
    when: str = "",
    message: str,
    action: str = "notify",
    platform: str = "feishu",
    target: str = "",
    label: str = "",
    delay_minutes: int | None = None,
) -> dict[str, Any]:
    """Create and persist a new scheduled task in `~/.lai/schedules.json`."""
    k = (kind or "once").strip().lower()
    if k not in VALID_KINDS:
        raise ValueError(f"Invalid schedule kind `{kind}`. Choose from: {', '.join(VALID_KINDS)}.")
    act = (action or "notify").strip().lower()
    if act not in VALID_ACTIONS:
        raise ValueError(f"Invalid action `{action}`. Choose from: {', '.join(VALID_ACTIONS)}.")
    msg = (message or "").strip()
    if not msg:
        raise ValueError("Schedule message/prompt cannot be empty.")

    if delay_minutes is not None and int(delay_minutes) > 0:
        k = "once"
        target_dt = datetime.datetime.now() + datetime.timedelta(minutes=int(delay_minutes))
        if target_dt.second >= 30:
            target_dt = target_dt + datetime.timedelta(minutes=1)
        norm_when = target_dt.strftime("%Y-%m-%d %H:%M")
    else:
        norm_when = _normalize_run_at(k, when)

    with _schedules_lock():
        items = _load_raw(strict=True)
        next_id = max((int(it.get("id", 0)) for it in items), default=0) + 1
        now_iso = datetime.datetime.now().astimezone().isoformat(timespec="seconds")

        entry: dict[str, Any] = {
            "id": next_id,
            "kind": k,
            "when": norm_when,
            "action": act,
            "message": msg,
            "label": (label or msg[:40]).strip(),
            "platform": (platform or "feishu").strip().lower(),
            "target": (target or "").strip(),
            "enabled": True,
            "created_at": now_iso,
            "last_run": "",
            "last_error": "",
        }
        items.append(entry)
        _save_raw(items)
    return entry


def remove_schedule(task_id: int) -> dict[str, Any] | None:
    """Delete a scheduled task by ID."""
    tid = int(task_id)
    with _schedules_lock():
        items = _load_raw(strict=True)
        removed = next((it for it in items if int(it.get("id", 0)) == tid), None)
        if removed is None:
            return None
        _save_raw([it for it in items if int(it.get("id", 0)) != tid])
    return removed


def seconds_until_next_due(
    tasks: list[dict[str, Any]],
    now: datetime.datetime,
    *,
    max_sleep: float = DEFAULT_POLL_INTERVAL_SEC,
) -> float:
    """Compute bounded dynamic sleep duration until the earliest upcoming enabled task."""
    cur = now.replace(tzinfo=None)
    best: float | None = None

    for task in tasks:
        if not task.get("enabled", True):
            continue
        kind = str(task.get("kind", "once"))
        when = str(task.get("when", "")).strip()
        last_run = str(task.get("last_run", "")).strip()
        due_dt: datetime.datetime | None = None

        if kind == "once":
            if last_run:
                continue
            try:
                due_dt = datetime.datetime.strptime(when, "%Y-%m-%d %H:%M")
            except ValueError:
                continue
        elif kind in ("daily", "weekdays"):
            try:
                tm = datetime.datetime.strptime(when, "%H:%M").time()
            except ValueError:
                continue
            for day_offset in range(0, 8):
                cand_date = cur.date() + datetime.timedelta(days=day_offset)
                if kind == "weekdays" and cand_date.weekday() >= 5:
                    continue
                slot = f"{cand_date.strftime('%Y-%m-%d')} {when}"
                if last_run == slot:
                    continue
                cand_dt = datetime.datetime.combine(cand_date, tm)
                if cand_dt >= cur - datetime.timedelta(seconds=900):
                    due_dt = cand_dt
                    break

        if due_dt is None:
            continue
        delta = (due_dt - cur).total_seconds()
        if best is None or delta < best:
            best = delta

    if best is None:
        return max(1.0, float(max_sleep))
    return min(float(max_sleep), max(1.0, best))


def _due_slot(task: dict[str, Any], now: datetime.datetime) -> str | None:
    """Return the due slot string if `task` should fire at local datetime `now`, else None."""
    if not task.get("enabled", True):
        return None
    kind = str(task.get("kind", "once"))
    when = str(task.get("when", "")).strip()
    last_run = str(task.get("last_run", "")).strip()
    cur = now.replace(tzinfo=None)

    if kind == "once":
        try:
            due_dt = datetime.datetime.strptime(when, "%Y-%m-%d %H:%M")
        except ValueError:
            return None
        if last_run:
            return None
        return when if cur >= due_dt else None

    if kind in ("daily", "weekdays"):
        try:
            tm = datetime.datetime.strptime(when, "%H:%M").time()
        except ValueError:
            return None
        # Check today and (within 15m past midnight) yesterday so 23:55 tasks are not missed at 00:02.
        candidate_dates = [cur.date()]
        if cur.hour == 0 and cur.minute < 15:
            candidate_dates.insert(0, cur.date() - datetime.timedelta(days=1))
        for cand_date in candidate_dates:
            if kind == "weekdays" and cand_date.weekday() >= 5:
                continue
            slot = f"{cand_date.strftime('%Y-%m-%d')} {when}"
            if last_run == slot:
                continue
            due_dt = datetime.datetime.combine(cand_date, tm)
            delta = (cur - due_dt).total_seconds()
            if 0 <= delta <= 900:
                return slot
        return None

    return None


def is_task_due(task: dict[str, Any], now: datetime.datetime) -> bool:
    """Return True if `task` should fire at local datetime `now` and has not run for this slot."""
    return _due_slot(task, now) is not None


class SchedulerService:
    """In-process isolated scheduler managed by the unified `lai-daemon`."""

    def __init__(
        self,
        *,
        session_name: str = "lai",
        remote_dir: str = "/content/lai",
        pipe_provider: Callable[[], Any] | None = None,
        sender: Callable[[str, str, str], dict[str, Any]] | None = None,
        poll_interval: float = DEFAULT_POLL_INTERVAL_SEC,
        log_fn: Callable[[str], None] | None = None,
    ) -> None:
        self.session_name = session_name
        self.remote_dir = remote_dir
        self._pipe_provider = pipe_provider
        self._sender = sender
        self.poll_interval = max(1.0, float(poll_interval))
        self._log = log_fn or (lambda msg: print(f"[scheduler] {msg}", flush=True))

        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._task_sem = threading.Semaphore(4)
        self._lock = threading.Lock()
        self.last_error: str = ""
        self.runs_completed: int = 0

    def is_running(self) -> bool:
        t = self._thread
        return t is not None and t.is_alive()

    def status(self) -> dict[str, Any]:
        tasks = list_schedules(include_disabled=False)
        return {
            "name": "scheduler",
            "running": self.is_running(),
            "active_tasks": len(tasks),
            "runs_completed": self.runs_completed,
            "last_error": self.last_error,
        }

    def start(self) -> bool:
        with self._lock:
            if self.is_running():
                return False
            self._stop_event.clear()
            self.last_error = ""
            self._thread = threading.Thread(
                target=self._loop,
                daemon=True,
                name="lai-scheduler",
            )
            self._thread.start()
            self._log("Started scheduler service.")
            return True

    def stop(self) -> bool:
        with self._lock:
            if not self.is_running():
                return False
            self._stop_event.set()
            t = self._thread
        if t is not None:
            t.join(timeout=3.0)
        self._log("Stopped scheduler service.")
        return True

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.tick_once(async_dispatch=True)
            except Exception as exc:
                self.last_error = str(exc)
                from core.session import append_error_log

                append_error_log("scheduler.tick", str(exc), traceback.format_exc())
            sleep_sec = seconds_until_next_due(
                _load_raw(),
                datetime.datetime.now(),
                max_sleep=self.poll_interval,
            )
            self._stop_event.wait(sleep_sec)

    def _record_task_error(self, task_id: int, err_str: str) -> None:
        try:
            with _schedules_lock():
                items = _load_raw(strict=True)
                for it in items:
                    if int(it.get("id", 0)) == task_id:
                        it["last_error"] = err_str
                        _save_raw(items)
                        break
        except Exception:
            pass

    def _run_dispatched_task_bounded(self, task_snapshot: dict[str, Any]) -> None:
        with self._task_sem:
            self._run_dispatched_task(task_snapshot)

    def _run_dispatched_task(self, task_snapshot: dict[str, Any]) -> None:
        tid = int(task_snapshot.get("id", 0))
        try:
            self._log(
                f"Running task #{tid} ({task_snapshot.get('action')}): {task_snapshot.get('label')}"
            )
            self._execute_task(task_snapshot)
            with self._lock:
                self.runs_completed += 1
        except Exception as exc:
            err_str = str(exc) or exc.__class__.__name__
            self.last_error = err_str
            self._record_task_error(tid, err_str)
            from core.session import append_error_log

            append_error_log(f"scheduler.task#{tid}", err_str, traceback.format_exc())
            self._log(f"Task #{tid} failed: {err_str}")

    def _execute_task(self, task: dict[str, Any]) -> None:
        action = str(task.get("action", "notify"))
        message = str(task.get("message", "")).strip()
        platform = str(task.get("platform", "feishu")).strip()
        target = str(task.get("target", "")).strip()

        if action == "agent":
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
                if self._pipe_provider is not None and active_spec and active_spec.uses_local_daemon:
                    sess.remote_pipe = self._pipe_provider()
                ui = HeadlessUIAdapter(auto_approve=False)
                engine = AgentEngine(sess, ui, hooks=default_hooks(interactive=False))
                answer = engine.run_turn(message)
                outbound = answer.strip() or f"⏰ 定时任务执行完成：{task.get('label') or message}"
            finally:
                sess.close()
        else:
            outbound = f"⏰ **定时提醒**\n\n{message}"

        if self._sender is None:
            raise RuntimeError("No chat connector sender registered in daemon.")
        self._sender(platform, outbound, target)

    def tick_once(
        self,
        now: datetime.datetime | None = None,
        *,
        async_dispatch: bool = False,
    ) -> int:
        """Scan due tasks, claim their slots atomically, and run/dispatch them."""
        cur_now = now or datetime.datetime.now()
        due_snapshots: list[dict[str, Any]] = []

        with _schedules_lock():
            items = _load_raw(strict=True)
            if not items:
                return 0
            changed = False
            for task in items:
                slot = _due_slot(task, cur_now)
                if slot is None:
                    continue
                task["last_run"] = slot
                task["last_error"] = ""
                if task.get("kind") == "once":
                    task["enabled"] = False
                due_snapshots.append(dict(task))
                changed = True
            if changed:
                _save_raw(items)

        if not due_snapshots:
            return 0

        for snap in due_snapshots:
            if async_dispatch:
                threading.Thread(
                    target=self._run_dispatched_task_bounded,
                    args=(snap,),
                    daemon=True,
                    name=f"lai-sched-{snap.get('id', 0)}",
                ).start()
            else:
                self._run_dispatched_task(snap)
        return len(due_snapshots)
