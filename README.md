# LAI · Local AI

**LAI（Local AI）** 是一个运行在本地终端的私有 AI Agent：算力跑在你的 Google Colab GPU（Ollama）上，而**工具执行、数据库查询、文件读写、长期记忆与对话日志全部留在本机**。

- **本地优先、数据零上云**：远端 Ollama 仅监听 `127.0.0.1`，通过 `colab ssh` 私有通道通信；凭证、记忆、日志与导出的 Excel 全程不离开本机。
- **全屏终端 TUI**：支持流式 Markdown、可折叠思考过程、多模态贴图/拖入文件（`Ctrl+V` / `/attach`），以及内置 `/start`、`/stop`、`/update` 一站式管理。
- **可插拔 Skills 架构**：内置本地文件沙箱、只读数据库查询、Excel 导出、联网搜索与助手档案管理，也支持在 `.lai/skills/` 下扩展私有技能。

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
