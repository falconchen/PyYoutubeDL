#!/usr/bin/env python3
"""多站点下载 Cookie（YouTube / Bilibili）管理、校验、合并与失效提醒模块。

职责：
- 将 Chromium DevTools Protocol (CDP) 返回的 Cookie 按目标站点过滤并格式化为 Netscape cookies.txt
- 校验是否包含有效的站点登录态认证 Cookie（防止将游客态误判为已登录）
- 按站点无损合并并原子保存 Cookie 文件（0600 权限），更新单个站点不覆盖另一站点已有 Cookie
- 维护分站点非敏感元数据与失效告警冷却锁，保存成功后自动清除对应站点的失效锁
- 从 yt-dlp 错误信息中识别 YouTube / Bilibili 的 Cookie 失效或风控登录要求，并按冷却时间发送 Bark 提醒
- 为 yt-dlp 命令提供安全的 --cookies 附加参数（若配置文件已显式声明则不覆盖）
"""

from datetime import datetime, timezone
import json
import os
import re
import tempfile
import time
from urllib.parse import urlsplit

import pytz
import requests

from config_util import is_cookie_login_enabled

COOKIE_PROBE_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
COOKIE_PROBE_TIMEOUT_SECONDS = 15

NETSCAPE_HEADER = (
    "# Netscape HTTP Cookie File\n"
    "# https://curl.se/docs/http-cookies.html\n"
    "# This file was generated automatically by PyYoutubeDL.\n\n"
)

DEFAULT_SITE = "youtube"

# 预设支持站点注册表：仅导出各站点认证所需域名，绝不将 Cookie 值写入日志或元数据。
SITE_SPECS = {
    "youtube": {
        "id": "youtube",
        "label": "YouTube",
        "login_url": (
            "https://accounts.google.com/ServiceLogin"
            "?service=youtube&continue=https://www.youtube.com/robots.txt"
        ),
        "domain_suffixes": (
            "youtube.com",
            "google.com",
            "googleusercontent.com",
            "googlevideo.com",
        ),
        "primary_domain_suffixes": ("youtube.com",),
        "primary_auth_cookies": frozenset({
            "LOGIN_INFO",
            "__Secure-1PSID",
            "__Secure-3PSID",
            "SAPISID",
            "__Secure-1PAPISID",
            "__Secure-3PAPISID",
        }),
        "session_security_cookies": frozenset({
            "__Secure-1PSID",
            "__Secure-3PSID",
            "SAPISID",
            "__Secure-1PAPISID",
            "__Secure-3PAPISID",
            "SID",
        }),
        "url_hosts": frozenset({
            "youtube.com",
            "www.youtube.com",
            "m.youtube.com",
            "music.youtube.com",
            "youtu.be",
            "youtube-nocookie.com",
        }),
        "url_suffixes": (".youtube.com",),
    },
    "bilibili": {
        "id": "bilibili",
        "label": "Bilibili",
        "login_url": "https://passport.bilibili.com/login",
        "domain_suffixes": (
            "bilibili.com",
            "biligame.com",
            "b23.tv",
        ),
        "primary_domain_suffixes": ("bilibili.com",),
        "primary_auth_cookies": frozenset({
            "SESSDATA",
        }),
        "session_security_cookies": frozenset({
            "bili_jct",
            "DedeUserID",
        }),
        "url_hosts": frozenset({
            "bilibili.com",
            "www.bilibili.com",
            "m.bilibili.com",
            "live.bilibili.com",
            "space.bilibili.com",
            "b23.tv",
        }),
        "url_suffixes": (".bilibili.com",),
    },
}

SUPPORTED_SITES = tuple(SITE_SPECS.keys())

# 向后兼容的旧常量别名（指向 YouTube 规则）
ALLOWED_COOKIE_DOMAIN_SUFFIXES = SITE_SPECS["youtube"]["domain_suffixes"]
PRIMARY_YOUTUBE_AUTH_COOKIES = SITE_SPECS["youtube"]["primary_auth_cookies"]
SESSION_SECURITY_COOKIES = SITE_SPECS["youtube"]["session_security_cookies"]
YOUTUBE_HOSTS = SITE_SPECS["youtube"]["url_hosts"]

# 明确指向 YouTube Cookie 失效或要求登录验证的 yt-dlp 错误特征。
YOUTUBE_COOKIE_FAILURE_PATTERNS = (
    (
        re.compile(r"sign in to confirm you['’]re not a bot", re.IGNORECASE),
        "YouTube 触发登录人机验证（Cookie 可能已失效或未配置）",
    ),
    (
        re.compile(r"youtube account cookies are no longer valid", re.IGNORECASE),
        "YouTube Cookie 已失效（账号会话已轮转或过期）",
    ),
    (
        re.compile(r"cookies? (?:are|is) no longer valid", re.IGNORECASE),
        "YouTube Cookie 已失效",
    ),
    (
        re.compile(r"cookies? may have expired", re.IGNORECASE),
        "YouTube Cookie 可能已过期",
    ),
    (
        re.compile(r"use --cookies-from-browser or --cookies for the authentication", re.IGNORECASE),
        "YouTube 要求提供有效 Cookie 登录鉴权",
    ),
    (
        re.compile(r"sign in to confirm your age", re.IGNORECASE),
        "YouTube 要求登录确认年龄（Cookie 缺失或已失效）",
    ),
)

