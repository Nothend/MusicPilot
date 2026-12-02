# MusicPilot · 佛系云音乐自动下载

[![Docker Hub](https://img.shields.io/docker/pulls/leonautilus/musicpilot?logo=docker)](https://hub.docker.com/r/leonautilus/musicpilot)

把音乐平台里你喜欢的歌，**自动下载成带歌词、封面、歌手信息的无损音乐文件**，放进你自己的音乐库（NAS、Navidrome、Plex 等）。
不用每天手动点下载，也不会重复下载已经有的歌。

> ⚠️ 需要一个**音乐平台会员（VIP）**账号才能下载无损音质；没有会员只能下载 MP3（320k）。

---

## 它能帮你做什么

| 场景 | 怎么用 | 说明 |
|---|---|---|
| **每天的「每日推荐」** | 把喜欢的歌加进一个以当天日期命名的歌单（如 `20261121`） | 程序定时扫描这个歌单，只下载你库里还没有的新歌 |
| **下载某个歌单 / 专辑** | 在网页里粘贴歌单或专辑链接 | 先预览，再全部下载或勾选部分 |
| **听「别人」推荐的新歌** *(可选)* | 接入 [ListenBrainz](https://listenbrainz.org) 与 Navidrome | 自动把它给你生成的推荐歌曲下载到「试听库」，你喜欢的点个红心，就自动移进正式音乐库，不喜欢的 7 天后自动清理 |
| **让 AI 助手帮你找歌、下歌** *(可选)* | 部署自带的 [MCP 服务](#mcp给-ai-agent-用的接口) | 在聊天里对 AI Agent 说「帮我找周杰伦的七里香」，它搜索、列候选、你选、它下载，网盘文件还会先给你审标签 |

主要特点：

- 🎵 **网页操作**：手机扫码登录音乐平台，不用自己抄 Cookie；下载、定时任务、任务记录都在网页里完成。
- 🏷️ **标签齐全**：自动写入歌名、歌手、专辑、年份、歌词（含翻译）、封面。
- 🔁 **不重复下载**：能和 Navidrome / music-tag-web 比对，库里已有的直接跳过。
- 🛡️ **安全**：文件先写临时文件、校验完整才改名，不会留下半截文件；推荐联动只往正式音乐库里**新增**文件，绝不覆盖、不删除。
- 📱 **手机友好**：页面适配手机，下载完成可用 [Bark](https://github.com/Finb/Bark) 推送到手机（可选）。
- 🤖 **AI 就绪**：自带 MCP 服务（`mcp_server/`），AI Agent 可以直接搜索、下载、审核网盘文件，见 [MCP 章节](#mcp给-ai-agent-用的接口)。

> 它**不是**批量下载工具：设计目标是「日常增量更新」（每天 30 首左右），请合理使用。

---

## 3 分钟上手（Docker）

你需要一台能跑 Docker 的机器（群晖 / 绿联 / 威联通 NAS、Linux 服务器、软路由都行）。

**1. 新建一个文件夹，放入 `docker-compose.yml`：**

```yaml
services:
  musicpilot:
    image: leonautilus/musicpilot:latest
    container_name: musicpilot
    restart: always
    ports:
      - "5119:5119"                 # 网页端口
    volumes:
      - ./downloads:/app/downloads  # 歌曲下载到这里（可改成你的音乐目录）
      - ./data:/app/data            # 登录信息、设置、记录（请定期备份）
    environment:
      - TZ=Asia/Shanghai            # 时区，务必设对
      - WEB_PORT=5119
      - WEB_PASSWORD=请改成你自己的密码   # 网页登录密码，用户名是 admin
```

**2. 启动：**

```bash
docker compose up -d
```

**3. 打开 `http://你的机器IP:5119`**，输入用户名 `admin` 和刚才设的密码，用音乐平台 App 扫码登录，就可以在「音乐平台下载」页下载每日推荐或歌单了。

**4. 想每天自动下载？** 到「推荐 → 手动下载… → 定时任务」添加一个定时任务（例如「每日推荐」每天 21:00）。

> 💡 **强烈建议设置 `WEB_PASSWORD`**：网页里能操作你的音乐平台登录凭证。不要把 5119 端口直接暴露到公网。

---

## MCP：给 AI Agent 用的接口

MusicPilot 自带一个 **MCP（Model Context Protocol）服务**，让 AI Agent（Claude 等支持 MCP 的助手）用对话替你完成找歌、下载、审核：

> 「帮我找周杰伦的七里香」→ Agent 搜索（网易云优先，平台完全没有才搜网盘）→ 列出编号候选 → **你选一个** → 下载入库。
> 网盘来源的文件标签不可信（常带广告/网址），**不会直接入库**：先下到待审核区，Agent 把「原标签 vs 推荐标签」摆给你，你确认后才移入音乐库。

**8 个工具**：`search_music`（auto/platform/pan 三种来源）、`download_music`、`download_pan_music`、`get_download_task`、`list_download_tasks`、`cancel_download_task`、`review_pan_download`、`search_library`。只走 MusicPilot 的 HTTP API，不暴露登录、设置等管理接口；库里已有的歌自动跳过。

**部署（3 步，需要 Python 3.10+，可与 MusicPilot 同机或分机）**：

```bash
cd mcp_server
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
# 环境变量：MUSICPILOT_URL / MUSICPILOT_USER / MUSICPILOT_PASSWORD（网页的 Basic 认证）
#          MUSICPILOT_MCP_TOKEN（自定一个强 token） MCP_HOST / MCP_PORT / MCP_ALLOWED_HOSTS
.venv/bin/python server.py     # streamable HTTP，路径 /mcp
```

长期运行建议用 systemd（模板 `mcp_server/musicpilot-mcp.service`，凭据放权限 600 的 env 文件注入，别写进单元文件）。
Agent 侧配置：URL `http://<MCP主机>:8765/mcp`，请求头 `Authorization: Bearer <token>`。

> ⚠️ MCP 端口和 5119 一样**不要暴露公网**：拿到 token 就能替你下载。建议只绑内网地址并设置 `MCP_ALLOWED_HOSTS` 白名单。

完整说明（环境变量、鉴权、测试、边界）见 **[mcp_server/README.md](mcp_server/README.md)**。

---

## 页面一览

| 标签页 | 用来做什么 |
|---|---|
| **推荐** | ListenBrainz 推荐联动：概览、需要你处理的事项（待选择 / 疑似重复 / 红心解析不出 MBID）、推荐歌单（不用这个功能可忽略） |
| **手动下载**（推荐页右上角） | 手动下载：选来源（每日推荐 / 今日日期歌单 / 我的歌单 / 任意歌单或专辑链接）→ 预览 → 下载；定时任务：设置每天几点自动下载什么，可随时启用 / 停用 / 立即运行 |
| **记录** | 每次任务的结果（推荐联动在上、下载在下），下载逐首可查；失败会写明原因（无版权、VIP 专享、需购买……） |
| **设置** | 推荐来源（ListenBrainz、策略、同步时间）、下载渠道（账号、音质、去重）、音乐库与整理（Navidrome、目录、清理、红心同步）、通知 |

---

## 常用设置

- **音质**：默认无损（`lossless`）。可选标准 / 极高 / 无损 / Hi-Res / 沉浸环绕声 / 超清母带（需 VIP）。
- **不是会员但朋友是？** 可在「设置 → 下载账号」添加一个VIP 会员账号的登录凭证，下载时借用它的权限（歌单仍用你自己的账号获取）。
- **接入音乐库去重**：在「设置 → 音乐库与整理 → 音乐库去重」选择 Navidrome 或 music-tag-web 并填写地址，库里已有的歌会被自动跳过。
- **手机通知**：在「设置 → 通知」填写 Bark 地址，每轮下载完推送结果。

---

## 进阶：ListenBrainz 推荐联动（可选）

如果你用 **Navidrome** 听歌并开启了 **ListenBrainz** 记录，ListenBrainz 会根据你的口味每天、每周生成推荐歌单。开启本功能后：

```
ListenBrainz 推荐 → 你库里有的直接复用 → 没有的从音乐平台下载（无损）到「试听库」
   → 在 Navidrome 里试听，喜欢的点红心 → 自动移入正式音乐库
   → 没点红心的，7 天后自动清理
```

- **没有总开关**：在「设置 → 推荐来源」里选好来源就会自动运行；转正、过期清理要先打开「音乐库与整理 → 与 Navidrome 联动」（默认关闭，打开前会确认），写 ListenBrainz 的红心同步需另外明确打开。
- 对库里已有的歌，会自动识别繁简体、异体字、歌手别名、`Radio Edit` 这类剪辑版本，**避免重复下载**。
- 红心还可以同步回 ListenBrainz（可选，默认关闭，先预览再提交）。

完整说明与配置步骤见 **[推荐联动详解](docs/recommendation.md)**。

---

## 更新与回滚

```bash
docker compose pull        # 拉取最新镜像
docker compose up -d       # 用新镜像重建容器
```

想固定或回滚到某个版本，把 `image` 末尾的 `:latest` 换成具体版本号，例如 `leonautilus/musicpilot:1.0.0`。
升级前建议先备份 `data` 目录。

---

## 常见问题

**提示「非 VIP」或下载的都是 MP3？**
账号不是VIP 会员，或登录已过期。重新扫码登录；非会员可借用会员账号（见上）。

**找不到今日歌单？**
歌单名必须**正好等于当天日期**（如 `20261121`，不要有空格），并且容器的 `TZ` 要和你所在的时区一致。

**某首歌没被下载？**
可能库里已经有了、音乐平台只有 MP3 版本，或没有版权。到「任务记录」点开那次任务，会写明每一首的原因。

**担心被音乐平台限流？**
在「设置」里调大「请求间隔」。程序遇到限流会自动退避重试，不会硬冲。

**推荐歌单一直没有新的？**
这是 ListenBrainz 还没为你生成，不是程序故障。常见原因见 [推荐联动详解 · 常见问题](docs/recommendation.md)。

---

## 更多文档

| 文档 | 内容 |
|---|---|
| [Web 控制台详解](docs/web-console.md) | 所有页面功能、环境变量、借用账号 |
| [MCP 服务详解](mcp_server/README.md) | 给 AI Agent 用的接口：8 个工具、部署、鉴权、测试 |
| [推荐联动详解](docs/recommendation.md) | ListenBrainz 联动的前置条件、配置、工作方式、常见问题 |
| [维护者指南](docs/maintainers.md) | 打包、发布 Docker Hub、开发与测试 |

---

## 赞助

如果这个项目对你有帮助，欢迎请作者喝杯咖啡，自愿、不强求。赞助不影响任何功能，也不提供额外的技术支持承诺。

<table>
  <tr>
    <td align="center"><img src="assets/wechat.png" width="200" alt="微信赞助码"><br>微信</td>
    <td align="center"><img src="assets/alipay.png" width="200" alt="支付宝赞助码"><br>支付宝</td>
  </tr>
</table>

---

## 免责声明

本项目仅供**个人学习与研究**使用，请在遵守当地法律法规与音乐平台用户协议的前提下使用。
下载的音乐版权归原权利人所有，请勿用于商业用途或二次分发。使用本项目产生的一切后果由使用者自行承担。

## 致谢

音乐平台接口的加密与解析思路源自 [苏晓晴](https://github.com/Suxiaoqinx) 的开源代码，感谢。
同类的在线解析 / 下载 Web 服务可参考 [MusicLover](https://github.com/Nothend/MusicLover)。
