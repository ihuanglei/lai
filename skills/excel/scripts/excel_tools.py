"""Local Excel (.xlsx) / CSV export tools (strictly confined to `.lai/exports/`).

Features:
- `excel_export_sql` queries the local DB directly and writes `.xlsx`/`.csv` locally (zero row data sent to Colab).
- `excel_export_rows` exports pre-aggregated rows to `.xlsx` or `.csv`.
- Includes styled headers, frozen top row, auto-filter, CJK-aware column widths, `.backups/` snapshots, and atomic writes.
"""

from __future__ import annotations

import csv
import datetime
import os
import re
import shutil
import tempfile
import unicodedata
from pathlib import Path
from typing import Any

from core.workspace import get_workspace_dir


def _get_exports_dir() -> tuple[Path, Path]:
    root = get_workspace_dir()
    exports = (root / "exports").resolve()
    exports.mkdir(parents=True, exist_ok=True)
    return exports, root


def _resolve_export_path(filename: str) -> tuple[Path, Path]:
    clean = (filename or "").strip().lstrip("/")
    if not clean:
        ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        clean = f"export_{ts}.xlsx"
    if not clean.lower().endswith((".xlsx", ".csv")):
        clean += ".xlsx"

    exports_dir, root = _get_exports_dir()
    target = (exports_dir / clean).resolve(strict=False)
    try:
        target.relative_to(exports_dir)
    except ValueError as exc:
        raise PermissionError(f"越权拦截：导出文件必须位于 `{exports_dir}` 内，已拒绝 `{filename}`") from exc

    for part in target.relative_to(exports_dir).parts:
        if part.startswith("."):
            raise PermissionError(f"安全拦截：不允许导出为隐藏路径 `{part}`")
    return target, root


def _backup_if_exists(target: Path, root: Path) -> str | None:
    if not target.is_file():
        return None
    rel = target.relative_to(root)
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_dir = root / ".backups" / rel.parent
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup_path = backup_dir / f"{target.name}.{ts}.bak"
    shutil.copy2(target, backup_path)
    return str(backup_path)


def _display_width(val: Any) -> int:
    s = "" if val is None else str(val)
    width = 0
    for ch in s:
        width += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return width


_ILLEGAL_XML_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _normalize_cell(val: Any) -> Any:
    if val is None or isinstance(val, (int, float, bool)):
        return val
    if isinstance(val, str):
        return _ILLEGAL_XML_CHARS_RE.sub("", val)
    if isinstance(val, (datetime.datetime, datetime.date, datetime.time)):
        return val.isoformat(sep=" ") if isinstance(val, datetime.datetime) else val.isoformat()
    return _ILLEGAL_XML_CHARS_RE.sub("", str(val))


def _write_csv(target: Path, columns: list[str], rows: list[list[Any]]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=".tmp_", suffix=".csv")
    try:
        # Use utf-8-sig (with BOM) so Excel opens CJK text without garbled characters
        with os.fdopen(fd, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f)
            if columns:
                writer.writerow(columns)
            for row in rows:
                writer.writerow([_normalize_cell(v) for v in row])
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _write_xlsx(target: Path, columns: list[str], rows: list[list[Any]], sheet_name: str) -> None:
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Font, PatternFill
        from openpyxl.utils import get_column_letter
    except ImportError as exc:
        raise RuntimeError(
            "导出 .xlsx 需要在本地 `.venv` 安装 openpyxl：`.venv/bin/pip install openpyxl`"
            "（或把文件名后缀改为 `.csv` 直接免依赖导出）。"
        ) from exc

    wb = Workbook()
    ws = wb.active
    safe_sheet = (sheet_name or "数据").strip()[:31] or "数据"
    for bad in ("\\", "/", "*", "?", ":", "[", "]"):
        safe_sheet = safe_sheet.replace(bad, "_")
    ws.title = safe_sheet

    header_fill = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
    header_font = Font(bold=True, color="FFFFFF")
    header_align = Alignment(horizontal="center", vertical="center")

    col_widths: list[int] = [_display_width(c) for c in columns]

    if columns:
        ws.append(columns)
        for col_idx in range(1, len(columns) + 1):
            cell = ws.cell(row=1, column=col_idx)
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = header_align
        ws.freeze_panes = "A2"

    for row in rows:
        norm = [_normalize_cell(v) for v in row]
        ws.append(norm)
        for i, v in enumerate(norm):
            w = _display_width(v)
            if i < len(col_widths):
                if w > col_widths[i]:
                    col_widths[i] = w
            else:
                col_widths.append(w)

    if columns:
        last_col = get_column_letter(len(columns))
        ws.auto_filter.ref = f"A1:{last_col}{max(1, len(rows) + 1)}"

    for i, w in enumerate(col_widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = min(max(w + 4, 10), 50)

    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=".tmp_", suffix=".xlsx")
    os.close(fd)
    try:
        wb.save(tmp_name)
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _export_table(
    columns: list[str],
    rows: list[list[Any]],
    filename: str,
    sheet_name: str = "数据",
) -> dict[str, Any]:
    target, root = _resolve_export_path(filename)
    backup = _backup_if_exists(target, root)
    if target.suffix.lower() == ".csv":
        _write_csv(target, columns, rows)
    else:
        _write_xlsx(target, columns, rows, sheet_name=sheet_name)
    return {
        "status": "exported",
        "filename": target.name,
        "file": str(target),
        "relative_path": str(target.relative_to(root)),
        "columns": columns,
        "row_count": len(rows),
        "size_bytes": target.stat().st_size,
        "backup": backup,
    }


