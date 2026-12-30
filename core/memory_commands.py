"""Long-term memory slash command (`/memory`) registered into the command registry."""

from __future__ import annotations

from typing import Any

from core.events import InfoEvent, PanelEvent, WarningEvent
from core.i18n import t
from core.memory import default_memory_store, get_memory_store_file
from core.protocols import UIAdapter
from core.session import ChatSession, load_memory_text


def _memory_add(session: ChatSession, ui: UIAdapter, rest: str) -> None:
    note = rest.strip()
    if not note:
        ui.on_event(WarningEvent(t("cmd.memory.add_usage")))
        return
    try:
        item, created = default_memory_store.add(note, source="user")
    except ValueError as exc:
        ui.on_event(WarningEvent(str(exc)))
        return
    session.refresh_system_prompt(reset_messages=False)
    msg = (
        t("cmd.memory.saved_item", id=item.id, path=get_memory_store_file())
        if created
        else t("cmd.memory.merged_item", id=item.id, path=get_memory_store_file())
    )
    ui.on_event(InfoEvent(msg))


def _memory_search(session: ChatSession, ui: UIAdapter, rest: str) -> None:
    query = rest.strip()
    if not query:
        ui.on_event(WarningEvent(t("cmd.memory.search_usage")))
        return
    hits = default_memory_store.search(query, scope="all", limit=8)
    if not hits:
        ui.on_event(InfoEvent(t("cmd.memory.search_empty", query=query)))
        return
    lines: list[str] = []
    for idx, h in enumerate(hits, 1):
        meta_parts = [h.source]
        if h.id:
            meta_parts.append(h.id)
        if h.category:
            meta_parts.append(h.category)
        if h.pinned:
            meta_parts.append("pinned")
        header = f"{idx}. **[{' · '.join(meta_parts)}]** *(score {h.score:.2f})*"
        snippet = h.content.replace("\n", " ")
        if len(snippet) > 220:
            snippet = snippet[:217] + "..."
        lines.append(f"{header}\n   {snippet}")
    ui.on_event(
        PanelEvent(
            title=t("cmd.memory.search_title", query=query, count=len(hits)),
            body="\n\n".join(lines),
            markdown=True,
            transient=True,
        )
    )


def _memory_set_pin(session: ChatSession, ui: UIAdapter, rest: str, *, pinned: bool) -> None:
    mid = rest.strip()
    if not mid:
        ui.on_event(WarningEvent(t("cmd.memory.pin_usage")))
        return
    updated = default_memory_store.update(mid, pinned=pinned)
    if updated is None:
        ui.on_event(WarningEvent(t("cmd.memory.not_found", id=mid)))
        return
    session.refresh_system_prompt(reset_messages=False)
    msg = t("cmd.memory.pinned", id=mid) if pinned else t("cmd.memory.unpinned", id=mid)
    ui.on_event(InfoEvent(msg))


def _memory_rm(session: ChatSession, ui: UIAdapter, rest: str) -> None:
    mid = rest.strip()
    if not mid:
        ui.on_event(WarningEvent(t("cmd.memory.rm_usage")))
        return
    if not default_memory_store.delete(mid):
        ui.on_event(WarningEvent(t("cmd.memory.not_found", id=mid)))
        return
    session.refresh_system_prompt(reset_messages=False)
    ui.on_event(InfoEvent(t("cmd.memory.deleted", id=mid)))


def _memory_reload(session: ChatSession, ui: UIAdapter, _rest: str) -> None:
    session.refresh_system_prompt(reset_messages=False)
    ui.on_event(InfoEvent(t("cmd.memory.reloaded", chars=session.memory_chars)))


_MEMORY_SUBCOMMANDS = {
    "add": _memory_add,
    "search": _memory_search,
    "pin": lambda s, u, r: _memory_set_pin(s, u, r, pinned=True),
    "unpin": lambda s, u, r: _memory_set_pin(s, u, r, pinned=False),
    "rm": _memory_rm,
    "delete": _memory_rm,
    "reload": _memory_reload,
}


def _complete_memory(completed: list[str], prefix: str) -> list[tuple[str, str]]:
    if completed:
        return []
    return [
        ("add ", "Save a new long-term memory entry"),
        ("search ", "Search memories, logs, and past sessions"),
        ("pin ", "Pin a memory ID into the system prompt"),
        ("unpin ", "Unpin a memory ID from the system prompt"),
        ("rm ", "Delete a memory entry by ID"),
        ("reload", "Reload long-term memory files"),
    ]


def register_memory_commands(registry: Any) -> None:
    """Register `/memory` into the given CommandRegistry (idempotent)."""
    if registry.has_command("/memory"):
        return

    @registry.register("/memory", "cmd.desc.memory", completer=_complete_memory)
    def cmd_memory(session: ChatSession, ui: UIAdapter, arg: str) -> None:
        stripped = arg.strip()
        if stripped:
            parts = stripped.split(None, 1)
            sub = parts[0].lower()
            rest = parts[1] if len(parts) > 1 else ""
            handler = _MEMORY_SUBCOMMANDS.get(sub)
            if handler is not None:
                handler(session, ui, rest)
                return
            ui.on_event(WarningEvent(t("cmd.memory.usage")))
            return

        items = default_memory_store.list_items(limit=30)
        mem_path, mem_text = load_memory_text()
        if not items and not mem_text:
            ui.on_event(InfoEvent(t("cmd.memory.empty", path=get_memory_store_file())))
            return

        sections: list[str] = []
        if items:
            lines = [t("cmd.memory.store_header", count=default_memory_store.count())]
            for it in items:
                pin_mark = "📌 " if it.pinned else ""
                tags_str = f" `{' '.join('#' + tg for tg in it.tags)}`" if it.tags else ""
                lines.append(f"- {pin_mark}`{it.id}` [{it.category}]{tags_str} {it.content}")
            sections.append("\n".join(lines))
        if mem_text:
            sections.append(f"### MEMORY.md\n\n{mem_text}")

        ui.on_event(
            PanelEvent(
                title=t("cmd.memory.panel_title", path=mem_path.parent),
                body="\n\n---\n\n".join(sections),
                markdown=True,
                transient=True,
            )
        )