# 明确指向 Bilibili Cookie 失效或触发风控登录要求的 yt-dlp 错误特征。
BILIBILI_COOKIE_FAILURE_PATTERNS = (
    (
        re.compile(r"HTTP Error 412|Precondition Failed", re.IGNORECASE),
        "Bilibili 触发 412 风控拦截（Cookie 可能已失效或需重新登录）",
    ),
    (
        re.compile(r"cookies? (?:are|is) no longer valid|cookies? may have expired", re.IGNORECASE),
        "Bilibili Cookie 已失效或过期",
    ),
    (
        re.compile(r"(?:this video requires login|please log in|login required|need to log in|需要登录|未登录)", re.IGNORECASE),
        "Bilibili 要求登录后访问（Cookie 缺失或已失效）",
    ),
)

COOKIE_FAILURE_PATTERNS = YOUTUBE_COOKIE_FAILURE_PATTERNS

YOUTUBE_GENERIC_LOGIN_PATTERN = re.compile(
    r"(?:login required|authentication required|please sign in)",
    re.IGNORECASE,
)


def normalize_site(site):
    """规范化站点标识，仅接受受支持的预设站点。"""
    if not isinstance(site, str):
        return DEFAULT_SITE
    normalized = site.strip().lower()
    if normalized in SITE_SPECS:
        return normalized
    raise ValueError(f"不支持的站点: {site}（当前仅支持: {', '.join(SUPPORTED_SITES)}）")


def get_site_spec(site=DEFAULT_SITE):
    return SITE_SPECS[normalize_site(site)]


def _normalize_domain(domain):
    if not isinstance(domain, str):
        return ""
    return domain.strip().lower()


def _domain_matches_suffixes(domain, suffixes):
    normalized = _normalize_domain(domain).lstrip(".")
    if not normalized:
        return False
    return any(
        normalized == suffix or normalized.endswith("." + suffix)
        for suffix in suffixes
    )


def is_allowed_cookie_domain(domain, site=DEFAULT_SITE):
    """判断 Cookie 域名是否属于指定站点的认证范围。"""
    spec = get_site_spec(site)
    return _domain_matches_suffixes(domain, spec["domain_suffixes"])


def filter_site_cookies(cookies, site=DEFAULT_SITE):
    """过滤出指定站点认证相关的 Cookie。"""
    if not isinstance(cookies, list):
        return []
    result = []
    for item in cookies:
        if not isinstance(item, dict):
            continue
        domain = item.get("domain")
        name = item.get("name")
        value = item.get("value")
        if not (isinstance(domain, str) and isinstance(name, str) and isinstance(value, str)):
            continue
        if not name.strip() or not is_allowed_cookie_domain(domain, site=site):
            continue
        result.append(item)
    return result


def filter_youtube_cookies(cookies):
    """向后兼容别名：过滤出 YouTube/Google 认证相关 Cookie。"""
    return filter_site_cookies(cookies, site="youtube")


def inspect_site_auth_cookies(cookies, site=DEFAULT_SITE):
    """检查 Cookie 列表是否包含指定站点的有效登录态，返回 (is_auth, auth_cookie_names)。"""
    spec = get_site_spec(site)
    filtered = filter_site_cookies(cookies, site=site)
    primary_names = set()
    all_auth_names = set()
    primary_set = spec["primary_auth_cookies"]
    security_set = spec["session_security_cookies"]
    primary_suffixes = spec["primary_domain_suffixes"]

    for item in filtered:
        domain = _normalize_domain(item.get("domain")).lstrip(".")
        name = (item.get("name") or "").strip()
        value = (item.get("value") or "").strip()
        if not name or not value:
            continue
        if name in primary_set or name in security_set:
            all_auth_names.add(name)
            if _domain_matches_suffixes(domain, primary_suffixes):
                primary_names.add(name)

    has_primary = bool(primary_names & primary_set)
    has_security = bool(all_auth_names & security_set)
    is_authenticated = has_primary and has_security
    return is_authenticated, sorted(all_auth_names)


def inspect_youtube_auth_cookies(cookies):
    return inspect_site_auth_cookies(cookies, site="youtube")


def has_site_auth_cookies(cookies, site=DEFAULT_SITE):
    authenticated, _ = inspect_site_auth_cookies(cookies, site=site)
    return authenticated


def has_youtube_auth_cookies(cookies):
    return has_site_auth_cookies(cookies, site="youtube")


