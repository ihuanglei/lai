"""Local read-only relational database tools (SQLite / MySQL / PostgreSQL).

Connection credentials are read strictly from local `.secrets.json` or `.env` and never sent to Colab.
"""

from __future__ import annotations

import os
import re
import sqlite3
import urllib.parse
from typing import Any

from core.secrets import get_secret_url, list_db_aliases

ALLOWED_PREFIXES = ("SELECT", "WITH", "SHOW", "DESCRIBE", "DESC", "EXPLAIN", "PRAGMA")
FORBIDDEN_WORDS_RE = re.compile(
    r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|TRUNCATE|CREATE|GRANT|REVOKE|ATTACH|DETACH|VACUUM|CALL|EXEC|EXECUTE|LOAD_FILE|OUTFILE|DUMPFILE)\b|\bREPLACE\s+INTO\b",
    re.IGNORECASE,
)


def get_db_url(conn: str = "") -> str:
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


def test_db_connection(db_url: str) -> str:
    """Verify database connectivity (used by local credential setup) and return the dialect name."""
    kind, conn = connect_db(db_url)
    try:
        cur = conn.cursor()
        cur.execute("SELECT 1")
        cur.fetchone()
        return kind
    finally:
        conn.close()


def validate_readonly_sql(sql: str) -> str:
    cleaned = sql.strip().rstrip(";").strip()
    if not cleaned:
        raise ValueError("SQL 语句不能为空。")
    # Reject multi-statement queries containing semicolons
    if ";" in cleaned:
        raise ValueError("为保证安全，禁止包含多条 SQL 语句（不允许出现分号）。")
    # Strip leading SQL comments before inspecting the statement keyword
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
        # sqlite:///./demo.db -> ./demo.db ; sqlite:////abs/path.db -> /abs/path.db
        db_path = urllib.parse.unquote(parsed.path or "")
        if db_url.startswith("sqlite:////"):
            stripped = db_path.lstrip("/")
            # Preserve Windows drive-letter paths (e.g. C:/path/demo.db) without leading '/'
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
        # Enforce read-only transactions at the database session level
        try:
            with conn.cursor() as cur:
                cur.execute("SET SESSION TRANSACTION READ ONLY")
        except Exception:
            pass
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
        # Enforce read-only transactions at the PostgreSQL session level
        try:
            with conn.cursor() as cur:
                cur.execute("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY")
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
        return "postgres", conn

    raise ValueError(f"暂不支持的数据库协议: {scheme}（支持 sqlite / mysql / postgresql）")


def _run_fetch(sql: str, max_rows: int = 50, conn_alias: str = "") -> dict[str, Any]:
    db_url = get_db_url(conn_alias)
    kind, conn = connect_db(db_url)
    try:
        cur = conn.cursor()
        cur.execute(sql)
        cols = [d[0] for d in (cur.description or [])]
        rows = cur.fetchmany(max_rows + 1)
        truncated = len(rows) > max_rows
        if truncated:
            rows = rows[:max_rows]
        records = [dict(zip(cols, row)) for row in rows]
        return {
            "dialect": kind,
            "columns": cols,
            "row_count": len(records),
            "truncated": truncated,
            "rows": records,
        }
    finally:
        conn.close()


def _match_keywords(keywords: list[str], name: str, comment: str) -> bool:
    if not keywords:
        return True
    haystack = f"{name} {comment}".lower()
    return any(k in haystack for k in keywords)


def db_list_tables(conn: str = "", keyword: str = "") -> dict[str, Any]:
    """List database tables with comments and estimated row counts; supports multi-keyword OR filtering."""
    db_url = get_db_url(conn)
    kind, db_conn = connect_db(db_url)
    keywords = [k.lower() for k in re.split(r"[\s,，、|/]+", (keyword or "").strip()) if k]
    try:
        cur = db_conn.cursor()
        tables: list[dict[str, Any]] = []
        if kind == "sqlite":
            cur.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
            for (name,) in cur.fetchall():
                if _match_keywords(keywords, str(name), ""):
                    tables.append({"name": name, "comment": ""})
        elif kind == "mysql":
            cur.execute(
                "SELECT table_name, IFNULL(table_comment, ''), IFNULL(table_rows, 0) "
                "FROM information_schema.tables "
                "WHERE table_schema = DATABASE() ORDER BY table_name"
            )
            for name, comment, rows in cur.fetchall():
                if _match_keywords(keywords, str(name), str(comment)):
                    tables.append({"name": name, "comment": str(comment), "est_rows": int(rows or 0)})
        else:
            cur.execute(
                "SELECT c.relname, COALESCE(obj_description(c.oid, 'pg_class'), ''), COALESCE(c.reltuples::bigint, 0) "
                "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = 'public' AND c.relkind = 'r' ORDER BY c.relname"
            )
            for name, comment, rows in cur.fetchall():
                if _match_keywords(keywords, str(name), str(comment)):
                    tables.append({"name": name, "comment": str(comment), "est_rows": int(rows or 0)})

        truncated = len(tables) > 120
        return {
            "dialect": kind,
            "conn": conn or "default",
            "keyword": keyword,
            "count": len(tables),
            "truncated": truncated,
            "tables": tables[:120],
        }
    finally:
        db_conn.close()


