#!/usr/bin/env python3
"""YouTube Cookie 按需远程浏览器登录服务（方案 B sidecar / 独立控制器）。

设计原则：
- 平时闲置不运行 Chromium / Xvnc / websockify（零浏览器常驻内存占用）
- 仅在收到主应用 /internal/session/start 指令后按需拉起隔离临时目录的 Chromium + TigerVNC + noVNC
- 每次会话生成独立的 8 位随机 VNC 密码，仅在当前会话有效
- 通过本机 127.0.0.1 CDP（Storage.getCookies / Network.getAllCookies）抓取完整 Cookie
- 检测到有效 YouTube 登录态并落地 youtube-cookies.txt 后（或超时后）立即销毁全部子进程与临时目录
"""

import atexit
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import json
import logging
import os
import secrets
import shutil
import signal
import socket
import string
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import urlsplit
from urllib.request import urlopen

from config_util import load_config
import youtube_cookie

try:
    import websocket as websocket_client
except ImportError:  # pragma: no cover - 单元测试可注入自定义 CDP fetcher
    websocket_client = None


DEFAULT_LOGIN_URL = (
    "https://accounts.google.com/ServiceLogin"
    "?service=youtube&continue=https://www.youtube.com/robots.txt"
)
DEFAULT_BIND_HOST = "0.0.0.0"
DEFAULT_API_PORT = 5199
DEFAULT_VNC_WS_PORT = 6080
DEFAULT_RFB_PORT = 5901
DEFAULT_CDP_PORT = 9222
DEFAULT_DISPLAY = ":99"
DEFAULT_GEOMETRY = "1280x800"
DEFAULT_DEPTH = "16"
DEFAULT_NOVNC_WEB_DIR = "/usr/share/novnc"
DEFAULT_POLL_INTERVAL = 2.0
POST_AUTH_SETTLE_SECONDS = 2.0
CHROME_CANDIDATES = (
    "chromium",
    "chromium-browser",
    "google-chrome",
    "google-chrome-stable",
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("cookie_login_service")


def generate_vnc_password(length=8):
    """生成 TigerVNC VncAuth 兼容的 8 位随机字母数字密码。"""
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(length))


def find_chromium_binary():
    configured = os.environ.get("COOKIE_LOGIN_CHROME_BIN", "").strip()
    if configured:
        return configured
    for candidate in CHROME_CANDIDATES:
        resolved = shutil.which(candidate)
        if resolved:
            return resolved
    return None


def is_post_login_url(url, site=youtube_cookie.DEFAULT_SITE):
    """判断浏览器标签页是否已完成登录跳转并到达目标站点页面。"""
    if not isinstance(url, str) or not url.strip():
        return False
    try:
        parsed = urlsplit(url.strip())
    except ValueError:
        return False
    host = (parsed.hostname or "").lower().rstrip(".")
    path = (parsed.path or "").lower()
    if not host:
        return False

    site_id = youtube_cookie.normalize_site(site)
    if site_id == "bilibili":
        if host == "passport.bilibili.com":
            return False
        if host == "bilibili.com" or host.endswith(".bilibili.com"):
            if path.startswith("/login"):
                return False
            return True
        return False

    if host in {"accounts.google.com", "accounts.youtube.com", "consent.youtube.com", "consent.google.com"}:
        return False
    if host == "youtube.com" or host.endswith(".youtube.com"):
        if path.startswith("/signin") or path.startswith("/account_recovery"):
            return False
        return True
    return False


def is_post_login_youtube_url(url):
    """向后兼容别名：判断是否已到达登录后的 YouTube 页面。"""
    return is_post_login_url(url, site="youtube")