def _format_expiry(expires):
    if expires is None or isinstance(expires, bool):
        return "0"
    try:
        numeric = int(float(expires))
    except (TypeError, ValueError):
        return "0"
    return str(max(0, numeric))


def _cookies_to_netscape_lines(cookies):
    lines = []
    for item in cookies:
        domain = (item.get("domain") or "").strip()
        if not domain:
            continue
        include_subdomains = "TRUE" if domain.startswith(".") else "FALSE"
        path = (item.get("path") or "/").strip() or "/"
        secure = "TRUE" if bool(item.get("secure")) else "FALSE"
        expires = _format_expiry(item.get("expires"))
        name = str(item.get("name", "")).replace("\t", " ").replace("\r", "").replace("\n", "")
        value = str(item.get("value", "")).replace("\t", " ").replace("\r", "").replace("\n", "")
        if not name:
            continue
        lines.append("\t".join([domain, include_subdomains, path, secure, expires, name, value]))
    return lines


def format_netscape_cookies(cookies):
    """将任意 Cookie dict 列表格式化为标准 Netscape HTTP Cookie File 文本。"""
    lines = [NETSCAPE_HEADER.rstrip("\n")]
    lines.extend(_cookies_to_netscape_lines(cookies))
    return "\n".join(lines) + "\n"


def cdp_cookies_to_netscape(cookies, site=DEFAULT_SITE):
    """将 CDP Cookie 列表按目标站点过滤并转换为标准 Netscape 文本。"""
    filtered = filter_site_cookies(cookies, site=site)
    return format_netscape_cookies(filtered)


def parse_netscape_cookies(text):
    """解析 Netscape cookies.txt 文本为 dict 列表（用于校验、合并与状态检查）。"""
    if not isinstance(text, str):
        return []
    cookies = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#") and not line.startswith("#HttpOnly_"):
            continue
        if line.startswith("#HttpOnly_"):
            line = line[len("#HttpOnly_"):]
        parts = line.split("\t")
        if len(parts) < 7:
            continue
        domain, _subdomains, path, secure, expires, name = parts[:6]
        value = "\t".join(parts[6:])
        cookies.append({
            "domain": domain,
            "path": path,
            "secure": secure.upper() == "TRUE",
            "expires": expires,
            "name": name,
            "value": value,
        })
    return cookies


def validate_netscape_cookie_text(text, site=DEFAULT_SITE):
    """校验 Netscape 文本是否包含指定站点的有效登录态，返回 (ok, error_or_none, info)。"""
    spec = get_site_spec(site)
    cookies = filter_site_cookies(parse_netscape_cookies(text), site=site)
    if not cookies:
        return (
            False,
            f"未解析到有效的 {spec['label']} Netscape Cookie 记录",
            {"cookie_count": 0, "auth_cookie_names": []},
        )
    authenticated, auth_names = inspect_site_auth_cookies(cookies, site=site)
    info = {
        "cookie_count": len(cookies),
        "auth_cookie_names": auth_names,
    }
    if not authenticated:
        if spec["id"] == "bilibili":
            hint = "缺少 SESSDATA 或 bili_jct / DedeUserID"
        else:
            hint = "缺少 LOGIN_INFO / SAPISID / __Secure-3PSID 等关键字段"
        return (
            False,
            f"尚未检测到 {spec['label']} 登录态 Cookie（{hint}）",
            info,
        )
    return True, None, info


def _atomic_write_text(filepath, content, mode=0o600):
    directory = os.path.dirname(os.path.abspath(filepath))
    if directory:
        os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".ytcookie-", dir=directory)
    try:
        os.chmod(tmp_path, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, filepath)
        try:
            os.chmod(filepath, mode)
        except OSError:
            pass
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _read_existing_cookies(cookie_file):
    if not cookie_file or not os.path.isfile(cookie_file):
        return []
    try:
        with open(cookie_file, "r", encoding="utf-8", errors="ignore") as handle:
            return parse_netscape_cookies(handle.read())
    except OSError:
        return []


