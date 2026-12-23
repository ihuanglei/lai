# LAI · Local AI

基于 Google Colab **L4 (24GB VRAM)** + **Ollama** + **本地解耦 Agent 引擎**的私有推理助手：

- **数据安全**：远程 Ollama 仅监听 `127.0.0.1:11434`，不开公网端口；数据库凭证（`.secrets.json` `0600`）、人设与守则（`.lai/LAI.md` / `.lai/AGENTS.md`）、长期记忆（`.lai/MEMORY.md`）、按天日志（`.lai/logs/`）和导出的 Excel（`.lai/exports/`）全部留在本机。
- **Core 与 UI 彻底解耦**：`core/` 纯标准库事件驱动，零 UI 依赖；`ui/tui/` 基于 Textual 实现现代全屏终端界面，未来可平级扩展 `ui/web/`。
- **多模态与附件**：支持 `Ctrl+V` / `/paste` 粘贴剪贴板截图或文件、直接拖入本地图片/文档，通过 Ollama 原生多模态协议发送。
- **官方规范 Skills**：`skills/` 按 Anthropic / Antigravity 目录结构组织，支持渐进式 `load_skill` 动态加载与 `requires:` 级联解锁。

## 目录结构

```text
lai/
├── lai.sh                 # 本地统一入口（start / sync / chat / tui / ask / status / usage / stop）
├── config.py              # 全局共享配置（默认 L4 35B 模型、端口与参数）
├── requirements.txt       # 本地虚拟环境依赖
├── .env.example           # 本地配置模板
├── locales/               # 界面多语言词条（en / zh，默认 en）
├── remote/                # 上传到 Colab GPU 容器运行的脚本
│   ├── init_model.py      # 安装 Ollama + 拉取模型 + 预热 GPU
│   ├── infer.py           # Colab 127.0.0.1:11434 推理桥梁（支持 --stdio 长连与多模态）
│   └── colab_runner.ipynb # 网页版 Colab 备用入口
├── core/                  # 纯核心引擎（零 UI 依赖，零具体 Skill 依赖）
│   ├── workspace.py       # .lai/ 工作区路径与本地打开/下载辅助
│   ├── skills.py          # SkillRegistry（渐进式加载、模块缓存、Skill 斜杠命令）
│   ├── attachments.py     # 原生多模态图片/纯文本附件与 macOS 剪贴板捕获
│   ├── commands.py        # UI 无关原生斜杠命令注册表
│   ├── events.py          # 结构化事件协议
│   ├── i18n.py            # 纯标准库国际化
│   ├── protocols.py       # UIAdapter 抽象基类 & HeadlessUIAdapter
│   ├── pipe.py            # PersistentColabPipe（单条 SSH 常驻管道 + stderr 异步排空）
│   ├── session.py         # ChatSession（状态、LAI.md/AGENTS.md/MEMORY.md、按天日志）
│   ├── updater.py         # 版本号读取与 Git fast-forward 自动更新
│   └── engine.py          # AgentEngine（通用多步 Tool Calling 循环）
├── skills/                # 完全可插拔技能层（私有技能可放 `.lai/skills/`，自动加载且不入库）
│   ├── credentials/       # 本地凭证中心（脱敏别名 + 通用表单录入 + /cred 命令）
│   ├── db/                # 本地只读数据库（SQLite / MySQL / PostgreSQL，会话级只读事务）
│   ├── excel/             # SQL 本地直导 .xlsx / .csv（明细 0 上云）
│   ├── files/             # 双重沙箱（代码白名单 + macOS sandbox-exec + rg/grep/Python 检索）
│   ├── profile/           # 助手名称、人设、工作守则与长期记忆专用维护技能
│   └── search/            # 联网搜索与网页正文抓取（SSRF 防护）
├── tests/                 # 自动化单元测试（python -m unittest discover -s tests -v）
└── ui/                    # 可插拔前端层
    └── tui/               # Textual 全屏终端版（python -m ui.tui）
```

## 快速开始

### 方式一：一键安装（推荐）

**macOS / Linux**：
```bash
curl -fsSL https://raw.githubusercontent.com/ihuanglei/lai/main/install.sh | bash
```

**Windows (PowerShell)**：
```powershell
irm https://raw.githubusercontent.com/ihuanglei/lai/main/install.ps1 | iex
```

安装完成后即可在任意目录使用全局 `lai` 命令：

```bash
lai chat      # 打开全屏 TUI（离线时可直接在 TUI 内输入 /start 启动 Colab）
lai start     # 启动 Colab L4 实例并初始化 Ollama（T4 可传 lai start T4）
lai usage     # 查看 Colab 计算单元余额
lai update    # 检查并拉取最新版本
lai stop      # 用完释放 Colab 实例（停扣计算单元）
```

### 方式二：手动克隆运行

```bash
# 1. 本地创建虚拟环境并安装依赖
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

# 2. 启动 Colab L4 实例并拉取 Qwen3.5-35B（想用 T4 测试可传 ./lai.sh start T4）
./lai.sh start

# 3. 启动本地全屏 TUI 对话（支持 / 命令、Ctrl+V 贴截图/文件、拖入附件、Ctrl+O 展开思考）
./lai.sh chat   # 或 ./lai.sh tui

# 4. 查看 Colab 计算单元余额
./lai.sh usage

# 5. 用完立刻释放 Colab 实例（停扣计算单元）
./lai.sh stop
```

## 开源协议（License）

本项目采用 **[GNU Affero General Public License v3.0 (AGPL-3.0)](LICENSE)** 开源协议：

- 你可以自由使用、修改与分发本项目代码；
- **任何二次开发、修改版本，以及将修改版本部署为网络/内部服务向用户提供时，均须按 AGPL-3.0 完整开源修改后的源码**；
- 如需用于闭源商业产品或企业定制授权，请联系作者获取单独的商业许可。
