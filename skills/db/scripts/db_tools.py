"""Local read-only relational database tools (SQLite / MySQL / PostgreSQL).

Connection credentials are read strictly from local `.secrets.json` or `.env` and never sent to Colab.
"""

from __future__ import annotations

import os
import re
import urllib.parse
from typing import Any

from core.db import (
    ALLOWED_PREFIXES,
    DatabaseConfigError,
    FORBIDDEN_WORDS_RE,
    connect_db,
    get_db_url as _core_get_db_url,
    test_db_connection,
    validate_readonly_sql,
)


def get_db_url(conn: str = "") -> str:
    """Resolve DB URL and enrich structured core errors with skill-specific guidance."""
    try:
        return _core_get_db_url(conn)
    except DatabaseConfigError as exc:
        if exc.code == "alias_not_found":
            raise RuntimeError(
                f"未找到名为 `{exc.alias}` 的本地数据库连接。当前可用别名: {exc.available}。"
                "请先调用 `load_skill('credentials')` 后调用 `cred_request_add` 引导用户在本地直接录入该连接。"
            ) from exc
        if exc.code == "multiple_aliases":
            raise RuntimeError(
                f"本地保存了多个数据库连接 {exc.available}，请用 `ask_user` 让用户选择目标库后，传入 `conn` 参数调用。"
            ) from exc
        raise RuntimeError(
            "本地尚未配置任何数据库连接。请不要让用户手动敲命令，直接调用 `load_skill('credentials')` 后调用 `cred_request_add` 让本地终端接管录入。"
        ) from exc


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
        parsed_url = urllib.parse.urlparse(db_url)
        db_name = urllib.parse.unquote(parsed_url.path.lstrip("/")) if kind != "sqlite" else os.path.basename(parsed_url.path)
        return {
            "dialect": kind,
            "conn": conn or "default",
            "database": db_name,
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
            if "." in safe_name:
                pg_schema, pg_table = safe_name.split(".", 1)
            else:
                pg_schema, pg_table = "public", safe_name
            cur.execute(
                "SELECT a.attname, format_type(a.atttypid, a.atttypmod), "
                "CASE WHEN a.attnotnull THEN 'NO' ELSE 'YES' END, "
                "COALESCE(col_description(a.attrelid, a.attnum), '') "
                "FROM pg_attribute a "
                "JOIN pg_class c ON c.oid = a.attrelid "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = %s AND c.relname = %s AND a.attnum > 0 AND NOT a.attisdropped "
                "ORDER BY a.attnum",
                (pg_schema, pg_table),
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
        "description": "执行只读 SELECT SQL 查询并返回最多 limit 行结果；SQL 中直接写表名（勿把连接别名当作库名前缀），通过 conn 参数指定连接别名",
        "requires_confirm": True,
        "parameters": {
            "type": "object",
            "properties": {
                "sql": {
                    "type": "string",
                    "description": "只读 SQL 查询语句（仅允许 SELECT / WITH / SHOW / DESCRIBE / EXPLAIN）；直接写表名，不要用连接别名做前缀（如勿写 alias.table）",
                },
                "limit": {
                    "type": "integer",
                    "description": "最多返回的行数，默认 50，最大 100",
                },
                "conn": {
                    "type": "string",
                    "description": "本地已保存的数据库连接别名（例如 his；与 db_list_tables 保持一致，留空则使用默认库）",
                },
            },
            "required": ["sql"],
        },
        "handler": db_query_sql,
    },
]
