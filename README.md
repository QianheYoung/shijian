# 拾笺 · Shijian

在 Windows 上浏览、搜索和导出 QQ 与微信聊天记录。支持 MCP 和 HTTP API，让 AI 客户端也能读取、检索聊天档案。

## 下载与使用

适用于 Windows 10 / 11 x64。下载后双击运行，无需另装 Python。

| 版本 | 数据源 |
| --- | --- |
| [拾笺](https://github.com/shiroko20061214/shijian/releases/latest/download/Shijian.exe) | QQ（NTQQ） |
| [拾笺 Plus](https://github.com/shiroko20061214/shijian/releases/latest/download/Shijian-Plus.exe) | QQ（NTQQ）与微信 4.x（已验证 4.2.1），启动需管理员权限 |

在「数据源」里选择本机账号，或打开已有的聊天档案。读取本机账号前，请先登录对应客户端。其他版本与 SHA-256 校验文件见[发布页](https://github.com/shiroko20061214/shijian/releases)。

## 主要功能

- **浏览会话**：分开查看群聊和私聊，查看发送者、发送时间与消息详情。Plus 版可在同一个界面切换 QQ 和微信。
- **搜索消息**：按关键词搜索正文。QQ 支持按发送者、日期和消息类型筛选。
- **导出与回看**：将会话保存为 TXT、CSV、JSONL 或 HTML。QQ 还支持 SJDB 档案，可重新打开并检索。
- **接入 AI**：兼容 MCP 的客户端可以查询会话、检索消息和导出记录。脚本可通过本机 HTTP API 调用。

## 文档与许可

- [MCP 配置](mcp/README.md) · [HTTP API 与工具说明](docs/AI_API.md) · [从源码构建](build-desktop.ps1)
- 聊天档案在本机读取、检索和导出。头像与图片可按需联网获取。
- 源码采用 [GPL-3.0](LICENSE) 许可，欢迎公开审计。
