# Pixiv-Extension (`piext`)

集 Pixiv 订阅监控与归档、离线图库、多站 Booru 检索与绝版作品补全、SauceNAO 以图搜图、QQ OneBot v11 推送与指令机器人于一体的本地工具，自带零构建单页 Web 管理台。

## 主要功能

- **Pixiv 订阅监控与归档**：按画师/标签定时扫描新作品，支持收藏数、收藏率、保质期与 AI/R18 过滤，自动归档到本地目录。
- **离线图库**：浏览器内浏览已归档的 Pixiv 与 Booru 作品，支持筛选、预览与原图查看（`/offline`）。
- **多站 Booru 检索与绝版补全**：支持 Danbooru、Yande.re、Konachan、Gelbooru、Rule34、Safebooru 六站检索与中文标签补全，可对失效/删除的 Pixiv 作品尝试外站补全。
- **SauceNAO 以图搜图**：支持群聊/私聊回复图片反查出处，以及辅助外站补图。
- **QQ OneBot v11 推送与指令机器人**：独立发送进程对接 OneBot v11 WebSocket，支持多群/私聊差异化覆盖、R18 模糊、大 GIF 压缩、限频与模板自定义。
- **零构建 Web 管理台**：无需 Node/前端打包，启动即用，支持分模块代理配置与局域网按需开关。

## 环境要求

- **Python**：3.10+（推荐 3.12）
- **Python 依赖**：见 [`requirements.txt`](requirements.txt)（`aiohttp`、`Pillow`、`certifi`）
- **可选依赖**：
  - OneBot v11 协议端（提供 `ws_url` / `event_url`，仅在使用 QQ 推送和指令时需要）
  - `tools/ffmpeg/bin/ffmpeg.exe`（仅在自动压缩超大 GIF 动图发送时需要）

## 快速开始

### 1. 安装依赖

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

### 2. 初始化配置

复制 [`config.example.json`](config.example.json) 为 `config.json`，按需修改以下关键项：

- `pathHome`：Pixiv 作品归档根目录（如 `D:\\PixivArchive`）
- `pixivcookie`：Pixiv 登录 Cookie（不填则无法抓取需登录内容）
- `web_password`：Web 管理台登录口令（模板默认 `piext`，**强烈建议修改**）
- `proxy`：如需代理访问 Pixiv / SauceNAO / Booru，将 `enabled` 设为 `true` 并填写 `url`
- `sender`：如需 QQ 推送和指令，填入 OneBot v11 的 `ws_url`、`event_url` 与可选 `token`，再将 `enabled` 设为 `true`
- `admin.super_admins`：超级管理员 QQ 号列表

```powershell
Copy-Item config.example.json config.json
```

### 3. 启动与停止

**推荐使用 PowerShell 启动脚本：**

```powershell
# 启动 WebUI + 推送发送器，并自动打开浏览器
.\启动.ps1

# 仅启动 WebUI（不启动推送发送器）
.\启动.ps1 -WebOnly

# 以局域网监听模式启动（--host 0.0.0.0）
.\启动.ps1 -Lan

# 查看运行状态
.\启动.ps1 -Status

# 停止所有 piext 进程
.\启动.ps1 -Stop
```

也可直接运行 [`终止.ps1`](终止.ps1) 一键停止所有进程，或手动分别启动：

```powershell
# 启动 WebUI（含定时扫描与 QQ 指令处理）
.\.venv\Scripts\python.exe piext_web.py

# 启动独立推送发送器
.\.venv\Scripts\python.exe piext_sender.py
```

## Web 管理台与离线图库

- **管理台地址**：`http://127.0.0.1:8765/`
- **离线图库地址**：`http://127.0.0.1:8765/offline`
- **默认登录口令**：`piext`（对应 `config.example.json` 中的 `web_password`；**若开启局域网访问，请务必先修改口令**）

## Booru 词库与外部工具说明

- **Booru 中文标签词库（可选）**：将 Danbooru 与 Yande.re 的标签 CSV 分别放到：
  - `data/danbooru_tags.csv`
  - `data/yande_tags.csv`
  然后进入 WebUI 的 Booru 设置页重建 `booru_tags.db`，即可启用中文标签翻译、补全与反查。
- **FFmpeg（可选）**：将 `ffmpeg.exe` 放到 `tools/ffmpeg/bin/ffmpeg.exe`，发送器会在动图体积超过 `sender.gif_send_max_mb` 时自动降帧/缩放压缩副本后发送，不改动原始归档文件。

## 常用 QQ 指令速览

默认前缀为 `#` 或全角 `＃`（可在 WebUI 修改触发词、前缀与权限）：

| 指令 | 说明 | 默认权限 |
| --- | --- | --- |
| `#图 [标签名 \| 作品ID]` | 按标签或作品 ID 点播 Pixiv 作品（别名：`#涩图`） | 仅超管 |
| `#booru [站点] [标签]` | 从 Danbooru / Yande.re 等外部图库按标签抽图（快捷别名：`#dan`、`#yande`、`#dans`、`#yandes` 等） | 所有人 |
| `#搜图` | 回复一张图片，使用 SauceNAO 反查出处（别名：`#以图搜图`） | 所有人 |
| `#订阅画师 <画师ID>` | 订阅指定 Pixiv 画师 | 仅超管 |
| `#订阅标签 <标签名>` | 订阅指定 Pixiv 标签 | 仅超管 |
| `#订阅列表` / `#移除订阅 <ID>` | 查看或取消订阅 | 仅超管 |
| `#帮助` | 查看当前可用指令清单（别名：`#菜单`） | 所有人 |

## 项目结构

```text
.
├── piext_web.py / piext_sender.py / pixiv_watch.py  # Web 管理台、独立推送器与监控核心
├── piext_*.py / webui.html / 启动.ps1 / 终止.ps1     # 业务模块、单页前端与启动脚本
├── piext_booru/                                     # 6 站 Booru 检索、词库与绝版补全
├── static/                                          # 离线图库脚本、样式与字体资源
├── scripts/                                         # 发布前自检、打包与 GitHub 发版脚本
├── tests/                                           # 回归与单元测试
├── config.example.json                              # 公开配置模板（复制为 config.json 使用）
├── VERSION / CHANGELOG.md                           # 版本号与更新日志
├── data/                                            # 可选：Booru 中文标签 CSV 目录
└── tools/                                           # 可选：外部工具目录（如 FFmpeg）
```

## 自检与打包发布

发布前可使用 `scripts/` 下的纯 Python 工具链完成门禁检查、打包与 GitHub Release 上传（完整变更记录见 [CHANGELOG.md](CHANGELOG.md)）：

```powershell
# 发布前完整自检（加 --fast 跳过单元测试）
.\.venv\Scripts\python.exe scripts\check_release.py

# 仅打包发布 ZIP 到 dist/Pixiv-Extension-v<VERSION>.zip（可加 --dry-run 预检）
.\.venv\Scripts\python.exe scripts\pack_release.py

# 一键打包、推送 Tag 并发布到 GitHub Releases（自动提取 CHANGELOG.md 对应版本说明）
.\.venv\Scripts\python.exe scripts\release_github.py --pack --push-tag --from-changelog
```

`release_github.py` 会优先从 `~/.git-credentials` 中匹配 `github.com` 的凭据，若未配置则回退读取环境变量 `GITHUB_TOKEN`；可加 `--dry-run` 仅校验参数、凭据与代理而不执行写操作。

## 开源协议

本项目基于 [MIT License](LICENSE) 开源。
