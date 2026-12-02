# MusicPilot MCP

给 AI Agent（Hermes）用的 MusicPilot 业务层 MCP，8 个工具：`search_music`（auto/platform/pan）、`download_music`、
`download_pan_music`、`get_download_task`、`list_download_tasks`、`cancel_download_task`、`review_pan_download`、`search_library`。
只通过 MusicPilot 的 HTTP API（`/api/search`、`/api/download` 的 `songs` 来源、`/api/job(s)`、`/api/job/cancel`、`/api/pan/*`）工作，
不 import `src/`。检索顺序同 MusicPilot：音乐平台（网易云）优先，平台**完全没有**才去网盘（平台只是限流/出错时不去网盘凑数）。
网盘文件的标签不可信，所以**不直接入库**：下载后进待审核区，由用户在对话里对比「原标签 vs 推荐标签」后选 use_proposed / keep_original / reject。

## 运行
```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
# 配置全是环境变量（凭据请放权限 600 的文件，用 systemd EnvironmentFile 注入，见 musicpilot-mcp.service）
MUSICPILOT_URL=http://<host>:5119  MUSICPILOT_USER=admin  MUSICPILOT_PASSWORD=...   # MusicPilot 页面的 Basic 认证
MUSICPILOT_MCP_TOKEN=...                                                              # MCP 的 Bearer token（自定）
MCP_HOST=0.0.0.0 MCP_PORT=8765 MCP_ALLOWED_HOSTS=<对外访问的 host:port，逗号分隔>
.venv/bin/python server.py       # streamable HTTP，路径 /mcp，头 Authorization: Bearer <token>
```
Agent 侧（如 Hermes）：`hermes mcp add`，URL `http://<MCP主机>:8765/mcp`，带 Bearer 头。

## 测试
`mcp` 包只装在本目录 `.venv`（主项目/镜像不依赖它）：
```bash
mcp_server/.venv/bin/python -m pytest tests/test_mcp_server.py     # 70 个，假 MusicPilot，仅本机回环
```
主项目 venv 跑全套测试时该文件会因缺 `mcp` 自动跳过。

## 边界
- 不暴露登录、设置、歌单管理、推荐联动等管理接口；取消只取消任务，不删文件。
- 返回里不带服务器路径、cookie；错误信息不含地址和密码。
- 音乐库（Navidrome）**不在 MCP 里另配**：`search_library` 和网盘下载前的判重都用 MusicPilot 页面里已配置的那份（联动开启时用联动里的）。MusicPilot 没配置音乐库 → 下载的歌直接保存到下载目录；配置了 → 网盘下载前自动判重，库里已有就跳过（`force=true` 可强制）。
- 网盘搜索：多词会拆成单词分别搜再按「文件路径含全部词」过滤（真机上 OpenList 多词搜索要 45~90 秒且乱配）；没有结果的查询仍可能要约 70 秒，所以对网盘搜索单独放宽超时（170 秒）。
- SDK 用 `mcp` 2.x（`MCPServer`；1.x 的 `FastMCP` 已改名）。
