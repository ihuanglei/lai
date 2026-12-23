---
name: db
title: 本地数据库
description: 查询用户本地配置的关系型数据库（严格只读，支持 SQLite / MySQL / PostgreSQL）
entry: scripts/db_tools.py
enabled: true
confirm: true
---

# 本地只读数据库技能（db）

当用户需要查询或统计本地数据库数据时，按以下步骤**自主探索、减少打扰用户**：

1. **第一步：自动确认连接（不让用户背命令）**：
   - 先调用 `load_skill("credentials")` → `cred_list` 检查已有连接别名；
   - 若只有 1 个数据库别名，直接使用它，不要多问；若有多个库，用 `ask_user` 让用户点选；
   - 若尚无任何数据库连接，直接调用 `cred_request_add(alias="his", conn_type="mysql", note="...")` 让本地终端接管录入。
2. **第二步：高效自主找表与看结构（不要把“选哪张表”甩给用户！）**：
   - 用户通常不记得底层表名！调用 `db_list_tables(conn=..., keyword=...)` 时，**把多个同义关键词用空格一次传入**（如 `keyword="消费 费用 支付 订单 payment"`）一次查齐，不要拆成多次单关键词搜索；
   - 结合**表名、中文表注释和估算行数**自己锁定最相关的 1~2 张候选表，调用 `db_describe_table` 看字段与中文注释确认；
   - **不要把一堆英文表名扔给用户选**，除非确实存在多张含义高度重叠、无法靠表结构和注释区分的表。
3. **第三步：精准查数与排错（禁止重复跑相同失败 SQL！）**：
   - 如果某条带枚举过滤条件（如 `status = 0`）的查询返回 0 行或 `NULL`，**绝对不要重复执行相同条件的查询**！下一步直接用 `SELECT status, COUNT(*) ... GROUP BY status` 查清真实枚举值再统计；
   - 如果用户目标已明确（如“统计 11 月消费”），看清字段后直接查出结果；如果需求较宽泛，基于真实字段用 `ask_user` 确认维度。
4. **严格只读与控制返回量**：`db_query_sql` 仅允许 `SELECT` / `WITH` / `SHOW` / `DESCRIBE` / `EXPLAIN`，明细查询务必带 `LIMIT`（建议不超过 50 行）；统计汇总优先在 SQL 里用 `COUNT` / `GROUP BY`；按时间筛选时优先使用 SQL 内置 `NOW()` / `CURDATE()`。
5. **异常处理**：若工具因缺少驱动、网络不通或权限不足报错，不要反复重试同一个失败调用，直接简洁告知原因并停止本轮。
