"""Local long-term memory store with hybrid CJK/ASCII BM25 search across memories, logs, and sessions."""

from __future__ import annotations

import datetime
import json
import math
import re
import secrets
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from core.fs import atomic_write_json, file_lock
from core.logging import iter_daily_log_entries
from core.workspace import get_workspace_dir

VALID_CATEGORIES = ("fact", "preference", "decision", "domain", "project")
MAX_PINNED_MEMORY_CHARS = 3000
MAX_MEMORY_ITEM_CHARS = 2000

_ASCII_TOKEN_RE = re.compile(r"[a-z0-9_./:-]{2,}")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_SECRET_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"),
    re.compile(r"(?:mysql|postgres|postgresql|mongodb|redis)://[^\s:@]+:[^\s@]+@", re.IGNORECASE),
    re.compile(r"(?:api[_-]?key|secret[_-]?key|access[_-]?token|password)\s*[:=]\s*['\"]?[A-Za-z0-9._/+=-]{12,}", re.IGNORECASE),
)


def get_memory_dir() -> Path:
    d = get_workspace_dir() / "memory"
    d.mkdir(parents=True, exist_ok=True)
    return d


def get_memory_store_file() -> Path:
    return get_memory_dir() / "memories.json"


def _now_iso() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def _new_memory_id() -> str:
    return f"mem_{secrets.token_hex(3)}"


def contains_secret_pattern(text: str) -> bool:
    """Return True if text appears to contain raw credentials, API keys, or connection strings."""
    return any(pat.search(text) for pat in _SECRET_PATTERNS)


def tokenize_text(text: str) -> list[str]:
    """Tokenize mixed Chinese/English text into lowercase ASCII words plus CJK unigrams and bigrams."""
    if not text:
        return []
    low = text.lower()
    tokens: list[str] = _ASCII_TOKEN_RE.findall(low)
    for run in _CJK_RUN_RE.findall(low):
        n = len(run)
        for i in range(n):
            tokens.append(run[i])
            if i + 1 < n:
                tokens.append(run[i : i + 2])
    return tokens


def _normalize_tags(tags: list[str] | str | None) -> list[str]:
    if tags is None:
        return []
    raw_list = re.split(r"[,，;；\s]+", tags) if isinstance(tags, str) else list(tags)
    seen: set[str] = set()
    cleaned: list[str] = []
    for item in raw_list:
        val = str(item or "").strip().lstrip("#")
        key = val.lower()
        if val and key not in seen:
            seen.add(key)
            cleaned.append(val[:32])
    return cleaned[:12]


def _normalize_category(category: str | None) -> str:
    cat = str(category or "fact").strip().lower()
    return cat if cat in VALID_CATEGORIES else "fact"


@dataclass
class MemoryItem:
    """Single structured long-term memory entry persisted in `.lai/memory/memories.json`."""

    id: str
    content: str
    category: str = "fact"
    tags: list[str] = field(default_factory=list)
    pinned: bool = False
    source: str = "user"
    created_at: str = field(default_factory=_now_iso)
    updated_at: str = field(default_factory=_now_iso)
    last_accessed_at: str = ""
    access_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> MemoryItem | None:
        if not isinstance(data, dict):
            return None
        content = str(data.get("content") or "").strip()
        if not content:
            return None
        return cls(
            id=str(data.get("id") or _new_memory_id()),
            content=content,
            category=_normalize_category(data.get("category")),
            tags=_normalize_tags(data.get("tags")),
            pinned=bool(data.get("pinned", False)),
            source=str(data.get("source") or "user"),
            created_at=str(data.get("created_at") or _now_iso()),
            updated_at=str(data.get("updated_at") or _now_iso()),
            last_accessed_at=str(data.get("last_accessed_at") or ""),
            access_count=max(0, int(data.get("access_count") or 0)),
        )


@dataclass
class MemorySearchHit:
    """Single ranked hit returned by `MemoryStore.search()`."""

    source: str
    score: float
    content: str
    id: str = ""
    category: str = ""
    tags: list[str] = field(default_factory=list)
    pinned: bool = False
    timestamp: str = ""

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "source": self.source,
            "score": round(self.score, 3),
            "content": self.content,
        }
        if self.id:
            out["id"] = self.id
        if self.category:
            out["category"] = self.category
        if self.tags:
            out["tags"] = self.tags
        if self.pinned:
            out["pinned"] = True
        if self.timestamp:
            out["timestamp"] = self.timestamp
        return out


