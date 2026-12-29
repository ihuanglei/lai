"""Shared read-only relational database connection helpers (SQLite / MySQL / PostgreSQL).

Kept in `core/` so independent skills (e.g. `db`, `excel`) can share read-only
SQL validation and connection setup without cross-skill imports.
"""

from __future__ import annotations

import os
import re
import sqlite3
import urllib.parse
from typing import Any

from core.secrets import get_secret_url, list_db_aliases

ALLOWED_PREFIXES = ("SELECT", "WITH", "SHOW", "DESCRIBE", "DESC", "EXPLAIN")
FORBIDDEN_WORDS_RE = re.compile(
    r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|TRUNCATE|CREATE|GRANT|REVOKE|ATTACH|DETACH|VACUUM|CALL|EXEC|EXECUTE|LOAD_FILE|OUTFILE|DUMPFILE)\b|\bREPLACE\s+INTO\b",
    re.IGNORECASE,
)


def get_db_url(conn: str = "") -> str:
    """Resolve a connection alias (or default) to its local database URL."""
    alias = (conn or "").strip()
    if alias.lower() in ("default", "none", "null"):
        alias = ""

    if alias:
        url = get_secret_url(alias)
        if not url:
            avail = list_db_aliases()
            raise RuntimeError(
                f"未找到名为 `{alias}` 的本地数据库连接。当前可用别名: {avail}。"
                "请先调用 `load_skill('credentials')` 后调用 `cred_request_add` 引导用户在本地直接录入该连接。"
            )
        return url

    url = os.getenv("LAI_DB_URL", "").strip()
    if url:
        return url

    avail = list_db_aliases()
    if len(avail) == 1:
        only_url = get_secret_url(avail[0])
        if only_url:
            return only_url
    if len(avail) > 1:
        raise RuntimeError(
            f"本地保存了多个数据库连接 {avail}，请用 `ask_user` 让用户选择目标库后，传入 `conn` 参数调用。"
        )
    raise RuntimeError(
        "本地尚未配置任何数据库连接。请不要让用户手动敲命令，直接调用 `load_skill('credentials')` 后调用 `cred_request_add(alias='his', conn_type='mysql')` 让本地终端接管录入。"
    )


def validate_readonly_sql(sql: str) -> str:
    """Validate that `sql` is a single read-only statement without write keywords."""
    cleaned = sql.strip().rstrip(";").strip()
    if not cleaned:
        raise ValueError("SQL 语句不能为空。")
    if ";" in cleaned:
        raise ValueError("为保证安全，禁止包含多条 SQL 语句（不允许出现分号）。")
    no_comment = re.sub(r"^(\s*--[^\n]*\n|\s*/\*.*?\*/\s*)+", "", cleaned, flags=re.DOTALL).strip()
    first_word = no_comment.split(None, 1)[0].upper() if no_comment else ""
    if first_word not in ALLOWED_PREFIXES:
        raise ValueError(f"仅允许只读查询语句（{', '.join(ALLOWED_PREFIXES)}），已拦截: {first_word}")
    if FORBIDDEN_WORDS_RE.search(no_comment):
        raise ValueError("检测到非只读/危险 SQL 关键字，已拦截执行。")
    return cleaned


def connect_db(db_url: str) -> tuple[str, Any]:
    """Open a strictly read-only database connection (SQLite / MySQL / PostgreSQL)."""
    parsed = urllib.parse.urlparse(db_url)
    scheme = parsed.scheme.lower()

    if scheme in ("sqlite", "sqlite3"):
        db_path = urllib.parse.unquote(parsed.path or "")
        if db_url.startswith("sqlite:////"):
            stripped = db_path.lstrip("/")
            db_path = stripped if (len(stripped) >= 2 and stripped[1] == ":") else ("/" + stripped)
        elif db_path.startswith("/"):
            db_path = db_path[1:]
        if not db_path:
            raise ValueError(f"无效的 SQLite 路径: {db_url}")
        encoded_path = urllib.parse.quote(db_path, safe="/:\\")
        conn = sqlite3.connect(f"file:{encoded_path}?mode=ro", uri=True, timeout=10)
        return "sqlite", conn

    if scheme.startswith("mysql"):
        try:
            import pymysql
        except ImportError as exc:
            raise RuntimeError("连接 MySQL 需要在本地 `.venv` 安装驱动：`.venv/bin/pip install pymysql`") from exc
        conn = pymysql.connect(
            host=parsed.hostname or "127.0.0.1",
            port=parsed.port or 3306,
            user=urllib.parse.unquote(parsed.username or ""),
            password=urllib.parse.unquote(parsed.password or ""),
            database=urllib.parse.unquote(parsed.path.lstrip("/")),
            charset="utf8mb4",
            connect_timeout=10,
            read_timeout=30,
        )
        try:
            with conn.cursor() as cur:
                cur.execute("SET SESSION TRANSACTION READ ONLY")
        except Exception as exc:
            try:
                conn.close()
            except Exception:
                pass
            raise RuntimeError(f"无法将 MySQL 会话设为只读模式，已拒绝连接: {exc}") from exc
        return "mysql", conn

    if scheme in ("postgres", "postgresql") or scheme.startswith("postgresql+"):
        driver = None
        try:
            import psycopg as driver  # type: ignore[no-redef]
        except ImportError:
            try:
                import psycopg2 as driver  # type: ignore[no-redef]
            except ImportError as exc:
                raise RuntimeError(
                    "连接 PostgreSQL 需要在本地 `.venv` 安装驱动：`.venv/bin/pip install psycopg[binary]`"
                ) from exc
        normalized_url = (
            "postgresql://" + db_url.split("://", 1)[1]
            if scheme.startswith("postgresql+") and "://" in db_url
            else db_url
        )
        conn = driver.connect(normalized_url, connect_timeout=10)
        try:
            with conn.cursor() as cur:
                cur.execute("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY")
            conn.commit()
        except Exception as exc:
            try:
                conn.rollback()
            except Exception:
                pass
            try:
                conn.close()
            except Exception:
                pass
            raise RuntimeError(f"无法将 PostgreSQL 会话设为只读模式，已拒绝连接: {exc}") from exc
        return "postgres", conn

    raise ValueError(f"暂不支持的数据库协议: {scheme}（支持 sqlite / mysql / postgresql）")


def test_db_connection(db_url: str) -> str:
    """Verify database connectivity and return the dialect name."""
    kind, conn = connect_db(db_url)
    try:
        cur = conn.cursor()
        cur.execute("SELECT 1")
        cur.fetchone()
        return kind
    finally:
        conn.close()
