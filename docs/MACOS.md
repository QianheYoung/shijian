# 拾笺 · Shijian macOS 使用指南

本分支（`feat/macos`）在保持 Windows 兼容性的前提下，完成了 macOS（Apple Silicon / Intel）桌面端、本地密钥缓存、MCP 与 HTTP API 的全链路适配。

## 1. 环境准备

推荐使用 `uv` 创建 Python 3.12 虚拟环境：

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -r requirements-macos.txt
```

## 2. 首次获取数据库密钥（一次性）

密钥获取成功后会自动持久化缓存在 `~/Library/Application Support/Shijian/` 下，后续日常使用无需重复获取，也无需关闭 SIP。

- **QQ（NTQQ，无需关闭 SIP）**：
  退出 QQ 后运行：
  ```bash
  .venv/bin/python tools/macos_qq_grab.py
  ```
  在弹出的临时 QQ 窗口登录一次即可自动校验并缓存 `dbKey`（`~/Library/Application Support/Shijian/qq/keys.json`）。

- **微信 4.x**：
  将获取到的 64 位账号主密钥或单库密钥保存到 `~/Library/Application Support/Shijian/wechat4/keys.json`（支持 `PBKDF2-HMAC-SHA512` 256,000 轮自动派生），或通过 `SHIJIAN_WECHAT_KEY` 环境变量传入。

## 3. 启动方式

- **桌面端 GUI**：
  ```bash
  ./run-macos.sh
  ```
- **本地 HTTP API（默认 `127.0.0.1:8737`）**：
  ```bash
  ./run-macos.sh --api 8737
  ```
- **MCP 服务器（stdio JSON-RPC）**：
  在支持 MCP 的 AI 客户端中配置（也可在桌面端「设置 → AI 接口 → MCP 配置」一键复制）：
  ```json
  {
    "mcpServers": {
      "shijian": {
        "command": "/Users/qianhe666/.gemini/antigravity/scratch/shijian/.venv/bin/python",
        "args": [
          "/Users/qianhe666/.gemini/antigravity/scratch/shijian/desktop_main.py",
          "--mcp"
        ]
      }
    }
  }
  ```

## 4. 新增 AI 增强 MCP 工具（共 27 个工具）

在原版 22 个工具基础上，针对 AI 检索与总结场景新增了 5 个高频工具，并让 `shijian_qq_groups` 支持 macOS 本地离线读取：

- `shijian_wechat_search`：微信全库跨会话搜索（支持关键词、发送者、消息类型、日期范围 `start`/`end`）
- `shijian_find_chat`：跨微信与 QQ 按名称模糊查找群聊/联系人，快速定位 `conv` ID
- `shijian_context`：按时间点展开某条命中消息前后的完整对话上下文（`before`/`after`）
- `shijian_recent`：拉取最近 N 小时（默认 24h）的跨平台聊天动态，适合日报与群聊总结
- `shijian_stats`：统计全库或单会话的消息总数、活跃天数、Top 发言人与消息类型分布