@dataclass
class _SearchDoc:
    source: str
    content: str
    tokens: list[str]
    id: str = ""
    category: str = ""
    tags: list[str] = field(default_factory=list)
    pinned: bool = False
    timestamp: str = ""
    boost: float = 1.0


def _bm25_rank(
    query_tokens: list[str],
    docs: list[_SearchDoc],
    *,
    limit: int = 8,
    min_score: float = 0.0,
) -> list[MemorySearchHit]:
    """Score candidate documents using Okapi BM25 with tag and metadata boosts."""
    if not query_tokens or not docs:
        return []

    q_terms = list(dict.fromkeys(query_tokens))
    n_docs = len(docs)
    df: Counter[str] = Counter()
    doc_tfs: list[Counter[str]] = []
    total_len = 0

    for doc in docs:
        tf = Counter(doc.tokens)
        doc_tfs.append(tf)
        total_len += len(doc.tokens)
        for term in tf:
            df[term] += 1

    avgdl = max(1.0, total_len / n_docs)
    k1 = 1.5
    b = 0.75
    hits: list[MemorySearchHit] = []

    for doc, tf in zip(docs, doc_tfs):
        dl = len(doc.tokens)
        if dl == 0:
            continue
        score = 0.0
        for term in q_terms:
            freq = tf.get(term, 0)
            if freq == 0:
                continue
            idf = math.log(1.0 + (n_docs - df[term] + 0.5) / (df[term] + 0.5))
            denom = freq + k1 * (1.0 - b + b * dl / avgdl)
            score += idf * (freq * (k1 + 1.0) / denom)
        if score <= 0.0:
            continue

        # Apply subtle structural boosts (curated memories > raw logs, pinned > unpinned)
        tag_tokens = set(tokenize_text(" ".join(doc.tags)))
        tag_overlap = sum(1 for t in q_terms if t in tag_tokens)
        if tag_overlap:
            score *= 1.0 + min(0.5, 0.15 * tag_overlap)
        score *= doc.boost
        if doc.pinned:
            score *= 1.15

        if score >= min_score:
            hits.append(
                MemorySearchHit(
                    source=doc.source,
                    score=score,
                    content=doc.content,
                    id=doc.id,
                    category=doc.category,
                    tags=list(doc.tags),
                    pinned=doc.pinned,
                    timestamp=doc.timestamp,
                )
            )

    hits.sort(key=lambda h: h.score, reverse=True)
    return hits[: max(1, limit)]


def _jaccard_similarity(a: list[str], b: list[str]) -> float:
    sa, sb = set(a), set(b)
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / len(sa | sb)