def db_describe_table(table_name: str, conn: str = "") -> dict[str, Any]:
    """Describe columns, types, nullability, and comments for the given table."""
    if not re.fullmatch(r"[A-Za-z0-9_.\-]+", table_name.strip()):
        raise ValueError(f"非法表名: {table_name}")
    safe_name = table_name.strip()
    db_url = get_db_url(conn)
    kind, db_conn = connect_db(db_url)
    try:
        cur = db_conn.cursor()
        if kind == "sqlite":
            cur.execute(f'PRAGMA table_info("{safe_name}")')
            cols = [
                {"name": r[1], "type": r[2], "not_null": bool(r[3]), "pk": bool(r[5]), "comment": ""}
                for r in cur.fetchall()
            ]
        elif kind == "mysql":
            quoted_mysql = ".".join(f"`{part}`" for part in safe_name.split(".") if part)
            cur.execute(f"SHOW FULL COLUMNS FROM {quoted_mysql}")
            cols = [
                {
                    "name": r[0],
                    "type": r[1],
                    "nullable": r[3],
                    "key": r[4],
                    "default": r[5],
                    "comment": r[8] or "",
                }
                for r in cur.fetchall()
            ]
        else:
            cur.execute(
                "SELECT a.attname, format_type(a.atttypid, a.atttypmod), "
                "CASE WHEN a.attnotnull THEN 'NO' ELSE 'YES' END, "
                "COALESCE(col_description(a.attrelid, a.attnum), '') "
                "FROM pg_attribute a "
                "JOIN pg_class c ON c.oid = a.attrelid "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = 'public' AND c.relname = %s AND a.attnum > 0 AND NOT a.attisdropped "
                "ORDER BY a.attnum",
                (safe_name,),
            )
            cols = [
                {"name": r[0], "type": r[1], "nullable": r[2], "comment": r[3]}
                for r in cur.fetchall()
            ]
        return {"dialect": kind, "conn": conn or "default", "table": safe_name, "columns": cols}
    finally:
        db_conn.close()


def db_query_sql(sql: str, limit: int = 50, conn: str = "") -> dict[str, Any]:
    """Execute a read-only SQL query and return up to `limit` rows (capped at 100)."""
    safe_sql = validate_readonly_sql(sql)
    safe_limit = max(1, min(int(limit or 50), 100))
    return _run_fetch(safe_sql, max_rows=safe_limit, conn_alias=conn)


TOOLS = [
    {
        "name": "db_list_tables",
        "label": "查看数据表",
        "label_arg": ("keyword", "conn"),
        "description": "列出本地数据库中的表名、中文表注释和估算行数，支持用 keyword 模糊检索表名或注释",
        "requires_confirm": False,
        "parameters": {
            "type": "object",
            "properties": {
                "conn": {
                    "type": "string",
                    "description": "可选：本地已保存的数据库连接别名（留空则使用默认库）",
                },
                "keyword": {
                    "type": "string",
                    "description": "可选：按表名或中文注释模糊过滤，支持空格分隔多个关键词一次 OR 匹配（如 '消费 费用 支付 订单'）",
                },
            },
        },
        "handler": db_list_tables,
    },
    {
        "name": "db_describe_table",
        "label": "查看表结构",
        "label_arg": "table_name",
        "description": "查看指定数据表的字段结构（列名、类型、主键等）",
        "requires_confirm": False,
        "parameters": {
            "type": "object",
            "properties": {
                "table_name": {
                    "type": "string",
                    "description": "要查看结构的表名",
                },
                "conn": {
                    "type": "string",
                    "description": "可选：本地已保存的数据库连接别名（留空则使用默认库）",
                },
            },
            "required": ["table_name"],
        },
        "handler": db_describe_table,
    },
    {
        "name": "db_query_sql",
        "label": "查询数据库",
        "label_arg": "conn",
        "description": "执行只读 SELECT SQL 查询并返回最多 limit 行结果",
        "requires_confirm": True,
        "parameters": {
            "type": "object",
            "properties": {
                "sql": {
                    "type": "string",
                    "description": "只读 SQL 查询语句（仅允许 SELECT / WITH / SHOW / DESCRIBE / EXPLAIN）",
                },
                "limit": {
                    "type": "integer",
                    "description": "最多返回的行数，默认 50，最大 100",
                },
                "conn": {
                    "type": "string",
                    "description": "可选：本地已保存的数据库连接别名（留空则使用默认库）",
                },
            },
            "required": ["sql"],
        },
        "handler": db_query_sql,
    },
]
