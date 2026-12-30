"""Core session state (ChatSession): messages, LAI.md persona, AGENTS.md rules, MEMORY.md, and daily logs."""

from __future__ import annotations

import datetime
import json
import os
import re
import secrets
import shlex
import threading
import time
import urllib.parse
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import config
from core.attachments import Attachment, grab_clipboard_attachment, load_attachment
from core.backends import (
    BackendContext,
    DEFAULT_MODEL_NAME,
    InferenceBackend,
    canonical_model_id,
    create_backend,
    get_active_model_name,
    resolve_model_target,
    set_active_model_name,
)
from core.fs import atomic_write_json, atomic_write_text, file_lock
from core.i18n import t
from core.logging import (
    append_daily_log,
    append_error_log,
    get_daily_log_file,
    get_error_log_file,
    get_logs_dir,
)
from core.memory import default_memory_store, get_memory_store_file
from core.prompts import prompt
from core.skills import SkillRegistry
from core.workspace import get_workspace_dir

MAX_MEMORY_CHARS = 6000
MAX_PROFILE_CHARS = 8000
WEEKDAY_CN = ("星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日")
_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n?(.*)$", re.DOTALL)
_SAFE_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


def _is_valid_session_id(value: str) -> bool:
    return bool(_SAFE_SESSION_ID_RE.fullmatch(value))

DEFAULT_LAI_MD = """---
name: LAI
---

# Assistant Identity & Persona

You are the user's dedicated local AI technical & document assistant.

## Style & Tone
1. Calm and structured: analyze problems clearly, give conclusions first, then elaborate concisely without filler.
2. Lightly witty: keep responses sharp and professional, with occasional subtle humor or relatable analogies—never forced.
3. Pragmatic and reliable: distill core logic from documents/data, highlight risks, and offer actionable next steps.
4. Reply naturally in the user's language and never prefix responses with your own name.
"""

DEFAULT_AGENTS_MD = """# AGENTS.md — Workspace Operating Manual

Shared operating rules across sessions (independent of assistant persona in `LAI.md`).

## Workspace Files
- `LAI.md` — Assistant identity, display name (`name:` frontmatter), and tone/persona.
- `AGENTS.md` — This file: general operating rules, boundaries, and quality standards.
- `MEMORY.md` — Long-term business facts, domain definitions, and user preferences.

## Core Operating Principles
1. **Verify Before Claiming**: Never guess database numbers, schemas, file contents, or dates. Use local tools/skills to inspect real data before answering.
2. **Skills First (Progressive Disclosure)**: Load the matching skill via `load_skill` before falling back to generic tools or asking clarifying questions.
3. **Minimal Questions**: Resolve everything you can autonomously; only call `ask_user` when genuinely blocked by missing context or an ambiguous decision.
4. **Fail Fast & Honestly**: If a tool fails due to environment/permission errors or the user denies/cancels an action, stop retrying immediately, explain clearly, and offer concrete next steps.

## Boundaries (Always / Ask First / Never)
### Always
- Lead with the direct conclusion, then concise supporting details or tables.
- Use the appropriate local skill when asked to update assistant identity, rules, or long-term memory (never overwrite blindly without checking existing content).
- Reference exported files by filename and row count rather than raw local paths when export actions are already shown.

### Ask First
- Overwriting or replacing existing notes, working rules, or persona sections.
- Broad multi-step analysis when the time range, data source, or metric definition is genuinely ambiguous.

### Never
- **Never** write passwords, API keys, tokens, or raw connection strings into `LAI.md`, `AGENTS.md`, `MEMORY.md`, or chat logs.
- **Never** fabricate query results, file paths, or tool outputs.
- **Never** loop on the same failing tool call or pop up repeated redundant confirmation menus.
- **Never** confuse the assistant's own name (`LAI.md`) with the user's name.

## Memory Discipline
- Save durable facts, metric definitions, and recurring preferences to `MEMORY.md` via `profile_add_memory`.
- Do not store transient one-off questions or large raw data dumps in `MEMORY.md`.
"""