class MemoryStore:
    """Thread- and process-safe store for structured long-term memories and cross-history retrieval."""

    def __init__(self, store_path: Path | None = None) -> None:
        self._explicit_path = store_path

    @property
    def path(self) -> Path:
        return self._explicit_path if self._explicit_path is not None else get_memory_store_file()

    def _lock_path(self) -> Path:
        return self.path.with_suffix(".lock")

    def _read_items_unlocked(self) -> list[MemoryItem]:
        p = self.path
        if not p.is_file():
            return []
        try:
            raw = json.loads(p.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            return []
        entries = raw.get("items") if isinstance(raw, dict) else raw
        if not isinstance(entries, list):
            return []
        items: list[MemoryItem] = []
        for entry in entries:
            item = MemoryItem.from_dict(entry)
            if item is not None:
                items.append(item)
        return items

    def _write_items_unlocked(self, items: list[MemoryItem]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "updated_at": _now_iso(),
            "items": [it.to_dict() for it in items],
        }
        atomic_write_json(self.path, payload)

    def list_items(
        self,
        *,
        category: str = "",
        pinned_only: bool = False,
        limit: int = 50,
    ) -> list[MemoryItem]:
        with file_lock(self._lock_path()):
            items = self._read_items_unlocked()
        cat = category.strip().lower()
        if cat:
            items = [it for it in items if it.category == cat]
        if pinned_only:
            items = [it for it in items if it.pinned]
        items.sort(key=lambda it: (it.pinned, it.updated_at), reverse=True)
        return items[: max(1, limit)]

    def count(self) -> int:
        with file_lock(self._lock_path()):
            return len(self._read_items_unlocked())

    def get(self, memory_id: str) -> MemoryItem | None:
        mid = str(memory_id or "").strip()
        if not mid:
            return None
        with file_lock(self._lock_path()):
            for it in self._read_items_unlocked():
                if it.id == mid:
                    return it
        return None

    def add(
        self,
        content: str,
        *,
        category: str = "fact",
        tags: list[str] | str | None = None,
        pinned: bool = False,
        source: str = "user",
    ) -> tuple[MemoryItem, bool]:
        """Add a new memory or merge into an existing near-duplicate.

        Returns `(item, created)` where `created` is False if an existing entry was updated.
        """
        clean = str(content or "").strip()
        if not clean:
            raise ValueError("Memory content cannot be empty.")
        if len(clean) > MAX_MEMORY_ITEM_CHARS:
            raise ValueError(f"Memory content exceeds {MAX_MEMORY_ITEM_CHARS} characters.")
        if contains_secret_pattern(clean):
            raise ValueError("Refused to store potential secret/credential in long-term memory.")

        cat = _normalize_category(category)
        norm_tags = _normalize_tags(tags)
        new_tokens = tokenize_text(clean)
        now = _now_iso()

        with file_lock(self._lock_path()):
            items = self._read_items_unlocked()
            for existing in items:
                if existing.content == clean or _jaccard_similarity(
                    tokenize_text(existing.content), new_tokens
                ) >= 0.85:
                    existing.content = clean
                    if norm_tags:
                        existing.tags = _normalize_tags(existing.tags + norm_tags)
                    if pinned:
                        existing.pinned = True
                    existing.updated_at = now
                    self._write_items_unlocked(items)
                    return existing, False

            item = MemoryItem(
                id=_new_memory_id(),
                content=clean,
                category=cat,
                tags=norm_tags,
                pinned=bool(pinned),
                source=source or "user",
                created_at=now,
                updated_at=now,
            )
            items.append(item)
            self._write_items_unlocked(items)
            return item, True

    def update(
        self,
        memory_id: str,
        *,
        content: str | None = None,
        category: str | None = None,
        tags: list[str] | str | None = None,
        pinned: bool | None = None,
    ) -> MemoryItem | None:
        mid = str(memory_id or "").strip()
        if not mid:
            return None
        if content is not None:
            clean = content.strip()
            if not clean:
                raise ValueError("Memory content cannot be empty.")
            if len(clean) > MAX_MEMORY_ITEM_CHARS:
                raise ValueError(f"Memory content exceeds {MAX_MEMORY_ITEM_CHARS} characters.")
            if contains_secret_pattern(clean):
                raise ValueError("Refused to store potential secret/credential in long-term memory.")
        else:
            clean = None

        with file_lock(self._lock_path()):
            items = self._read_items_unlocked()
            for it in items:
                if it.id == mid:
                    if clean is not None:
                        it.content = clean
                    if category is not None:
                        it.category = _normalize_category(category)
                    if tags is not None:
                        it.tags = _normalize_tags(tags)
                    if pinned is not None:
                        it.pinned = bool(pinned)
                    it.updated_at = _now_iso()
                    self._write_items_unlocked(items)
                    return it
        return None

    def delete(self, memory_id: str) -> bool:
        mid = str(memory_id or "").strip()
        if not mid:
            return False
        with file_lock(self._lock_path()):
            items = self._read_items_unlocked()
            kept = [it for it in items if it.id != mid]
            if len(kept) == len(items):
                return False
            self._write_items_unlocked(kept)
            return True

    def touch_hits(self, memory_ids: list[str]) -> None:
        """Increment access metadata for recalled structured memories."""
        wanted = {mid for mid in memory_ids if mid}
        if not wanted:
            return
        now = _now_iso()
        with file_lock(self._lock_path()):
            items = self._read_items_unlocked()
            changed = False
            for it in items:
                if it.id in wanted:
                    it.access_count += 1
                    it.last_accessed_at = now
                    changed = True
            if changed:
                self._write_items_unlocked(items)

    def format_pinned_block(self, max_chars: int = MAX_PINNED_MEMORY_CHARS) -> str:
        """Render pinned structured memories for system prompt injection."""
        pinned = self.list_items(pinned_only=True, limit=50)
        if not pinned:
            return ""
        lines: list[str] = []
        used = 0
        for it in pinned:
            tag_str = f" [{', '.join(it.tags)}]" if it.tags else ""
            line = f"- ({it.id}, {it.category}{tag_str}) {it.content}"
            if used + len(line) + 1 > max_chars and lines:
                break
            lines.append(line)
            used += len(line) + 1
        return "\n".join(lines)

    def _collect_memory_docs(self, *, exclude_pinned: bool = False) -> list[_SearchDoc]:
        docs: list[_SearchDoc] = []
        with file_lock(self._lock_path()):
            items = self._read_items_unlocked()
        for it in items:
            if exclude_pinned and it.pinned:
                continue
            combined = f"{it.content} {' '.join(it.tags)} {it.category}"
            docs.append(
                _SearchDoc(
                    source="memory",
                    content=it.content,
                    tokens=tokenize_text(combined),
                    id=it.id,
                    category=it.category,
                    tags=it.tags,
                    pinned=it.pinned,
                    timestamp=it.updated_at,
                    boost=1.4,
                )
            )
        return docs

    def _collect_memory_md_docs(self) -> list[_SearchDoc]:
        mem_md = get_workspace_dir() / "MEMORY.md"
        if not mem_md.is_file():
            return []
        docs: list[_SearchDoc] = []
        try:
            text = mem_md.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return []
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            clean = line.lstrip("-*• ").strip()
            if not clean:
                continue
            docs.append(
                _SearchDoc(
                    source="MEMORY.md",
                    content=clean,
                    tokens=tokenize_text(clean),
                    boost=1.25,
                )
            )
        return docs

    def _collect_log_docs(self, max_files: int = 14) -> list[_SearchDoc]:
        docs: list[_SearchDoc] = []
        for date_stem, block in iter_daily_log_entries(max_files=max_files):
            snippet = block if len(block) <= 500 else block[:497] + "..."
            docs.append(
                _SearchDoc(
                    source=f"log:{date_stem}",
                    content=snippet,
                    tokens=tokenize_text(block[:1200]),
                    timestamp=date_stem,
                    boost=0.85,
                )
            )
        return docs

    def _collect_session_docs(self, max_files: int = 20) -> list[_SearchDoc]:
        from core.session import iter_saved_session_turns

        docs: list[_SearchDoc] = []
        for sid, updated, chunk in iter_saved_session_turns(max_files=max_files):
            docs.append(
                _SearchDoc(
                    source=f"session:{sid}",
                    content=chunk,
                    tokens=tokenize_text(chunk),
                    timestamp=updated,
                    boost=0.8,
                )
            )
        return docs

    def search(
        self,
        query: str,
        *,
        scope: str = "all",
        limit: int = 6,
        min_score: float = 0.0,
        exclude_pinned: bool = False,
        record_access: bool = True,
    ) -> list[MemorySearchHit]:
        """Search long-term memories and optionally daily logs / saved sessions.

        Args:
            query: Natural-language search query (Chinese, English, or mixed).
            scope: One of `"all"`, `"memories"`, `"logs"`, `"sessions"`.
            limit: Maximum number of ranked hits to return.
            min_score: Minimum BM25 score threshold.
            exclude_pinned: Skip pinned structured memories (useful for auto-recall).
            record_access: Update access count/timestamp on matched structured memories.
        """
        q_tokens = tokenize_text(query)
        if not q_tokens:
            return []

        sc = str(scope or "all").strip().lower()
        docs: list[_SearchDoc] = []
        if sc in ("all", "memories"):
            docs.extend(self._collect_memory_docs(exclude_pinned=exclude_pinned))
            if not exclude_pinned:
                docs.extend(self._collect_memory_md_docs())
        if sc in ("all", "logs"):
            docs.extend(self._collect_log_docs())
        if sc in ("all", "sessions"):
            docs.extend(self._collect_session_docs())

        hits = _bm25_rank(q_tokens, docs, limit=limit, min_score=min_score)
        if record_access:
            matched_ids = [h.id for h in hits if h.source == "memory" and h.id]
            if matched_ids:
                self.touch_hits(matched_ids)
        return hits

    def recall_for_prompt(
        self,
        user_text: str,
        *,
        limit: int = 4,
        min_score: float = 1.2,
    ) -> list[MemorySearchHit]:
        """Retrieve high-relevance unpinned structured memories for automatic turn injection."""
        if len(str(user_text or "").strip()) < 2:
            return []
        return self.search(
            user_text,
            scope="memories",
            limit=limit,
            min_score=min_score,
            exclude_pinned=True,
            record_access=True,
        )


default_memory_store = MemoryStore()