def excel_export_sql(
    sql: str,
    filename: str,
    conn: str = "",
    sheet_name: str = "数据",
    max_rows: int = 10000,
) -> dict[str, Any]:
    """Run a read-only SQL query locally and export directly to `.lai/exports/` (rows never leave localhost)."""
    from core.db import DatabaseConfigError, connect_db, get_db_url, validate_readonly_sql

    safe_sql = validate_readonly_sql(sql)
    safe_limit = max(1, min(int(max_rows or 10000), 50000))

    try:
        db_url = get_db_url(conn)
    except DatabaseConfigError as exc:
        if exc.code == "alias_not_found":
            raise RuntimeError(
                f"未找到名为 `{exc.alias}` 的本地数据库连接。当前可用别名: {exc.available}。"
                "请先调用 `load_skill('credentials')` 后调用 `cred_request_add` 引导用户在本地录入。"
            ) from exc
        if exc.code == "multiple_aliases":
            raise RuntimeError(
                f"本地保存了多个数据库连接 {exc.available}，请用 `ask_user` 让用户选择目标库后传入 `conn` 参数。"
            ) from exc
        raise RuntimeError(
            "本地尚未配置任何数据库连接，请先调用 `load_skill('credentials')` 后调用 `cred_request_add` 录入。"
        ) from exc
    kind, db_conn = connect_db(db_url)
    try:
        cur = db_conn.cursor()
        cur.execute(safe_sql)
        columns = [d[0] for d in (cur.description or [])]
        raw_rows = cur.fetchmany(safe_limit + 1)
        truncated = len(raw_rows) > safe_limit
        if truncated:
            raw_rows = raw_rows[:safe_limit]
        rows = [list(r) for r in raw_rows]
    finally:
        db_conn.close()

    res = _export_table(columns, rows, filename=filename, sheet_name=sheet_name)
    res["dialect"] = kind
    res["conn"] = conn or "default"
    res["truncated"] = truncated
    return res


def excel_export_rows(
    columns: list[str],
    rows: list[list[Any]],
    filename: str,
    sheet_name: str = "数据",
) -> dict[str, Any]:
    """Export structured columns and rows to an Excel (.xlsx) or CSV file under `.lai/exports/`."""
    if not isinstance(columns, list) or not isinstance(rows, list):
        raise ValueError("columns 和 rows 必须为列表")
    clean_cols = [str(c) for c in columns]
    clean_rows = [list(r) if isinstance(r, (list, tuple)) else [r] for r in rows]
    return _export_table(clean_cols, clean_rows, filename=filename, sheet_name=sheet_name)


TOOLS = [
    {
        "name": "excel_export_sql",
        "label": "导出 SQL 到 Excel",
        "label_arg": "filename",
        "description": "在本地直接执行只读 SELECT SQL 并将结果导出为 .lai/exports/ 下的 Excel(.xlsx) 或 CSV（明细 0 上云）",
        "requires_confirm": True,
        "parameters": {
            "type": "object",
            "properties": {
                "sql": {
                    "type": "string",
                    "description": "只读 SELECT / WITH 查询语句",
                },
                "filename": {
                    "type": "string",
                    "description": "导出文件名（如 '患者统计_2026-12-21.xlsx' 或 '.csv'）",
                },
                "conn": {
                    "type": "string",
                    "description": "可选：本地数据库连接别名（留空使用默认库）",
                },
                "sheet_name": {
                    "type": "string",
                    "description": "工作表名称，默认 '数据'",
                },
                "max_rows": {
                    "type": "integer",
                    "description": "最多导出行数，默认 10000，上限 50000",
                },
            },
            "required": ["sql", "filename"],
        },
        "handler": excel_export_sql,
    },
    {
        "name": "excel_export_rows",
        "label": "导出表格到 Excel",
        "label_arg": "filename",
        "description": "将已整理好的表头与多行数据直接导出为 .lai/exports/ 下的 Excel(.xlsx) 或 CSV 文件",
        "requires_confirm": True,
        "parameters": {
            "type": "object",
            "properties": {
                "columns": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "表头列名列表",
                },
                "rows": {
                    "type": "array",
                    "items": {"type": "array"},
                    "description": "二维行数据列表",
                },
                "filename": {
                    "type": "string",
                    "description": "导出文件名（如 '汇总报表.xlsx'）",
                },
                "sheet_name": {
                    "type": "string",
                    "description": "工作表名称，默认 '数据'",
                },
            },
            "required": ["columns", "rows", "filename"],
        },
        "handler": excel_export_rows,
    },
]