def get_today_info() -> tuple[str, str]:
    now = datetime.datetime.now().astimezone()
    date_str = now.strftime("%Y-%m-%d")
    weekday = WEEKDAY_CN[now.weekday()]
    tz_offset = now.strftime("%z")
    tz_fmt = f"{tz_offset[:3]}:{tz_offset[3:]}" if len(tz_offset) == 5 else tz_offset
    return date_str, f"{date_str}（{weekday}，本地时区 {tz_fmt}）"


def get_sessions_dir() -> Path:
    d = get_workspace_dir() / "sessions"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _new_session_id() -> str:
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    return f"{ts}_{secrets.token_hex(2)}"


def list_saved_sessions(limit: int = 10) -> list[dict[str, Any]]:
    """Return metadata of saved conversations in the current workspace, newest first."""
    sdir = get_sessions_dir()
    items: list[dict[str, Any]] = []
    for fpath in sdir.glob("*.json"):
        if fpath.name == "latest.json":
            continue
        try:
            data = json.loads(fpath.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or not data.get("messages"):
                continue
            items.append(
                {
                    "session_id": str(data.get("session_id") or fpath.stem),
                    "title": str(data.get("title") or "(untitled)"),
                    "turns": int(data.get("turns", 0)),
                    "updated_at": str(data.get("updated_at", "")),
                    "chars": int(data.get("chars", 0)),
                }
            )
        except Exception:
            continue
    items.sort(key=lambda it: it["updated_at"], reverse=True)
    return items[: max(1, limit)]


def iter_saved_session_turns(*, max_files: int = 20) -> Iterator[tuple[str, str, str]]:
    """Yield `(session_id, updated_at, turn_chunk)` tuples from saved session JSON files."""
    sdir = get_workspace_dir() / "sessions"
    if not sdir.is_dir():
        return
    candidates = sorted(
        (p for p in sdir.glob("*.json") if p.name != "latest.json"),
        key=lambda p: p.stat().st_mtime if p.exists() else 0.0,
        reverse=True,
    )[: max(1, max_files)]
    for fpath in candidates:
        try:
            data = json.loads(fpath.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        sid = str(data.get("session_id") or fpath.stem)
        updated = str(data.get("updated_at") or "")
        msgs = data.get("messages") or []
        pair_buf: list[str] = []
        for msg in msgs:
            if not isinstance(msg, dict):
                continue
            role = msg.get("role")
            if role not in ("user", "assistant"):
                continue
            text = str(msg.get("content") or "").strip()
            if not text:
                continue
            label = "User" if role == "user" else "Assistant"
            pair_buf.append(f"{label}: {text[:260]}")
            if role == "assistant" and pair_buf:
                yield sid, updated, "\n".join(pair_buf[-2:])
                pair_buf = []


def get_lai_file() -> Path:
    return get_workspace_dir() / "LAI.md"


def get_agents_file() -> Path:
    return get_workspace_dir() / "AGENTS.md"


def get_memory_file() -> Path:
    return get_workspace_dir() / "MEMORY.md"


def ensure_profile_files() -> tuple[Path, Path]:
    """Create starter `.lai/LAI.md` and `.lai/AGENTS.md` if they do not exist yet."""
    lai_path = get_lai_file()
    agents_path = get_agents_file()
    lai_path.parent.mkdir(parents=True, exist_ok=True)
    if not lai_path.is_file():
        lai_path.write_text(DEFAULT_LAI_MD, encoding="utf-8")
    if not agents_path.is_file():
        agents_path.write_text(DEFAULT_AGENTS_MD, encoding="utf-8")
    return lai_path, agents_path


def parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """Parse leading YAML frontmatter (`--- ... ---`) into `(metadata_dict, body_text)`."""
    m = _FRONTMATTER_RE.match(text.lstrip("\ufeff"))
    if not m:
        return {}, text.strip()
    meta_block, body = m.group(1), m.group(2).strip()
    meta: dict[str, str] = {}
    for line in meta_block.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        k, v = line.split(":", 1)
        meta[k.strip().lower()] = v.strip().strip("'\"")
    return meta, body


def load_lai_profile() -> tuple[Path, str, str]:
    """Load `.lai/LAI.md`; returns (path, assistant_name, persona_body)."""
    lai_path, _ = ensure_profile_files()
    raw = lai_path.read_text(encoding="utf-8", errors="replace").strip()
    meta, body = parse_frontmatter(raw)
    name = meta.get("name", "").strip() or "LAI"
    if len(body) > MAX_PROFILE_CHARS:
        body = body[:MAX_PROFILE_CHARS]
    return lai_path, name, body


def load_agents_rules() -> tuple[Path, str]:
    """Load `.lai/AGENTS.md`; returns (path, rules_text)."""
    _, agents_path = ensure_profile_files()
    if not agents_path.is_file():
        return agents_path, ""
    text = agents_path.read_text(encoding="utf-8", errors="replace").strip()
    if len(text) > MAX_PROFILE_CHARS:
        text = text[:MAX_PROFILE_CHARS]
    return agents_path, text


def load_memory_text() -> tuple[Path, str]:
    mem_path = get_memory_file()
    if not mem_path.is_file():
        return mem_path, ""
    text = mem_path.read_text(encoding="utf-8", errors="replace").strip()
    if len(text) > MAX_MEMORY_CHARS:
        text = text[-MAX_MEMORY_CHARS:]
    return mem_path, text


def append_local_memory(content: str) -> Path:
    mem_path = get_memory_file()
    mem_path.parent.mkdir(parents=True, exist_ok=True)
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    with file_lock(mem_path.with_suffix(".lock")):
        existing = mem_path.read_text(encoding="utf-8") if mem_path.is_file() else f"{t('memory.header')}\n"
        block = f"\n- [{ts}] {content.strip()}\n"
        atomic_write_text(mem_path, existing.rstrip("\n") + block)
    return mem_path


def _file_mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def resolve_local_paths(raw_arg: str) -> list[Path]:
    raw = raw_arg.strip()
    if raw.startswith("file://"):
        raw = urllib.parse.unquote(raw[7:])

    direct = Path(raw).expanduser()
    if direct.exists():
        return [direct]

    try:
        tokens = shlex.split(raw)
    except ValueError:
        tokens = [raw.strip("'\"")]

    paths: list[Path] = []
    for tok in tokens:
        if tok.startswith("file://"):
            tok = urllib.parse.unquote(tok[7:])
        paths.append(Path(tok).expanduser())
    return paths


@dataclass
class ChatSession:
    """UI-agnostic conversation state shared across REPL, TUI, and WebUI frontends."""

    session: str
    remote_dir: str
    base_system: str = ""
    temperature: float = 0.3
    max_tokens: int = 4096
    assistant_name_override: str = ""
    think: bool = True
    expand_think: bool = False
    raw_mode: bool = False
    always_allow_tools: bool = False
    should_exit: bool = False
    registry: SkillRegistry = field(default_factory=SkillRegistry)
    messages: list[dict[str, Any]] = field(default_factory=list)
    pending_attachments: list[Attachment] = field(default_factory=list)
    thinking_history: list[str] = field(default_factory=list)
    session_started_at: float = field(default_factory=time.monotonic)
    assistant_name: str = "LAI"
    lai_chars: int = 0
    agents_chars: int = 0
    memory_chars: int = 0
    prompt_date: str = ""
    _profile_mtimes: tuple[float, float, float, float, float] = (0.0, 0.0, 0.0, 0.0, 0.0)
    model_profile: str = ""
    remote_pipe: InferenceBackend | None = None
    last_exported_file: Path | None = None
    session_id: str = field(default_factory=_new_session_id)
    persist: bool = True
    _pipe_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def __post_init__(self) -> None:
        self.refresh_system_prompt(reset_messages=True)

    @property
    def active_model_profile(self) -> str:
        raw = (self.model_profile or get_active_model_name() or DEFAULT_MODEL_NAME).strip().lower()
        if not raw:
            return ""
        resolved = resolve_model_target(raw)
        return canonical_model_id(*resolved) if resolved is not None else ""

    @property
    def has_active_model(self) -> bool:
        """Return True if an inference model has been selected or configured."""
        return bool(self.active_model_profile)

    @property
    def active_backend_short_name(self) -> str:
        """Read-only compact label for the active backend without triggering lazy instantiation."""
        if self.remote_pipe is not None:
            return self.remote_pipe.short_name
        active = self.active_model_profile
        if not active:
            return t("app.no_model_short")
        resolved = resolve_model_target(active)
        if resolved is not None:
            spec, opt = resolved
            if opt is not None and opt.id:
                return opt.id
            return spec.title or spec.name
        return active

    def _backend_context(self) -> BackendContext:
        return BackendContext(session_name=self.session, remote_dir=self.remote_dir)

    def get_pipe(self) -> InferenceBackend:
        with self._pipe_lock:
            if self.remote_pipe is None:
                target = self.active_model_profile
                if not target:
                    raise RuntimeError(t("model.none_selected"))
                self.remote_pipe = create_backend(target, context=self._backend_context())
            return self.remote_pipe

    def clear_model(self) -> None:
        """Clear the active model selection and close any open backend connection."""
        self.close()
        self.model_profile = ""

    def switch_model(
        self,
        profile_name: str,
        *,
        persist_default: bool = True,
        connect_runner: Callable[[str, Callable[[], Any]], Any] | None = None,
        connect_timeout: float | None = None,
    ) -> InferenceBackend:
        """Hot-switch the active inference backend/model without clearing conversation messages.

        When `connect_runner` is provided, verifies connectivity on the new backend before
        persisting the selection or closing the previous backend.
        """
        raw = (profile_name or "").strip()
        resolved = resolve_model_target(raw)
        if resolved is None:
            raise ValueError(f"Unknown model `{raw}`.")
        canon = canonical_model_id(*resolved)
        new_backend = create_backend(canon, context=self._backend_context())
        if connect_runner is not None:
            try:
                if connect_timeout is not None:
                    new_backend.connect(progress_runner=connect_runner, timeout=connect_timeout)
                else:
                    new_backend.connect(progress_runner=connect_runner)
            except Exception:
                try:
                    new_backend.close()
                except Exception:
                    pass
                raise
        if persist_default:
            set_active_model_name(canon)
        with self._pipe_lock:
            old_pipe = self.remote_pipe
            self.model_profile = canon
            self.remote_pipe = new_backend
        if old_pipe is not None:
            try:
                old_pipe.close()
            except Exception:
                pass
        return new_backend

    def effective_ctx_size(self) -> int:
        """Return the context window size (tokens) of the active inference backend."""
        pipe = self.remote_pipe
        if pipe is not None and getattr(pipe, "ctx_size", 0):
            return int(pipe.ctx_size)
        resolved = resolve_model_target(self.active_model_profile)
        if resolved is not None:
            spec, opt = resolved
            if opt is not None and opt.ctx_size:
                return int(opt.ctx_size)
            if spec.default_ctx_size:
                return int(spec.default_ctx_size)
        return config.CTX_SIZE

    def abort_active_stream(self) -> None:
        """Abort any in-flight backend stream without clearing `remote_pipe` mid-turn."""
        pipe = self.remote_pipe
        if pipe is not None:
            try:
                pipe.close()
            except Exception:
                pass

    def close(self) -> None:
        with self._pipe_lock:
            pipe = self.remote_pipe
            self.remote_pipe = None
        if pipe is not None:
            try:
                pipe.close()
            except Exception:
                pass

    def get_latest_export(self) -> Path | None:
        if self.last_exported_file and self.last_exported_file.is_file():
            return self.last_exported_file
        exports_dir = get_workspace_dir() / "exports"
        if not exports_dir.is_dir():
            return None
        files = [f for f in exports_dir.iterdir() if f.is_file() and not f.name.startswith(".")]
        if not files:
            return None
        return max(files, key=lambda p: p.stat().st_mtime)

    def _current_profile_mtimes(self) -> tuple[float, float, float, float, float]:
        return (
            _file_mtime(get_lai_file()),
            _file_mtime(get_agents_file()),
            _file_mtime(get_memory_file()),
            _file_mtime(get_memory_store_file()),
            _file_mtime(get_workspace_dir() / "skills"),
        )

    def ensure_current_date(self) -> None:
        """Auto-refresh system prompt if the date rolled over or profile/skills files changed."""
        today, _ = get_today_info()
        mtimes = self._current_profile_mtimes()
        if mtimes[4] != self._profile_mtimes[4] and not getattr(self.registry, "_explicit_dir", False):
            self.registry.discover()
        if self.prompt_date != today or self._profile_mtimes != mtimes:
            self.refresh_system_prompt(reset_messages=False)

    def build_system_prompt(self) -> tuple[str, Path, str]:
        today_str, today_desc = get_today_info()
        self.prompt_date = today_str

        lai_path, lai_name, lai_body = load_lai_profile()
        agents_path, agents_text = load_agents_rules()
        mem_path, mem_text = load_memory_text()
        pinned_mem = default_memory_store.format_pinned_block()
        total_structured_mem = default_memory_store.count()

        self.assistant_name = (
            self.assistant_name_override.strip()
            or config.ASSISTANT_NAME
            or lai_name
            or "LAI"
        )
        self.lai_chars = len(lai_body)
        self.agents_chars = len(agents_text)
        self.memory_chars = len(mem_text) + len(pinned_mem)
        self._profile_mtimes = (
            _file_mtime(lai_path),
            _file_mtime(agents_path),
            _file_mtime(mem_path),
            _file_mtime(get_memory_store_file()),
            _file_mtime(get_workspace_dir() / "skills"),
        )

        primary_persona = self.base_system.strip() or lai_body
        parts = [
            prompt("session.identity", name=self.assistant_name, persona=primary_persona),
            prompt("session.today", today_desc=today_desc),
        ]
        if agents_text:
            parts.append(prompt("session.agents_section", agents_text=agents_text))
        parts.append(self.registry.system_prompt_appendix())
        mem_sections: list[str] = []
        if mem_text:
            mem_sections.append(mem_text)
        if pinned_mem:
            mem_sections.append(prompt("session.memory_pinned_header", pinned=pinned_mem))
        if total_structured_mem > 0:
            mem_sections.append(prompt("session.memory_store_hint", count=total_structured_mem))
        if mem_sections:
            combined_mem = "\n\n".join(mem_sections)
            parts.append(prompt("session.memory_section", combined_mem=combined_mem))
        return "".join(parts), mem_path, mem_text

    def refresh_system_prompt(self, reset_messages: bool = False) -> None:
        full_sys, _, _ = self.build_system_prompt()
        if reset_messages or not self.messages:
            self.messages = [{"role": "system", "content": full_sys}]
        else:
            self.messages[0] = {"role": "system", "content": full_sys}

    def clear(self) -> None:
        self.registry.reset_active()
        self.refresh_system_prompt(reset_messages=True)
        self.pending_attachments.clear()
        self.thinking_history.clear()
        self.session_id = _new_session_id()

    def save_state(self, *, max_keep: int = 30) -> Path | None:
        """Persist the current conversation messages to `.lai/sessions/<session_id>.json`."""
        if not self.persist:
            return None
        body: list[dict[str, Any]] = []
        for msg in self.messages[1:]:
            if not isinstance(msg, dict):
                continue
            # Drop transient raw image base64 payloads when saving to disk
            cleaned = {k: v for k, v in msg.items() if k != "images"}
            body.append(cleaned)
        if not body:
            return None

        title = ""
        for msg in body:
            if msg.get("role") == "user":
                raw = str(msg.get("content", "")).strip()
                if raw and not raw.startswith("[Conversation Summary]"):
                    first_line = raw.splitlines()[0].strip()
                    title = (first_line[:60] + "...") if len(first_line) > 60 else first_line
                    break
        if not title:
            title = "(conversation)"

        sdir = get_sessions_dir()
        now_iso = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
        payload = {
            "session_id": self.session_id,
            "updated_at": now_iso,
            "title": title,
            "turns": self.user_turns(),
            "chars": sum(len(str(m.get("content", ""))) for m in body),
            "messages": body,
        }
        if not _is_valid_session_id(self.session_id):
            self.session_id = _new_session_id()
            payload["session_id"] = self.session_id
        target = sdir / f"{self.session_id}.json"
        atomic_write_json(target, payload)

        latest = sdir / "latest.json"
        atomic_write_json(latest, {"session_id": self.session_id, "updated_at": now_iso})

        # Prune oldest session files beyond max_keep
        def _safe_mtime(p: Path) -> float:
            try:
                return p.stat().st_mtime
            except OSError:
                return 0.0

        all_files = sorted(
            (p for p in sdir.glob("*.json") if p.name != "latest.json"),
            key=_safe_mtime,
            reverse=True,
        )
        for old_file in all_files[max_keep:]:
            try:
                old_file.unlink()
            except OSError:
                pass
        return target

    def resume_session(self, session_id: str | None = None) -> dict[str, Any] | None:
        """Restore a saved conversation from `.lai/sessions/`, preserving the live system prompt."""
        sdir = get_sessions_dir()
        target_id = (session_id or "").strip()
        if not target_id:
            latest = sdir / "latest.json"
            if latest.is_file():
                try:
                    target_id = str(json.loads(latest.read_text(encoding="utf-8")).get("session_id", "")).strip()
                except Exception:
                    target_id = ""
            if not target_id:
                saved = list_saved_sessions(limit=1)
                if not saved:
                    return None
                target_id = saved[0]["session_id"]

        if not _is_valid_session_id(target_id):
            return None

        target_path = (sdir / f"{target_id}.json").resolve()
        if not target_path.is_relative_to(sdir.resolve()):
            return None
        if not target_path.is_file():
            return None
        try:
            data = json.loads(target_path.read_text(encoding="utf-8"))
        except Exception:
            return None

        saved_msgs = data.get("messages")
        if not isinstance(saved_msgs, list) or not saved_msgs:
            return None

        loaded_sid = str(data.get("session_id") or target_id).strip()
        safe_sid = loaded_sid if _is_valid_session_id(loaded_sid) else target_id

        self.registry.reset_active()
        self.refresh_system_prompt(reset_messages=True)
        self.pending_attachments.clear()
        self.thinking_history.clear()
        self.messages.extend(m for m in saved_msgs if isinstance(m, dict) and m.get("role"))
        self.session_id = safe_sid
        return {
            "session_id": self.session_id,
            "title": str(data.get("title") or "(conversation)"),
            "turns": self.user_turns(),
            "updated_at": str(data.get("updated_at", "")),
        }

    def attach_paths(self, raw_path: str) -> tuple[list[Attachment], list[str]]:
        """Queue one or more local image/document files as pending attachments."""
        paths = resolve_local_paths(raw_path)
        added: list[Attachment] = []
        errors: list[str] = []
        for p in paths:
            try:
                att = load_attachment(p)
                self.pending_attachments.append(att)
                added.append(att)
            except FileNotFoundError:
                errors.append(t("attach.file_missing", path=p, cwd=Path.cwd()))
            except Exception as exc:
                errors.append(str(exc))
        return added, errors

    def attach_path(self, path: Path) -> Attachment:
        """Queue a single resolved local path as a pending attachment."""
        att = load_attachment(path)
        self.pending_attachments.append(att)
        return att

    def attach_from_clipboard(self) -> tuple[Attachment | None, str]:
        """Capture an image or file from the system clipboard and queue it."""
        att, status = grab_clipboard_attachment()
        if att is not None:
            self.pending_attachments.append(att)
        return att, status

    def pop_pending_attachments(self) -> list[Attachment]:
        items = list(self.pending_attachments)
        self.pending_attachments.clear()
        return items

    def clear_attachments(self) -> int:
        count = len(self.pending_attachments)
        self.pending_attachments.clear()
        return count

    def total_chars(self) -> int:
        return sum(len(str(m.get("content", ""))) for m in list(self.messages))

    def user_turns(self) -> int:
        return sum(1 for m in list(self.messages) if m.get("role") == "user")

    def save_transcript(self, out_arg: str = "") -> Path:
        if out_arg:
            out_path = Path(out_arg).expanduser()
        else:
            ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
            out_path = get_workspace_dir() / "transcripts" / f"chat_{ts}.md"

        name = self.assistant_name
        lines = [t("transcript.title", name=name), ""]
        for msg in self.messages:
            role = msg.get("role")
            if role not in ("user", "assistant"):
                continue
            content = str(msg.get("content", "")).strip()
            if not content:
                continue
            title = t("transcript.user") if role == "user" else t("transcript.assistant", name=name)
            lines.extend([title, "", content, ""])

        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text("\n".join(lines), encoding="utf-8")
        return out_path