def _http_get_json(url, timeout=3.0):
    with urlopen(url, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    return json.loads(raw)


def _cdp_call(ws_url, method, params=None, timeout=5.0):
    if websocket_client is None:
        raise RuntimeError("缺少 websocket-client 依赖，无法连接 Chromium CDP")
    ws = websocket_client.create_connection(ws_url, timeout=timeout)
    try:
        ws.send(json.dumps({"id": 1, "method": method, "params": params or {}}))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            raw = ws.recv()
            if not raw:
                continue
            message = json.loads(raw)
            if message.get("id") == 1:
                if "error" in message:
                    raise RuntimeError(f"CDP {method} 失败: {message['error']}")
                return message.get("result") or {}
        raise TimeoutError(f"CDP {method} 响应超时")
    finally:
        try:
            ws.close()
        except Exception:
            pass


def fetch_cdp_state(cdp_host="127.0.0.1", cdp_port=DEFAULT_CDP_PORT):
    """通过本机 CDP 读取当前页面 URL 列表与完整 Cookie（含 HttpOnly）。"""
    base = f"http://{cdp_host}:{cdp_port}"
    targets = _http_get_json(f"{base}/json/list", timeout=3.0)
    page_urls = [
        item.get("url", "")
        for item in targets
        if isinstance(item, dict) and item.get("type") == "page" and item.get("url")
    ]

    cookies = []
    try:
        version = _http_get_json(f"{base}/json/version", timeout=3.0)
        browser_ws = version.get("webSocketDebuggerUrl")
        if browser_ws:
            result = _cdp_call(browser_ws, "Storage.getCookies", timeout=5.0)
            cookies = result.get("cookies") or []
    except Exception as exc:
        logger.debug("浏览器级 Storage.getCookies 失败，回退页面级 Network.getAllCookies: %s", exc)

    if not cookies:
        for item in targets:
            if isinstance(item, dict) and item.get("type") == "page" and item.get("webSocketDebuggerUrl"):
                result = _cdp_call(item["webSocketDebuggerUrl"], "Network.getAllCookies", timeout=5.0)
                cookies = result.get("cookies") or []
                if cookies:
                    break

    return page_urls, cookies


def _wait_for_port(host, port, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.5):
                return True
        except OSError:
            time.sleep(0.15)
    return False


def _wait_for_x11_socket(display, timeout=5.0):
    display_num = display.lstrip(":").split(".")[0]
    sock_path = f"/tmp/.X11-unix/X{display_num}"
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if os.path.exists(sock_path):
            return True
        time.sleep(0.1)
    return False


def _terminate_process_group(proc, name="process", grace=3.0):
    if proc is None or proc.poll() is not None:
        return
    try:
        pgid = os.getpgid(proc.pid)
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        return
    except OSError:
        try:
            proc.terminate()
        except OSError:
            return

    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return
        time.sleep(0.1)

    try:
        pgid = os.getpgid(proc.pid)
        os.killpg(pgid, signal.SIGKILL)
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=2.0)
    except Exception:
        logger.warning("等待进程 %s 退出超时", name)


