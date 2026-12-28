---
name: credentials
title: 本地凭证中心
description: 统一管理用户本地连接凭证（查看脱敏别名清单，或触发本地终端安全录入新凭证，密码绝不经过模型）
entry: scripts/cred_store.py
command: /cred
command_desc_key: cmd.desc.cred
command_desc: 安全管理本地凭证（/cred list | add <别名> | del <别名>）
command_readonly: default, list, ls
enabled: true
confirm: false
---

# 本地凭证中心技能（credentials）

本技能是所有本地连接凭证（数据库、后续 API 等）的统一管理入口，严格遵守以下安全规则：

1. **绝不索要明文密码**：禁止让用户在聊天框里直接发送密码或密钥。
2. **新增凭证走本地接管**：当用户希望新增、绑定或保存一个数据库连接/服务凭证时，调用 `cred_request_add(alias, conn_type, note)`；本地终端会自动接管让用户隐藏输入密码并测试保存，返回结果中只包含脱敏后的别名信息。
3. **跨技能按别名复用**：调用 `cred_list` 查看所有已保存别名，再将别名传给业务技能（例如 `db_list_tables(conn="his_prod")`、`db_query_sql(conn="his_prod", sql="...")`）。
