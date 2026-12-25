---
name: connect
title: 聊天消息发送
description: 通过已配置的聊天连接器（如飞书）主动发送 Markdown 消息或本地文件给自己或指定群聊
entry: scripts/connect_tools.py
enabled: true
confirm: true
eager: true
---

# 聊天消息与文件发送技能（connect）

当用户要求**把当前总结、提醒、查询结果或本地文件（如导出的 Excel/文档）主动发送到飞书或其他已对接的聊天工具**时，使用本技能：

1. **先确认可用平台**：若不确定用户配置了哪个聊天连接器，先调用 `chat_list_connectors()` 查看已配置的平台列表。
2. **发送文本/Markdown 消息**：调用 `chat_send_message(platform="feishu", text=..., target="")`。
   - `target` 留空时默认发给该平台白名单中配置的用户本人（如用户的 `open_id`）；
   - 如果用户指定了群聊或特定接收人 ID（如 `oc_...` 或 `ou_...`），再填入 `target`。
3. **发送本地文件**：调用 `chat_send_file(platform="feishu", file_path=..., target="")`，将本地文档或导出文件上传并直接发送到聊天窗口。
4. **注意隐私与安全**：发送消息属于对外动作，绝不将密码、私钥或未授权敏感信息发送到外部群聊。