def _load_raw_meta(config):
    meta_file = config.get("YOUTUBE_COOKIE_META_FILE", "")
    if not meta_file or not os.path.isfile(meta_file):
        return {}
    try:
        with open(meta_file, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _extract_sites_meta(raw_meta):
    sites = {}
    if isinstance(raw_meta.get("sites"), dict):
        for site_id, info in raw_meta["sites"].items():
            if site_id in SITE_SPECS and isinstance(info, dict):
                sites[site_id] = dict(info)
    # 兼容旧版扁平元数据（默认归属 youtube）
    if "youtube" not in sites and raw_meta.get("updated_at"):
        sites["youtube"] = {
            "updated_at": raw_meta.get("updated_at"),
            "cookie_count": raw_meta.get("cookie_count"),
            "auth_cookie_names": raw_meta.get("auth_cookie_names") or [],
            "source": raw_meta.get("source") or "remote_login",
        }
    return sites


def save_cookie_file(config, netscape_text, source="remote_login", site=DEFAULT_SITE):
    """按站点无损合并并原子保存 Netscape Cookie 文件（0600），更新元数据并清除该站点失效锁。"""
    site_id = normalize_site(site)
    ok, error, info = validate_netscape_cookie_text(netscape_text, site=site_id)
    if not ok:
        raise ValueError(error)

    cookie_file = config.get("YOUTUBE_COOKIE_FILE", "")
    if not cookie_file:
        raise ValueError("YOUTUBE_COOKIE_FILE 未配置")

    new_site_cookies = filter_site_cookies(parse_netscape_cookies(netscape_text), site=site_id)
    existing_cookies = _read_existing_cookies(cookie_file)
    # 保留其他站点的 Cookie，仅替换本次更新站点的域名记录
    preserved_cookies = [
        item for item in existing_cookies
        if not is_allowed_cookie_domain(item.get("domain"), site=site_id)
    ]
    merged_cookies = preserved_cookies + new_site_cookies
    merged_text = format_netscape_cookies(merged_cookies)
    _atomic_write_text(cookie_file, merged_text, mode=0o600)

    now_ts = int(time.time())
    site_meta = {
        "site": site_id,
        "updated_at": now_ts,
        "cookie_count": info["cookie_count"],
        "auth_cookie_names": info["auth_cookie_names"],
        "source": source,
    }

    raw_meta = _load_raw_meta(config)
    sites_meta = _extract_sites_meta(raw_meta)
    sites_meta[site_id] = site_meta
    combined_meta = {
        "updated_at": now_ts,
        "cookie_count": len(merged_cookies),
        "auth_cookie_names": info["auth_cookie_names"],
        "source": source,
        "last_site": site_id,
        "sites": sites_meta,
    }

    meta_file = config.get("YOUTUBE_COOKIE_META_FILE", "")
    if meta_file:
        _atomic_write_text(meta_file, json.dumps(combined_meta, ensure_ascii=False, indent=2), mode=0o600)

    clear_cookie_failure(config, site=site_id)
    return site_meta


def load_cookie_meta(config, site=None):
    """读取非敏感 Cookie 元数据；指定 site 时返回对应站点元数据。"""
    raw = _load_raw_meta(config)
    if not raw:
        return None
    if site is None:
        return raw
    site_id = normalize_site(site)
    return _extract_sites_meta(raw).get(site_id)


def _load_failures_map(config):
    lock_file = config.get("YOUTUBE_COOKIE_FAIL_LOCK_FILE", "")
    if not lock_file or not os.path.isfile(lock_file):
        return {}
    try:
        with open(lock_file, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return {"youtube": {"reason": "YouTube Cookie 已失效"}}
    if not isinstance(data, dict):
        return {"youtube": {"reason": "YouTube Cookie 已失效"}}
    if isinstance(data.get("sites"), dict):
        return {
            site_id: item
            for site_id, item in data["sites"].items()
            if site_id in SITE_SPECS and isinstance(item, dict)
        }
    # 兼容旧版扁平 fail-lock 文件
    site_id = data.get("site") if data.get("site") in SITE_SPECS else "youtube"
    return {site_id: data}


def _save_failures_map(config, failures_map):
    lock_file = config.get("YOUTUBE_COOKIE_FAIL_LOCK_FILE", "")
    if not lock_file:
        return
    if not failures_map:
        if os.path.exists(lock_file):
            try:
                os.remove(lock_file)
            except OSError:
                pass
        return
    # 顶层保留首个失效站点的摘要字段，兼顾旧版只读检查
    first_site, first_entry = next(iter(failures_map.items()))
    payload = {
        "site": first_site,
        "detected_at": first_entry.get("detected_at"),
        "reason": first_entry.get("reason", ""),
        "sites": failures_map,
    }
    _atomic_write_text(lock_file, json.dumps(payload, ensure_ascii=False, indent=2), mode=0o600)


def load_cookie_failure(config, site=None):
    """读取失效告警锁内容；未失效返回 None。指定 site 时只返回该站点。"""
    failures = _load_failures_map(config)
    if not failures:
        return None
    if site is not None:
        return failures.get(normalize_site(site))
    # 未指定 site 时优先返回 youtube，其次返回任意失效站点
    return failures.get("youtube") or next(iter(failures.values()))


def clear_cookie_failure(config, site=None):
    """清除指定站点（或全部站点）的 Cookie 失效告警锁。"""
    lock_file = config.get("YOUTUBE_COOKIE_FAIL_LOCK_FILE", "")
    if not lock_file:
        return
    if site is None:
        if os.path.exists(lock_file):
            try:
                os.remove(lock_file)
            except OSError:
                pass
        return
    site_id = normalize_site(site)
    failures = _load_failures_map(config)
    if site_id in failures:
        failures.pop(site_id, None)
        _save_failures_map(config, failures)


def detect_url_site(url):
    """根据 URL 主机名识别目标站点（'youtube' / 'bilibili' / None）。"""
    if not isinstance(url, str) or not url.strip():
        return None
    try:
        host = (urlsplit(url.strip()).hostname or "").lower().rstrip(".")
    except ValueError:
        return None
    if not host:
        return None
    for site_id, spec in SITE_SPECS.items():
        if host in spec["url_hosts"] or any(host.endswith(suffix) for suffix in spec["url_suffixes"]):
            return site_id
    return None


def is_youtube_url(url):
    return detect_url_site(url) == "youtube"


def is_bilibili_url(url):
    return detect_url_site(url) == "bilibili"


def detect_cookie_error_with_site(error_text, url=None):
    """从 yt-dlp 错误输出识别失效站点与原因，返回 (site_id, reason) 或 (None, None)。"""
    if not isinstance(error_text, str) or not error_text.strip():
        return None, None
    text = error_text.strip()
    lower = text.lower()
    url_site = detect_url_site(url)

    # 先判断 Bilibili 上下文
    is_bili_ctx = (url_site == "bilibili") or (
        url_site is None and ("[bilibili" in lower or "bilibili.com" in lower or "b23.tv" in lower)
    )
    if is_bili_ctx:
        for pattern, reason in BILIBILI_COOKIE_FAILURE_PATTERNS:
            if pattern.search(text):
                return "bilibili", reason
        return None, None

    # 再判断 YouTube 上下文
    is_yt_ctx = (url_site == "youtube") or (
        url_site is None and ("[youtube" in lower or "youtube" in lower)
    )
    if is_yt_ctx:
        for pattern, reason in YOUTUBE_COOKIE_FAILURE_PATTERNS:
            if pattern.search(text):
                return "youtube", reason
        if YOUTUBE_GENERIC_LOGIN_PATTERN.search(text):
            return "youtube", "YouTube 要求重新登录（Cookie 可能已失效）"

    return None, None


def detect_cookie_error_reason(error_text, url=None):
    """向后兼容：返回 Cookie 失效原因文本或 None。"""
    _, reason = detect_cookie_error_with_site(error_text, url=url)
    return reason


def get_cookie_login_public_url(config, site=None):
    """推导给用户和 Bark 通知使用的 /cookie/login 公网入口链接。"""
    suffix = f"/cookie/login?site={normalize_site(site)}" if site else "/cookie/login"
    for key in ("COOKIE_LOGIN_PUBLIC_BASE_URL", "MCP_PUBLIC_BASE_URL"):
        base = config.get(key)
        if isinstance(base, str) and base.strip():
            return base.strip().rstrip("/") + suffix

    oauth_redirect = config.get("GOOGLE_OAUTH_REDIRECT_URI")
    if isinstance(oauth_redirect, str) and oauth_redirect.strip():
        parsed = urlsplit(oauth_redirect.strip())
        if parsed.scheme and parsed.netloc:
            return f"{parsed.scheme}://{parsed.netloc}{suffix}"

    return suffix


def _format_timestamp(ts, timezone_name="Asia/Shanghai"):
    if not ts:
        return ""
    try:
        tz = pytz.timezone(timezone_name or "UTC")
        return datetime.fromtimestamp(int(ts), tz=timezone.utc).astimezone(tz).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return ""


def report_cookie_failure(config, reason, url="", logger=None, notify_fn=None, site=None):
    """按站点记录 Cookie 失效状态，并按冷却时间发送 Bark 提醒（防止重复刷屏）。"""
    lock_file = config.get("YOUTUBE_COOKIE_FAIL_LOCK_FILE", "")
    if not lock_file:
        return False

    site_id = normalize_site(site) if site else (detect_url_site(url) or DEFAULT_SITE)
    spec = get_site_spec(site_id)

    now_ts = int(time.time())
    cooldown = config.get("YOUTUBE_COOKIE_ALERT_COOLDOWN_SECONDS", 12 * 60 * 60)
    if not isinstance(cooldown, (int, float)) or isinstance(cooldown, bool) or cooldown < 0:
        cooldown = 12 * 60 * 60

    failures = _load_failures_map(config)
    existing = failures.get(site_id) or {}
    last_notified_at = existing.get("last_notified_at") or 0
    should_notify = (not last_notified_at) or ((now_ts - int(last_notified_at)) >= cooldown)

    entry = {
        "site": site_id,
        "detected_at": existing.get("detected_at") or now_ts,
        "last_seen_at": now_ts,
        "reason": str(reason or f"{spec['label']} Cookie 已失效"),
        "url": str(url or ""),
        "last_notified_at": now_ts if should_notify else last_notified_at,
    }

    notified = False
    if should_notify:
        login_url = get_cookie_login_public_url(config, site=site_id)
        title = f"{spec['label']} Cookie 已失效，请重新登录"
        content = f"原因: {entry['reason']}\n重新登录: {login_url}"
        if entry["url"]:
            content += f"\n触发任务: {entry['url']}"
        try:
            if notify_fn is not None:
                notify_fn(title, content)
                notified = True
            else:
                device_token = (config.get("BARK_DEVICE_TOKEN") or "").strip()
                if device_token:
                    import bark_util

                    bark_util.bark_notify(device_token, title=title, content=content)
                    notified = True
        except Exception as exc:
            if logger is not None:
                logger.warning("发送 %s Cookie 失效 Bark 通知失败: %s", spec["label"], exc)
            entry["last_notified_at"] = last_notified_at

    failures[site_id] = entry
    try:
        _save_failures_map(config, failures)
    except OSError as exc:
        if logger is not None:
            logger.warning("写入 Cookie 失效锁失败: %s", exc)

    return notified


def _conf_has_explicit_cookies(conf_path):
    """检查 yt-dlp 配置文件是否已经显式声明了 --cookies 或 --cookies-from-browser。"""
    if not conf_path or not os.path.isfile(conf_path):
        return False
    try:
        with open(conf_path, "r", encoding="utf-8", errors="ignore") as handle:
            for raw_line in handle:
                line = raw_line.strip()
                if not line or line.startswith("#"):
                    continue
                if re.match(r"^--cookies(?:-from-browser)?(?:\s|=|$)", line):
                    return True
    except OSError:
        return False
    return False


def get_ytdlp_extra_cookie_args(config, conf_path=None):
    """返回应追加到 yt-dlp 命令的 --cookies 参数；若 conf 已显式声明或文件不存在则返回空。"""
    cookie_file = config.get("YOUTUBE_COOKIE_FILE", "")
    if not cookie_file or not os.path.isfile(cookie_file):
        return []
    try:
        if os.path.getsize(cookie_file) <= 0:
            return []
    except OSError:
        return []
    if _conf_has_explicit_cookies(conf_path):
        return []
    return ["--cookies", cookie_file]


def get_cookie_status(config):
    """返回适合页面展示和 API 输出的非敏感 Cookie 状态摘要（含分站点状态）。"""
    cookie_file = config.get("YOUTUBE_COOKIE_FILE", "")
    file_exists = bool(cookie_file and os.path.isfile(cookie_file) and os.path.getsize(cookie_file) > 0)
    all_cookies = _read_existing_cookies(cookie_file) if file_exists else []
    raw_meta = _load_raw_meta(config)
    sites_meta = _extract_sites_meta(raw_meta)
    failures_map = _load_failures_map(config)
    tz_name = config.get("TIMEZONE", "Asia/Shanghai")

    file_mtime = None
    if file_exists:
        try:
            file_mtime = int(os.path.getmtime(cookie_file))
        except OSError:
            file_mtime = None

    sites_status = {}
    failed_sites = []
    for site_id in SUPPORTED_SITES:
        spec = SITE_SPECS[site_id]
        site_cookies = filter_site_cookies(all_cookies, site=site_id)
        has_auth, auth_names = inspect_site_auth_cookies(site_cookies, site=site_id)
        s_meta = sites_meta.get(site_id) or {}
        s_fail = failures_map.get(site_id)

        site_exists = bool(site_cookies) and has_auth
        updated_at = s_meta.get("updated_at") or (file_mtime if site_exists else None)
        site_failed = s_fail is not None
        if site_failed:
            failed_sites.append(site_id)

        sites_status[site_id] = {
            "id": site_id,
            "label": spec["label"],
            "exists": site_exists,
            "updated_at": updated_at,
            "updated_at_text": _format_timestamp(updated_at, tz_name),
            "cookie_count": len(site_cookies) if site_cookies else s_meta.get("cookie_count"),
            "auth_cookie_names": auth_names or s_meta.get("auth_cookie_names") or [],
            "source": s_meta.get("source") or ("file" if site_exists else ""),
            "last_checked_at": s_meta.get("last_checked_at"),
            "last_checked_at_text": _format_timestamp(s_meta.get("last_checked_at"), tz_name),
            "last_check_result": s_meta.get("last_check_result") or "",
            "failed": site_failed,
            "healthy": site_exists and not site_failed,
            "fail_reason": (s_fail or {}).get("reason", ""),
            "fail_detected_at": (s_fail or {}).get("detected_at"),
            "fail_detected_at_text": _format_timestamp((s_fail or {}).get("detected_at"), tz_name),
            "login_url": f"/cookie/login?site={site_id}",
        }

    # 顶层字段保持向后兼容（默认映射 YouTube，如有任意站点失效则顶层 failed=True 以便首页提示）
    yt = sites_status["youtube"]
    primary_failed_site = failed_sites[0] if failed_sites else None
    primary_fail = sites_status[primary_failed_site] if primary_failed_site else None
    any_exists = any(s["exists"] for s in sites_status.values()) or file_exists

    return {
        "exists": any_exists,
        "cookie_file_configured": bool(cookie_file),
        "updated_at": yt["updated_at"] or raw_meta.get("updated_at") or file_mtime,
        "updated_at_text": _format_timestamp(
            yt["updated_at"] or raw_meta.get("updated_at") or file_mtime,
            tz_name,
        ),
        "cookie_count": len(all_cookies) if all_cookies else raw_meta.get("cookie_count"),
        "auth_cookie_names": yt["auth_cookie_names"],
        "source": yt["source"],
        "failed": bool(failed_sites),
        "failed_sites": failed_sites,
        "primary_failed_site": primary_failed_site or "",
        "healthy": yt["healthy"] and not failed_sites,
        "fail_reason": primary_fail["fail_reason"] if primary_fail else "",
        "fail_detected_at": primary_fail["fail_detected_at"] if primary_fail else None,
        "fail_detected_at_text": primary_fail["fail_detected_at_text"] if primary_fail else "",
        "login_enabled": is_cookie_login_enabled(config),
        "login_url": f"/cookie/login?site={primary_failed_site}" if primary_failed_site else "/cookie/login",
        "supported_sites": list(SUPPORTED_SITES),
        "sites": sites_status,
    }


def _build_requests_cookie_jar(cookies):
    jar = requests.cookies.RequestsCookieJar()
    for item in cookies:
        domain = (item.get("domain") or "").strip()
        name = (item.get("name") or "").strip()
        value = item.get("value")
        path = (item.get("path") or "/").strip() or "/"
        if not domain or not name or not isinstance(value, str):
            continue
        jar.set(name, value, domain=domain, path=path)
    return jar


def _get_probe_proxies(config):
    proxy = (
        str(config.get("COOKIE_HEALTH_CHECK_PROXY") or "").strip()
        or str(config.get("COOKIE_LOGIN_PROXY") or "").strip()
    )
    if not proxy:
        return None
    return {"http": proxy, "https": proxy}


def _record_site_check_meta(config, site_id, result_status, checked_at):
    meta_file = config.get("YOUTUBE_COOKIE_META_FILE", "")
    if not meta_file:
        return
    raw_meta = _load_raw_meta(config)
    sites_meta = _extract_sites_meta(raw_meta)
    entry = dict(sites_meta.get(site_id) or {"site": site_id})
    entry["last_checked_at"] = checked_at
    entry["last_check_result"] = result_status
    sites_meta[site_id] = entry
    raw_meta["sites"] = sites_meta
    try:
        _atomic_write_text(meta_file, json.dumps(raw_meta, ensure_ascii=False, indent=2), mode=0o600)
    except OSError:
        pass


def _probe_youtube_cookie(cookie_jar, proxies=None, timeout=COOKIE_PROBE_TIMEOUT_SECONDS, requester=None):
    """通过单次轻量请求 https://www.youtube.com/account 检测 YouTube 登录态。"""
    http_get = requester or requests.get
    headers = {
        "User-Agent": COOKIE_PROBE_USER_AGENT,
        "Accept-Language": "en-US,en;q=0.9",
    }
    try:
        resp = http_get(
            "https://www.youtube.com/account",
            cookies=cookie_jar,
            headers=headers,
            proxies=proxies,
            allow_redirects=False,
            timeout=timeout,
        )
    except Exception as exc:
        return {"valid": None, "inconclusive": True, "reason": f"网络异常（跳过不误报）: {exc}"}

    if resp.status_code in (301, 302, 303, 307, 308):
        location = (resp.headers.get("Location") or "").strip()
        parsed_loc = urlsplit(location)
        loc_host = (parsed_loc.hostname or "").lower()
        loc_path = (parsed_loc.path or "").lower()
        if (
            "accounts.google.com" in loc_host
            or "accounts.youtube.com" in loc_host
            or "servicelogin" in loc_path
            or loc_path.startswith("/signin")
        ):
            return {
                "valid": False,
                "inconclusive": False,
                "reason": "定时巡检发现 YouTube Cookie 已失效（访问账号页被重定向至登录页）",
            }
        return {
            "valid": None,
            "inconclusive": True,
            "reason": f"YouTube 返回非登录重定向 (HTTP {resp.status_code})，跳过不误报",
        }

    if resp.status_code in (401, 403):
        return {
            "valid": False,
            "inconclusive": False,
            "reason": f"定时巡检发现 YouTube 返回 HTTP {resp.status_code}（Cookie 可能已失效）",
        }

    if resp.status_code == 200:
        body = resp.text or ""
        if '"LOGGED_IN":true' in body:
            return {"valid": True, "inconclusive": False, "reason": ""}
        if '"LOGGED_IN":false' in body:
            return {
                "valid": False,
                "inconclusive": False,
                "reason": "定时巡检发现 YouTube Cookie 已失效（页面处于未登录状态）",
            }
        return {
            "valid": None,
            "inconclusive": True,
            "reason": "YouTube 响应未包含明确登录标识，跳过不误报",
        }

    return {
        "valid": None,
        "inconclusive": True,
        "reason": f"YouTube 巡检返回暂态 HTTP {resp.status_code}，跳过不误报",
    }


def _probe_bilibili_cookie(cookie_jar, proxies=None, timeout=COOKIE_PROBE_TIMEOUT_SECONDS, requester=None):
    """通过单次轻量请求 https://api.bilibili.com/x/web-interface/nav 检测 Bilibili 登录态。"""
    http_get = requester or requests.get
    headers = {
        "User-Agent": COOKIE_PROBE_USER_AGENT,
        "Referer": "https://www.bilibili.com/",
    }
    try:
        resp = http_get(
            "https://api.bilibili.com/x/web-interface/nav",
            cookies=cookie_jar,
            headers=headers,
            proxies=proxies,
            timeout=timeout,
        )
    except Exception as exc:
        return {"valid": None, "inconclusive": True, "reason": f"网络异常（跳过不误报）: {exc}"}

    if resp.status_code == 412:
        return {
            "valid": False,
            "inconclusive": False,
            "reason": "定时巡检发现 Bilibili 返回 412 风控拦截，请重新登录更新 Cookie",
        }

    if resp.status_code == 200:
        try:
            payload = resp.json()
        except ValueError:
            return {"valid": None, "inconclusive": True, "reason": "Bilibili 返回非 JSON 响应，跳过不误报"}
        code = payload.get("code")
        is_login = (payload.get("data") or {}).get("isLogin")
        if code == 0 and is_login is True:
            return {"valid": True, "inconclusive": False, "reason": ""}
        if code == -101 or is_login is False:
            return {
                "valid": False,
                "inconclusive": False,
                "reason": "定时巡检发现 Bilibili Cookie 已失效（账号处于未登录状态）",
            }
        return {
            "valid": None,
            "inconclusive": True,
            "reason": f"Bilibili 接口返回未知状态码 {code}，跳过不误报",
        }

    return {
        "valid": None,
        "inconclusive": True,
        "reason": f"Bilibili 巡检返回暂态 HTTP {resp.status_code}，跳过不误报",
    }


def check_site_cookie_health(config, site, logger=None, notify_fn=None, requester=None):
    """主动检测指定已配置站点的 Cookie 是否仍然有效；仅明确失效时写入失效锁并推送 Bark。"""
    site_id = normalize_site(site)
    spec = get_site_spec(site_id)
    cookie_file = config.get("YOUTUBE_COOKIE_FILE", "")
    all_cookies = _read_existing_cookies(cookie_file)
    site_cookies = filter_site_cookies(all_cookies, site=site_id)
    if not site_cookies or not has_site_auth_cookies(site_cookies, site=site_id):
        return {
            "site": site_id,
            "label": spec["label"],
            "status": "skipped",
            "reason": "未配置该站点 Cookie",
            "notified": False,
        }

    jar = _build_requests_cookie_jar(site_cookies)
    proxies = _get_probe_proxies(config)
    if site_id == "bilibili":
        probe = _probe_bilibili_cookie(jar, proxies=proxies, requester=requester)
    else:
        probe = _probe_youtube_cookie(jar, proxies=proxies, requester=requester)

    now_ts = int(time.time())
    if probe["valid"] is True:
        _record_site_check_meta(config, site_id, "ok", now_ts)
        clear_cookie_failure(config, site=site_id)
        if logger is not None:
            logger.info("Cookie 定时巡检通过: %s 登录态正常", spec["label"])
        return {
            "site": site_id,
            "label": spec["label"],
            "status": "ok",
            "reason": "",
            "notified": False,
        }

    if probe["valid"] is False:
        _record_site_check_meta(config, site_id, "failed", now_ts)
        notified = report_cookie_failure(
            config,
            reason=probe["reason"],
            url="",
            logger=logger,
            notify_fn=notify_fn,
            site=site_id,
        )
        if logger is not None:
            logger.warning(
                "Cookie 定时巡检失效: %s -> %s（Bark 已推送: %s）",
                spec["label"],
                probe["reason"],
                notified,
            )
        return {
            "site": site_id,
            "label": spec["label"],
            "status": "failed",
            "reason": probe["reason"],
            "notified": notified,
        }

    _record_site_check_meta(config, site_id, "inconclusive", now_ts)
    if logger is not None:
        logger.warning("Cookie 定时巡检暂态跳过: %s -> %s", spec["label"], probe["reason"])
    return {
        "site": site_id,
        "label": spec["label"],
        "status": "inconclusive",
        "reason": probe["reason"],
        "notified": False,
    }


def run_cookie_health_checks(config, sites=None, logger=None, notify_fn=None, requester=None):
    """依次巡检所有已配置站点的 Cookie 有效性。"""
    target_sites = [normalize_site(s) for s in (sites or SUPPORTED_SITES)]
    results = {}
    for site_id in target_sites:
        results[site_id] = check_site_cookie_health(
            config,
            site=site_id,
            logger=logger,
            notify_fn=notify_fn,
            requester=requester,
        )
    return results
