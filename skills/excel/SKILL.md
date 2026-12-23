---
name: excel
title: Excel 导出
description: 将本地数据库查询结果或整理好的表格数据导出为本地 Excel (.xlsx) 或 CSV 文件（严格保存在 .lai/exports/ 内，明细数据不上传云端）
entry: scripts/excel_tools.py
enabled: true
confirm: true
---

# 本地 Excel 导出技能（excel）

当用户要求把数据库明细、统计汇总或整理好的表格导出为 Excel / CSV 文件时，按以下规范使用本技能：

1. **数据库导出优先用 `excel_export_sql`（隐私最优）**：
   - 先借助 `db` 技能确认目标表和字段结构后，直接把只读 `SELECT` SQL 传给 `excel_export_sql(sql=..., filename=..., conn=...)`；
   - 数据会直接从用户本地数据库导出到本地 `.lai/exports/`，**大批量明细不会经过远程大模型**，既安全又不会撑爆上下文。
2. **对话整理结果导出用 `excel_export_rows`**：
   - 如果要导出的是已经统计好的汇总表或从 Markdown 提取的数据，传入 `columns` 和 `rows` 调用 `excel_export_rows`。
3. **文件命名与回复简洁**：给用户起一个带业务含义的中文/英文文件名（如 `患者统计_2026-12-21.xlsx`）。**导出成功后，回复中只需说明文件名和导出行数（不要打印任何本地绝对路径）**，本地终端会自动向用户展示可点击的打开按钮和 `/open` 快捷操作。
4. **严格只读 SQL**：`excel_export_sql` 仅允许 `SELECT` / `WITH` 只读语句，默认最多导出 10,000 行（最高 50,000 行）。
