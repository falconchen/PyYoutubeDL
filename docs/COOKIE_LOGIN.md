# 站点 Cookie 按需远程浏览器登录与失效提醒（方案 B）

本文档说明如何在 PyYoutubeDL 中启用**按需远程浏览器登录（`cookie-login` sidecar）**与 **YouTube / Bilibili Cookie 失效自动提醒**。

## 架构概览

- **主服务（`pydl`）**：提供 `/cookie/login` 页面（支持选择 **YouTube** 或 **Bilibili**）、控制代理 API（`/api/cookie/login/*`）、状态接口（`/api/cookie/status`），并在 `downloader.py` / 播放列表解析 / 视频预览中自动附加 `./data/youtube-cookies.txt`（若 `yt-dlp.conf` 未显式写 `--cookies`）。
- **多站点合并存储**：YouTube 与 Bilibili 的 Cookie 按站点域名无损合并写入同一个 Netscape 文件（默认 `./data/youtube-cookies.txt`），更新其中一个站点时自动保留另一站点已保存的 Cookie，互不覆盖。
- **按需登录控制器（`cookie-login` sidecar，[cookie_login_service.py](../cookie_login_service.py)）**：
  - **平时闲置**：仅运行轻量 Python HTTP 控制器（约 15–35 MB 内存），不运行 Chromium、Xvnc 或 websockify。
  - **触发登录**：访问 `/cookie/login` 选择目标站点并点击开启后，按需拉起独立临时目录的 `Chromium` + `TigerVNC (Xvnc)` + `websockify/noVNC`（YouTube 打开 Google 登录页，Bilibili 打开 `passport.bilibili.com/login` 支持扫码登录），每次会话生成 8 位随机 VNC 密码。
  - **自动抓取与销毁**：后台通过本机 CDP（`127.0.0.1:9222`）轮询，检测到已跳转目标站点且拿到对应登录态认证 Cookie（YouTube：`LOGIN_INFO` + `__Secure-3PSID`/`SAPISID`；Bilibili：`SESSDATA` + `bili_jct`/`DedeUserID`）后，原子合并写入 `./data/youtube-cookies.txt`（权限 `0600`），清除对应站点失效锁，并**立即终止全部浏览器进程和删除临时目录**（超时默认 300 秒同样自动回收）。

## 配置项说明

在 gitignored 的 `config.json` 中配置（示例见 `config.sample.json`）：

```jsonc
{
  "YOUTUBE_COOKIE_FILE": "./data/youtube-cookies.txt",
  "YOUTUBE_COOKIE_META_FILE": "./data/youtube_cookie_meta.json",
  "YOUTUBE_COOKIE_FAIL_LOCK_FILE": "./data/youtube_cookie_fail.lock",
  "YOUTUBE_COOKIE_ALERT_COOLDOWN_SECONDS": 43200,
  // 后台低频巡检已保存站点的 Cookie 有效性（默认每 3 小时一次），失效时推送 Bark
  "ENABLE_COOKIE_HEALTH_CHECK": true,
  "COOKIE_HEALTH_CHECK_INTERVAL_SECONDS": 10800,
  "COOKIE_HEALTH_CHECK_PROXY": "",
  "ENABLE_COOKIE_LOGIN": true,
  "COOKIE_LOGIN_SERVICE_URL": "http://cookie-login:5199",
  "COOKIE_LOGIN_INTERNAL_TOKEN": "请替换为高强度随机令牌",
  "COOKIE_LOGIN_PUBLIC_BASE_URL": "https://你的域名",
  "COOKIE_LOGIN_VNC_PATH": "/cookie/vnc/",
  "COOKIE_LOGIN_SESSION_TIMEOUT_SECONDS": 300,
  // 可选：远程浏览器代理（留空直连，支持 http:// 或 socks5://）
  "COOKIE_LOGIN_PROXY": "",
  // 无前置反代认证时务必开启应用内 Basic Auth
  "ENABLE_COOKIE_LOGIN_BASIC_AUTH": true,
  "COOKIE_LOGIN_AUTH_USERNAME": "admin",
  "COOKIE_LOGIN_AUTH_PASSWORD_SHA256": "密码的sha256十六进制哈希"
}
```

生成密码哈希示例：

```bash
python3 -c "import hashlib; print(hashlib.sha256(b'你的密码').hexdigest())"
```

## Docker Compose 启动方式

```bash
docker compose --profile cookie-login up -d --build
```

- `cookie-login` 仅与 `pydl` 共享 `./data` 和只读配置目录，并默认限制 `shm_size: 512m`、`mem_limit: 1g`。
- 端口 `6080` 默认仅绑定到宿主机回环 `127.0.0.1:6080`（可通过 `.env` 中的 `PYYOUTUBEDL_COOKIE_VNC_PORT` 调整），不直接暴露公网。

## 反向代理配置（Nginx Proxy Manager / Nginx）

将主域名下的 `/cookie/vnc/` 转发到 `cookie-login` 的 `6080` 端口，并开启 **WebSockets Support**（NPM 在 Custom Locations 中新增 `/cookie/vnc/`，或直接在 Advanced 配置）：

```nginx
location /cookie/vnc/ {
    proxy_pass http://127.0.0.1:6080/;
    proxy_http_version 1.1;
    proxy_set_header Upgrade $http_upgrade;
    proxy_set_header Connection "upgrade";
    proxy_set_header Host $host;
    proxy_read_timeout 600s;
}
```

> 若反代容器与 `cookie-login` 在同一 Docker 网络中，可将 `proxy_pass` 改为 `http://cookie-login:6080/`。

## 失效检测与提醒

当 `yt-dlp` 下载、播放列表解析或视频预览触发 YouTube 登录/人机校验/Cookie 过期错误（如 `Sign in to confirm you're not a bot`、`cookies are no longer valid`、`Sign in to confirm your age`）时：

1. 写入 `YOUTUBE_COOKIE_FAIL_LOCK_FILE`，首页自动展示红色失效提示横幅与 `/cookie/login` 直达链接。
2. 按 `YOUTUBE_COOKIE_ALERT_COOLDOWN_SECONDS`（默认 12 小时）冷却频率发送 Bark 通知，通知正文附带重新登录链接。
3. 成功抓取并保存新 Cookie 后自动清除失效锁。

## 风险点与最佳实践

- **使用专用小号**：不要使用主 Google 账号登录，降低风控连坐风险。
- **切勿点击“退出登录”**：抓取完成后系统会自动直接关闭浏览器进程并清理临时目录；不要在远程窗口内点退出登录，否则会导致刚导出的 Cookie 立刻失效。
- **访问控制**：`/cookie/login` 会按需拉起服务器上的远程浏览器，**必须**通过反向代理整站认证或 `ENABLE_COOKIE_LOGIN_BASIC_AUTH` 保护；切勿把 `6080` 端口直接暴露到公网。
- **内存门槛**：按需启动单次登录峰值约需 350–550 MB 可用内存（建议服务器至少预留 1 GB 可用内存）。