class CookieLoginManager:
    """管理单实例按需远程浏览器登录会话。"""

    def __init__(
        self,
        config_loader=load_config,
        cdp_fetcher=None,
        process_spawner=None,
        poll_interval=DEFAULT_POLL_INTERVAL,
        settle_seconds=POST_AUTH_SETTLE_SECONDS,
    ):
        self._config_loader = config_loader
        self._cdp_fetcher = cdp_fetcher or fetch_cdp_state
        self._process_spawner = process_spawner
        self._poll_interval = poll_interval
        self._settle_seconds = settle_seconds

        self._lock = threading.RLock()
        self._state = "idle"  # idle | running | captured | timeout | error
        self._site = youtube_cookie.DEFAULT_SITE
        self._session_id = ""
        self._started_at = 0.0
        self._expires_at = 0.0
        self._vnc_password = ""
        self._current_url_host = ""
        self._auth_detected = False
        self._message = ""
        self._last_capture = None
        self._temp_dir = ""
        self._processes = {}  # name -> Popen
        self._stop_event = threading.Event()
        self._watcher_thread = None

        self._display = os.environ.get("COOKIE_LOGIN_DISPLAY", DEFAULT_DISPLAY)
        self._geometry = os.environ.get("COOKIE_LOGIN_GEOMETRY", DEFAULT_GEOMETRY)
        self._depth = os.environ.get("COOKIE_LOGIN_DEPTH", DEFAULT_DEPTH)
        self._rfb_port = int(os.environ.get("COOKIE_LOGIN_RFB_PORT", str(DEFAULT_RFB_PORT)))
        self._vnc_ws_port = int(os.environ.get("COOKIE_LOGIN_VNC_WS_PORT", str(DEFAULT_VNC_WS_PORT)))
        self._cdp_port = int(os.environ.get("COOKIE_LOGIN_CDP_PORT", str(DEFAULT_CDP_PORT)))
        self._novnc_web_dir = os.environ.get("COOKIE_LOGIN_NOVNC_WEB_DIR", DEFAULT_NOVNC_WEB_DIR)

    def _load_runtime_config(self):
        return self._config_loader()

    def _get_timeout_seconds(self, runtime_config):
        raw = runtime_config.get("COOKIE_LOGIN_SESSION_TIMEOUT_SECONDS", 300)
        if not isinstance(raw, (int, float)) or isinstance(raw, bool) or raw < 30:
            return 300
        return int(min(raw, 1800))

    def _write_vnc_passwd_file(self, temp_dir, password):
        passwd_path = os.path.join(temp_dir, "vncpasswd")
        vncpasswd_bin = shutil.which("vncpasswd")
        if not vncpasswd_bin:
            raise RuntimeError("未找到 vncpasswd 命令，请确认已安装 tigervnc-tools")
        proc = subprocess.run(
            [vncpasswd_bin, "-f"],
            input=(password + "\n").encode("utf-8"),
            capture_output=True,
            timeout=5,
            check=True,
        )
        fd = os.open(passwd_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(proc.stdout)
        return passwd_path

    def _spawn_browser_stack(self, runtime_config, temp_dir, vnc_password, site=youtube_cookie.DEFAULT_SITE):
        if self._process_spawner is not None:
            try:
                return self._process_spawner(runtime_config, temp_dir, vnc_password, site)
            except TypeError:
                return self._process_spawner(runtime_config, temp_dir, vnc_password)

        xvnc_bin = shutil.which("Xvnc")
        websockify_bin = shutil.which("websockify")
        chrome_bin = find_chromium_binary()
        if not xvnc_bin:
            raise RuntimeError("未找到 Xvnc 命令，请确认已安装 tigervnc-standalone-server")
        if not websockify_bin:
            raise RuntimeError("未找到 websockify 命令，请确认已安装 websockify")
        if not chrome_bin:
            raise RuntimeError("未找到 Chromium/Chrome 可执行文件")

        passwd_path = self._write_vnc_passwd_file(temp_dir, vnc_password)
        profile_dir = os.path.join(temp_dir, "chrome-profile")
        os.makedirs(profile_dir, exist_ok=True)

        processes = {}
        try:
            xvnc_cmd = [
                xvnc_bin,
                self._display,
                "-geometry", self._geometry,
                "-depth", self._depth,
                "-localhost", "yes",
                "-rfbport", str(self._rfb_port),
                "-SecurityTypes", "VncAuth",
                "-rfbauth", passwd_path,
                "-AlwaysShared",
                "-AcceptKeyEvents",
                "-AcceptPointerEvents",
                "-nolisten", "tcp",
            ]
            processes["xvnc"] = subprocess.Popen(
                xvnc_cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
            if not _wait_for_x11_socket(self._display, timeout=6.0) or not _wait_for_port("127.0.0.1", self._rfb_port, timeout=6.0):
                stderr_tail = ""
                if processes["xvnc"].poll() is not None and processes["xvnc"].stderr:
                    stderr_tail = processes["xvnc"].stderr.read().decode("utf-8", errors="replace").strip()[-300:]
                raise RuntimeError(f"Xvnc 启动失败: {stderr_tail or '端口未就绪'}")

            ws_cmd = [
                websockify_bin,
                "--web", self._novnc_web_dir,
                f"0.0.0.0:{self._vnc_ws_port}",
                f"127.0.0.1:{self._rfb_port}",
            ]
            processes["websockify"] = subprocess.Popen(
                ws_cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
            if not _wait_for_port("127.0.0.1", self._vnc_ws_port, timeout=5.0):
                raise RuntimeError("websockify 启动失败，VNC WebSocket 端口未就绪")

            width, height = self._geometry.split("x", 1) if "x" in self._geometry else ("1280", "800")
            chrome_cmd = [
                chrome_bin,
                f"--user-data-dir={profile_dir}",
                "--remote-debugging-address=127.0.0.1",
                f"--remote-debugging-port={self._cdp_port}",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-gpu",
                "--disable-dev-shm-usage",
                "--disable-extensions",
                "--disable-sync",
                "--mute-audio",
                "--password-store=basic",
                "--use-mock-keychain",
                "--disable-blink-features=AutomationControlled",
                f"--window-size={width},{height}",
                "--window-position=0,0",
                "--start-maximized",
            ]
            if os.geteuid() == 0 or os.environ.get("COOKIE_LOGIN_NO_SANDBOX", "").strip().lower() in {"1", "true", "yes"}:
                chrome_cmd.append("--no-sandbox")

            proxy = (
                os.environ.get("COOKIE_LOGIN_PROXY", "").strip()
                or str(runtime_config.get("COOKIE_LOGIN_PROXY") or "").strip()
            )
            if proxy:
                chrome_cmd.append(f"--proxy-server={proxy}")

            site_spec = youtube_cookie.get_site_spec(site)
            if site == "youtube":
                login_url = os.environ.get("COOKIE_LOGIN_START_URL", "").strip() or site_spec["login_url"]
            else:
                login_url = site_spec["login_url"]
            chrome_cmd.append(login_url)

            chrome_env = os.environ.copy()
            chrome_env["DISPLAY"] = self._display
            chrome_env["HOME"] = temp_dir
            processes["chromium"] = subprocess.Popen(
                chrome_cmd,
                env=chrome_env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
            if not _wait_for_port("127.0.0.1", self._cdp_port, timeout=12.0):
                stderr_tail = ""
                if processes["chromium"].poll() is not None and processes["chromium"].stderr:
                    stderr_tail = processes["chromium"].stderr.read().decode("utf-8", errors="replace").strip()[-300:]
                raise RuntimeError(f"Chromium CDP 端口未就绪: {stderr_tail or '启动超时'}")

            return processes
        except Exception:
            for name in ("chromium", "websockify", "xvnc"):
                _terminate_process_group(processes.get(name), name=name)
            raise

    def _cleanup_locked(self):
        self._stop_event.set()
        for name in ("chromium", "websockify", "xvnc"):
            proc = self._processes.pop(name, None)
            _terminate_process_group(proc, name=name)
        self._processes.clear()
        self._vnc_password = ""
        if self._temp_dir and os.path.isdir(self._temp_dir):
            shutil.rmtree(self._temp_dir, ignore_errors=True)
        self._temp_dir = ""

    def start_session(self, restart=False, site=youtube_cookie.DEFAULT_SITE):
        site_id = youtube_cookie.normalize_site(site)
        site_spec = youtube_cookie.get_site_spec(site_id)
        with self._lock:
            if self._state == "running" and not restart and self._site == site_id:
                return self.get_status(include_password=True)
            if self._state == "running":
                self._cleanup_locked()

            runtime_config = self._load_runtime_config()
            timeout_seconds = self._get_timeout_seconds(runtime_config)
            temp_dir = tempfile.mkdtemp(prefix="yt-cookie-login-")
            vnc_password = generate_vnc_password(8)

            try:
                processes = self._spawn_browser_stack(runtime_config, temp_dir, vnc_password, site=site_id)
            except Exception as exc:
                shutil.rmtree(temp_dir, ignore_errors=True)
                self._state = "error"
                self._site = site_id
                self._message = str(exc)
                logger.error("启动 %s 远程登录浏览器失败: %s", site_spec["label"], exc)
                raise

            self._processes = processes
            self._temp_dir = temp_dir
            self._vnc_password = vnc_password
            self._site = site_id
            self._session_id = secrets.token_hex(8)
            now = time.time()
            self._started_at = now
            self._expires_at = now + timeout_seconds
            self._current_url_host = urlsplit(site_spec["login_url"]).hostname or ""
            self._auth_detected = False
            self._last_capture = None
            self._state = "running"
            if site_id == "bilibili":
                self._message = "远程浏览器已就绪，请在画面中完成 Bilibili 登录（支持手机 App 扫码）。"
            else:
                self._message = "远程浏览器已就绪，请在画面中完成 YouTube 登录。"
            self._stop_event = threading.Event()

            watcher = threading.Thread(
                target=self._watch_session,
                args=(self._session_id, site_id, self._stop_event),
                name=f"cookie-login-watch-{self._session_id}",
                daemon=True,
            )
            self._watcher_thread = watcher
            watcher.start()
            logger.info(
                "已启动 %s 远程登录会话: %s（超时 %ss）",
                site_spec["label"],
                self._session_id,
                timeout_seconds,
            )
            return self.get_status(include_password=True)

    def _save_captured_cookies_locked(self, cookies, source="remote_login", site=None):
        site_id = youtube_cookie.normalize_site(site or self._site)
        site_spec = youtube_cookie.get_site_spec(site_id)
        runtime_config = self._load_runtime_config()
        netscape_text = youtube_cookie.cdp_cookies_to_netscape(cookies, site=site_id)
        meta = youtube_cookie.save_cookie_file(runtime_config, netscape_text, source=source, site=site_id)
        self._last_capture = meta
        self._auth_detected = True
        self._state = "captured"
        self._message = (
            f"已自动抓取并保存 {site_spec['label']} Cookie（共 {meta['cookie_count']} 条），远程浏览器已关闭。"
        )
        self._cleanup_locked()
        logger.info("%s Cookie 抓取成功，共 %s 条，已关闭远程浏览器。", site_spec["label"], meta["cookie_count"])
        try:
            device_token = (runtime_config.get("BARK_DEVICE_TOKEN") or "").strip()
            if device_token:
                import bark_util

                bark_util.bark_notify(
                    device_token,
                    title=f"{site_spec['label']} Cookie 更新成功",
                    content=f"已保存 {meta['cookie_count']} 条 {site_spec['label']} Cookie，远程浏览器已自动关闭。",
                )
        except Exception as exc:
            logger.warning("发送 %s Cookie 更新成功 Bark 通知失败: %s", site_spec["label"], exc)
        return meta

    def capture_now(self):
        """手动触发立即抓取当前站点 Cookie 并关闭远程浏览器。"""
        with self._lock:
            if self._state != "running":
                raise RuntimeError("当前没有正在进行的登录会话")
            cdp_port = self._cdp_port
            site_id = self._site

        site_spec = youtube_cookie.get_site_spec(site_id)
        page_urls, cookies = self._cdp_fetcher("127.0.0.1", cdp_port)
        authenticated, _auth_names = youtube_cookie.inspect_site_auth_cookies(cookies, site=site_id)
        if not authenticated:
            raise ValueError(
                f"尚未检测到 {site_spec['label']} 登录态，请先完成登录并等页面跳转后再抓取"
            )

        with self._lock:
            if self._state != "running":
                return self.get_status(include_password=False)
            self._save_captured_cookies_locked(cookies, source="remote_login_manual", site=site_id)
            return self.get_status(include_password=False)

    def stop_session(self, reason="已手动关闭远程登录浏览器"):
        with self._lock:
            self._cleanup_locked()
            if self._state == "running":
                self._state = "idle"
                self._message = reason
            return self.get_status(include_password=False)

    def _watch_session(self, session_id, site_id, stop_event):
        while not stop_event.wait(self._poll_interval):
            with self._lock:
                if self._state != "running" or self._session_id != session_id:
                    return
                if time.time() >= self._expires_at:
                    self._state = "timeout"
                    self._message = "登录会话已超时，远程浏览器已自动关闭。如需继续请重新开启。"
                    self._cleanup_locked()
                    logger.info("登录会话 %s 超时，已自动回收浏览器进程。", session_id)
                    return
                chrome_proc = self._processes.get("chromium")
                if chrome_proc is not None and chrome_proc.poll() is not None:
                    self._state = "error"
                    self._message = f"远程浏览器进程提前退出（退出码 {chrome_proc.returncode}）。"
                    self._cleanup_locked()
                    logger.warning("登录会话 %s 中 Chromium 意外退出。", session_id)
                    return
                cdp_port = self._cdp_port

            try:
                page_urls, cookies = self._cdp_fetcher("127.0.0.1", cdp_port)
            except Exception as exc:
                logger.debug("轮询 CDP 状态暂不可用: %s", exc)
                continue

            post_login_page = any(is_post_login_url(u, site=site_id) for u in page_urls)
            authenticated = youtube_cookie.has_site_auth_cookies(cookies, site=site_id)
            last_host = ""
            for page_url in reversed(page_urls):
                try:
                    host = urlsplit(page_url).hostname or ""
                except ValueError:
                    host = ""
                if host:
                    last_host = host
                    break

            with self._lock:
                if self._state != "running" or self._session_id != session_id:
                    return
                if last_host:
                    self._current_url_host = last_host
                self._auth_detected = authenticated

            if post_login_page and authenticated:
                if self._settle_seconds > 0 and stop_event.wait(self._settle_seconds):
                    return
                try:
                    _, final_cookies = self._cdp_fetcher("127.0.0.1", cdp_port)
                    if youtube_cookie.has_site_auth_cookies(final_cookies, site=site_id):
                        cookies = final_cookies
                except Exception:
                    pass
                with self._lock:
                    if self._state != "running" or self._session_id != session_id:
                        return
                    try:
                        self._save_captured_cookies_locked(cookies, source="remote_login_auto", site=site_id)
                    except Exception as exc:
                        self._state = "error"
                        self._message = f"保存 Cookie 失败: {exc}"
                        self._cleanup_locked()
                        logger.error("保存抓取到的 Cookie 失败: %s", exc)
                return

    def get_status(self, include_password=False):
        with self._lock:
            remaining = 0
            if self._state == "running":
                remaining = max(0, int(self._expires_at - time.time()))
            runtime_config = self._load_runtime_config()
            site_spec = youtube_cookie.get_site_spec(self._site)
            payload = {
                "state": self._state,
                "site": self._site,
                "site_label": site_spec["label"],
                "session_id": self._session_id,
                "remaining_seconds": remaining,
                "current_url_host": self._current_url_host,
                "auth_detected": self._auth_detected,
                "message": self._message,
                "last_capture": self._last_capture,
                "cookie_status": youtube_cookie.get_cookie_status(runtime_config),
            }
            if include_password and self._state == "running":
                payload["vnc_password"] = self._vnc_password
            return payload


def create_http_server(manager, host=DEFAULT_BIND_HOST, port=DEFAULT_API_PORT, config_loader=load_config):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            logger.info("%s - %s", self.address_string(), fmt % args)

        def _send_json(self, status_code, payload):
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _check_auth(self):
            runtime_config = config_loader()
            expected = (
                os.environ.get("COOKIE_LOGIN_INTERNAL_TOKEN", "").strip()
                or str(runtime_config.get("COOKIE_LOGIN_INTERNAL_TOKEN") or "").strip()
            )
            if not expected:
                return True
            provided = (self.headers.get("X-Cookie-Login-Token") or "").strip()
            if provided and hmac.compare_digest(provided, expected):
                return True
            self._send_json(401, {"success": False, "msg": "未授权的内部控制请求"})
            return False

        def _read_json_body(self):
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                length = 0
            if length <= 0 or length > 64 * 1024:
                return {}
            try:
                raw = self.rfile.read(length).decode("utf-8")
                data = json.loads(raw)
                return data if isinstance(data, dict) else {}
            except Exception:
                return {}

        def do_GET(self):
            if self.path == "/healthz":
                self._send_json(200, {"status": "ok"})
                return
            if not self._check_auth():
                return
            if self.path == "/internal/session/status":
                self._send_json(200, {"success": True, **manager.get_status(include_password=False)})
                return
            self._send_json(404, {"success": False, "msg": "未知端点"})

        def do_POST(self):
            if not self._check_auth():
                return
            if self.path == "/internal/session/start":
                body = self._read_json_body()
                restart = bool(body.get("restart"))
                site = body.get("site") or youtube_cookie.DEFAULT_SITE
                try:
                    status = manager.start_session(restart=restart, site=site)
                except ValueError as exc:
                    self._send_json(400, {"success": False, "msg": str(exc)})
                    return
                except Exception as exc:
                    self._send_json(500, {"success": False, "msg": f"启动远程浏览器失败: {exc}"})
                    return
                self._send_json(200, {"success": True, **status})
                return

            if self.path == "/internal/session/capture":
                try:
                    status = manager.capture_now()
                except ValueError as exc:
                    self._send_json(409, {"success": False, "msg": str(exc)})
                    return
                except Exception as exc:
                    self._send_json(400, {"success": False, "msg": str(exc)})
                    return
                self._send_json(200, {"success": True, **status})
                return

            if self.path == "/internal/session/stop":
                status = manager.stop_session()
                self._send_json(200, {"success": True, **status})
                return

            self._send_json(404, {"success": False, "msg": "未知端点"})

    return ThreadingHTTPServer((host, port), Handler)


def main():
    host = os.environ.get("COOKIE_LOGIN_BIND_HOST", DEFAULT_BIND_HOST)
    port = int(os.environ.get("COOKIE_LOGIN_PORT", str(DEFAULT_API_PORT)))
    manager = CookieLoginManager()
    server = create_http_server(manager, host=host, port=port)

    def _shutdown(*_args):
        logger.info("收到退出信号，正在清理远程登录会话……")
        manager.stop_session("服务退出，已关闭远程浏览器")
        threading.Thread(target=server.shutdown, daemon=True).start()

    atexit.register(lambda: manager.stop_session("进程结束"))
    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    logger.info("YouTube Cookie 按需远程登录控制器已启动: http://%s:%s", host, port)
    try:
        server.serve_forever()
    finally:
        manager.stop_session("服务已停止")
        server.server_close()


if __name__ == "__main__":
    main()
