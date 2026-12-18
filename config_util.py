import os
from datetime import datetime

import json5
import pytz

MOVE_STAGING_PREFIX = '.pyyoutubedl-moving-'
DEFAULT_PLAYLIST_MAX_ITEMS = 20
DEFAULT_PLAYLIST_AUDIO_MAX_ITEMS = 200
RUNTIME_CONFIG_DIR_ENV = 'PYYOUTUBEDL_RUNTIME_CONFIG_DIR'

# 默认配置
DEFAULT_CONFIG = {
    # 下载器配置
    "URLS_DIR": "./urls",           # 存放待下载URL文件的目录
    "TMP_DIR": "./tmp",             # 下载时的临时目录
    "FILES_DIR": "./files",         # 下载完成后的文件存放目录
    "LOG_DIR": "../logs",           # 日志存放目录
    "MAX_WORKERS": 4,               # 最大并行下载数
    "PLAYLIST_MAX_ITEMS": DEFAULT_PLAYLIST_MAX_ITEMS, # 单个播放列表的视频只下载前 N 个条目
    "PLAYLIST_AUDIO_MAX_ITEMS": DEFAULT_PLAYLIST_AUDIO_MAX_ITEMS, # 单个播放列表的音频只下载前 N 个条目
    "DOWNLOAD_MIN_INTERVAL_SECONDS": 10, # 两次下载启动的最小间隔（秒），0 表示不限速
    "RESUME_INTERRUPTED_DOWNLOADS": False, # 下载器启动时是否恢复遗留的 .downloading 任务
    "DOWNLOAD_URL_BLOCK_PRIVATE_NETWORKS": True, # 拒绝本机、内网、链路本地及其他非公网地址
    "DOWNLOAD_URL_RESOLVE_HOSTS": True, # 下载前解析域名并拒绝解析到非公网地址的域名
    "DOWNLOAD_URL_BLOCKED_HOSTS": [], # 额外禁止的主机名、IP、CIDR 或 *.example.com
    "DOWNLOAD_URL_MAX_LENGTH": 4096, # 单个下载 URL 最大长度
    "MAX_LOG_SIZE": 10 * 1024 * 1024, # 单个日志文件最大字节数
    "BACKUP_COUNT": 5,              # 日志备份保留数量
    "YT_DLP_OUTPUT_TEMPLATE": "%(title.0:20)s-%(id)s.%(ext)s", # yt-dlp 文件名输出模板
    "PLAYER_FILENAME_EXCLUDE_KEYWORDS": [], # 播放器列表排除的文件名关键词
    "AUDIO_PLAYER_FALLBACK_COVER_URL": "/static/images/audio-cover-default.svg", # 音频封面加载失败时的默认图
    "SHOW_WALINE_ON_INDEX": False,  # 是否在首页显示 Waline 评论
    "SHOW_WALINE_ON_PLAYER": False, # 是否在播放页显示 Waline 评论
    "AI_API_BASE_URL": "",          # AI 总结使用的 chat/completions 兼容接口
    "AI_API_MODEL": "",             # AI 总结模型名称
    "AI_API_TOKEN": "",             # AI 总结接口 Token
    "AI_SUMMARY_DB_PATH": "./data/ai_summaries.sqlite3", # AI 总结持久化数据库
    "AI_SUMMARY_ACCESS_TOKEN": "",  # Chrome 扩展调用 AI 总结接口的独立令牌
    "AI_SUMMARY_JOB_RETENTION_DAYS": 30, # 已完成/失败 AI 任务记录保留天数
    "BARK_DEVICE_TOKEN": "",        # Bark 通知推送 Token
    "EXTENSION_LOG_TOKEN": "",      # Chrome 扩展读取 downloader.log 的访问令牌；为空时禁用接口
    
    # WebDAV上传器配置
    "ENABLE_WEBDAV_UPLOAD": True,  # 是否将下载完成的文件上传到 WebDAV
    "WEBDAV_CREATE_DATE_DIR": True, # 是否按日期创建 WebDAV 子目录；关闭时直接上传到配置根目录
    "WEBDAV_UPLOAD_EXCLUDE_KEYWORDS": [], # WebDAV 上传排除的文件名关键词
    "WEBDAV_OPTIONS": {},           # WebDAV 连接选项 (hostname, login, password 等)
    "UPLOAD_MAX_RETRIES": 1,        # 首次上传失败后的最大重试次数
    "UPLOAD_RETRY_DELAY": 60,       # 上传失败重试间隔（秒）
    "WEBDAV_RECONNECT_INTERVAL": 30, # WebDAV 启动连接失败后的重连间隔（秒）
    "DELETE_AFTER_UPLOAD": True,    # 上传成功后是否删除本地文件
    "FILES_EXPIRE_DAYS": 1,         # 本地文件过期时间（天），超过此时间将被清理，0表示不清理
    "ENABLE_WEBDAV_CLEANUP": False, # 是否启用远端按天清理
    "VIDEO_WEBDAV_RETENTION_DAYS": 7, # 视频远端保留天数；0 表示不清理
    "AUDIO_WEBDAV_RETENTION_DAYS": 30, # 音频远端保留天数；0 表示不清理
    "WEBDAV_CLEANUP_INTERVAL_HOURS": 24, # 远端清理检查间隔（正整数小时）
    "WEBDAV_CLEANUP_DRY_RUN": True, # 仅记录待删除项，不执行远端删除
    "WEBDAV_UPLOAD_DB_PATH": "./data/webdav_uploads.sqlite3", # 根目录上传成功记录
    
    # 通用配置
    "TIMEZONE": "Asia/Shanghai",    # 系统使用的时区
    "FLASK_PORT": 5100,              # Flask Web 应用监听端口

    # YouTube OAuth 与播放列表监控
    "GOOGLE_OAUTH_CLIENT_ID": "",    # Google OAuth 客户端 ID
    "GOOGLE_OAUTH_CLIENT_SECRET": "",# Google OAuth 客户端密钥
    "GOOGLE_OAUTH_REDIRECT_URI": "https://yter.cellmean.com/oauth/callback",  # OAuth 回调地址
    "GOOGLE_OAUTH_TOKEN_FILE": "./data/youtube_token.json",  # OAuth 令牌文件
    "GOOGLE_OAUTH_FAIL_LOCK_FILE": "./data/youtube_oauth_fail.lock",  # 刷新失败锁
    "GOOGLE_OAUTH_USER_FILE": "./data/youtube_user.json",   # 授权用户信息（头像/名称）
    "OAUTH_AUTH_USERNAME": "",          # /oauth/start 的 Basic Auth 用户名（空则不启用）
    "OAUTH_AUTH_PASSWORD_SHA256": "",   # 密码的 sha256 十六进制哈希，禁止明文（空则不启用）
    "ENABLE_OAUTH_BASIC_AUTH": False,   # 是否启用应用内 Basic Auth；默认关闭（已有反代整站认证时避免双重弹窗）
    "YOUTUBE_API_PROXY": "",         # YouTube API 可选代理（如 socks5h://host:port）
    "PLAYLIST_POLL_INTERVAL_SECONDS": 300,  # 播放列表轮询间隔（秒）
    "PLAYLIST_MAX_ITEMS_PER_RUN": 10,       # 每次每列表最多处理条目数
    "MONITOR_PLAYLISTS": {},         # {playlistId: [types]}
    "ENABLE_PLAYLIST_MONITOR": True, # 是否启动播放列表监控 worker；默认启动，设为 false 可禁用
    "FLASK_SECRET_KEY": "",          # OAuth state 会话签名密钥

    # MCP 服务（支持 Claude / ChatGPT 网页版 OAuth 2.1 及本地客户端 Bearer Token）
    "ENABLE_MCP_SERVER": False,      # 是否启用 MCP 服务；默认关闭
    "MCP_PATH": "/mcp",              # MCP Streamable HTTP 端点路径
    "MCP_ACCESS_TOKEN": "",          # 静态 Bearer 令牌（可选，供本地/桌面 MCP 客户端使用）
    "MCP_PUBLIC_BASE_URL": "",       # 对外公网 HTTPS 地址（如 https://yter.cellmean.com），留空则按请求推导
    "MCP_MAX_PENDING_TASKS": 50,     # 排队与下载中任务总数上限，防止 LLM 循环下单打满队列
    "MCP_RATE_LIMIT_PER_MINUTE": 120, # 单授权主体每分钟最大工具调用次数
    "MCP_WRITE_RATE_LIMIT_PER_MINUTE": 30, # 单授权主体每分钟最大写操作次数

    # MCP OAuth 2.1（供 Claude / ChatGPT 网页版自定义 MCP 连接器授权）
    "ENABLE_MCP_OAUTH": False,       # 是否启用内置 OAuth 2.1（CIMD + DCR + PKCE）
    "MCP_OAUTH_DB_PATH": "./data/mcp_oauth.sqlite3", # MCP OAuth 客户端与令牌哈希数据库
    "MCP_OAUTH_ADMIN_PASSWORD_SHA256": "", # 授权确认页管理员口令的 sha256 十六进制哈希，禁止明文
    "MCP_OAUTH_ENABLE_CIMD": True,   # 是否启用 Client ID Metadata Document（Claude 网页版默认使用）
    "MCP_OAUTH_ACCESS_TOKEN_TTL_SECONDS": 3600, # Access Token 有效期（秒）
    "MCP_OAUTH_REFRESH_TOKEN_IDLE_TTL_SECONDS": 90 * 24 * 60 * 60, # Refresh Token 闲置过期时间（秒，默认 90 天）
    "MCP_OAUTH_ALLOWED_REDIRECT_HOSTS": [], # 可选：限制 DCR 允许的回调域名白名单；留空允许任意 HTTPS 或本机回环

    # YouTube 下载 Cookie 管理与按需远程浏览器登录（方案 B）
    "YOUTUBE_COOKIE_FILE": "./data/youtube-cookies.txt", # YouTube 下载使用的 Netscape 格式 Cookie 文件
    "YOUTUBE_COOKIE_META_FILE": "./data/youtube_cookie_meta.json", # Cookie 元数据（更新时间、数量、非敏感字段名）
    "YOUTUBE_COOKIE_FAIL_LOCK_FILE": "./data/youtube_cookie_fail.lock", # Cookie 失效状态与 Bark 提醒冷却锁
    "YOUTUBE_COOKIE_ALERT_COOLDOWN_SECONDS": 12 * 60 * 60, # Cookie 失效 Bark 推送最小冷却间隔（秒）
    "ENABLE_COOKIE_HEALTH_CHECK": False, # 是否启用后台定时低频巡检已保存的站点 Cookie 有效性
    "COOKIE_HEALTH_CHECK_INTERVAL_SECONDS": 3 * 60 * 60, # Cookie 定时巡检间隔（秒，默认 3 小时，最小 300 秒）
    "COOKIE_HEALTH_CHECK_PROXY": "", # Cookie 巡检请求可选代理；留空时回退 COOKIE_LOGIN_PROXY
    "ENABLE_COOKIE_LOGIN": False, # 是否启用按需远程浏览器登录获取 YouTube Cookie
    "COOKIE_LOGIN_SERVICE_URL": "", # cookie-login sidecar 内部控制地址（如 http://cookie-login:5199）
    "COOKIE_LOGIN_INTERNAL_TOKEN": "", # 调用 cookie-login 内部控制 API 的共享令牌
    "COOKIE_LOGIN_PUBLIC_BASE_URL": "", # 对外公网地址（用于 Bark 通知直达链接）；留空时回退到 MCP_PUBLIC_BASE_URL 或 OAuth 回调域名
    "COOKIE_LOGIN_VNC_PATH": "/cookie/vnc/", # 浏览器访问 noVNC 的路径前缀或完整 URL（建议反代同域名 /cookie/vnc/）
    "COOKIE_LOGIN_SESSION_TIMEOUT_SECONDS": 300, # 单次远程浏览器登录会话超时时间（秒）
    "COOKIE_LOGIN_PROXY": "", # 远程浏览器可选代理（如 http://host:port 或 socks5://host:port），留空直连
    "ENABLE_COOKIE_LOGIN_BASIC_AUTH": False, # 是否对 /cookie/login 启用应用内 Basic Auth（反代无认证时建议开启）
    "COOKIE_LOGIN_AUTH_USERNAME": "", # /cookie/login 的 Basic Auth 用户名（留空时可回退 OAUTH_AUTH_USERNAME）
    "COOKIE_LOGIN_AUTH_PASSWORD_SHA256": "", # /cookie/login 的 Basic Auth 密码 sha256 哈希，禁止明文
}

# 需要转换为绝对路径的配置项
PATH_CONFIG_KEYS = [
    "URLS_DIR",  "TMP_DIR",
    "FILES_DIR", "LOG_DIR", "AI_SUMMARY_DB_PATH", "WEBDAV_UPLOAD_DB_PATH",
    "MCP_OAUTH_DB_PATH",
    "GOOGLE_OAUTH_TOKEN_FILE", "GOOGLE_OAUTH_FAIL_LOCK_FILE",
    "GOOGLE_OAUTH_USER_FILE",
    "YOUTUBE_COOKIE_FILE", "YOUTUBE_COOKIE_META_FILE",
    "YOUTUBE_COOKIE_FAIL_LOCK_FILE",
]


def build_dated_output_template(output_template, timezone_name):
    """在 yt-dlp 原命名模板前添加下载开始时间（MMDDHHmm-）。"""
    timezone = pytz.timezone(timezone_name)
    prefix = datetime.now(timezone).strftime('%m%d%H%M')
    return f"{prefix}-{output_template}"


def is_webdav_upload_enabled(runtime_config):
    """返回是否启用 WebDAV 上传；未配置时默认启用。"""
    return bool(runtime_config.get("ENABLE_WEBDAV_UPLOAD", True))


def is_ai_summary_enabled(runtime_config):
    """AI 接口三项配置完整时启用持久化总结 worker。"""
    return all(
        isinstance(runtime_config.get(key), str)
        and runtime_config.get(key).strip()
        for key in ('AI_API_BASE_URL', 'AI_API_MODEL', 'AI_API_TOKEN')
    )


def _positive_int_config(runtime_config, key, default):
    """读取正整数配置，无效值回退为默认值。"""
    value = runtime_config.get(key, default)
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        return default
    return value


def get_playlist_max_items(runtime_config, mode='video'):
    """返回播放列表按下载类型允许的条目数，无效配置回退为默认值。

    视频读取 PLAYLIST_MAX_ITEMS（默认 20），音频读取
    PLAYLIST_AUDIO_MAX_ITEMS（默认 200）。
    """
    if mode == 'audio':
        return _positive_int_config(
            runtime_config,
            "PLAYLIST_AUDIO_MAX_ITEMS",
            DEFAULT_PLAYLIST_AUDIO_MAX_ITEMS,
        )
    return _positive_int_config(
        runtime_config,
        "PLAYLIST_MAX_ITEMS",
        DEFAULT_PLAYLIST_MAX_ITEMS,
    )


def is_playlist_monitor_switch_on(runtime_config):
    """返回 ENABLE_PLAYLIST_MONITOR 开关状态；默认开启（True）。"""
    return bool(runtime_config.get("ENABLE_PLAYLIST_MONITOR", True))


def is_playlist_monitor_enabled(runtime_config):
    """开关开启且 OAuth 客户端 ID/密钥与播放列表映射均配置时启用播放列表监控。"""
    if not is_playlist_monitor_switch_on(runtime_config):
        return False
    return bool(
        isinstance(runtime_config.get("GOOGLE_OAUTH_CLIENT_ID"), str)
        and runtime_config.get("GOOGLE_OAUTH_CLIENT_ID").strip()
        and isinstance(runtime_config.get("GOOGLE_OAUTH_CLIENT_SECRET"), str)
        and runtime_config.get("GOOGLE_OAUTH_CLIENT_SECRET").strip()
        and runtime_config.get("MONITOR_PLAYLISTS")
    )


def get_mcp_path(runtime_config):
    """返回规范化后的 MCP 端点路径（默认 /mcp）。"""
    raw_path = runtime_config.get("MCP_PATH", "/mcp")
    if not isinstance(raw_path, str):
        return "/mcp"
    normalized = raw_path.strip()
    if not normalized or not normalized.startswith("/"):
        return "/mcp"
    normalized = normalized.rstrip("/")
    return normalized or "/mcp"


def is_mcp_oauth_enabled(runtime_config):
    """MCP 与 OAuth 开关均开启且已配置管理员口令哈希时启用内置 OAuth 2.1。"""
    if not bool(runtime_config.get("ENABLE_MCP_SERVER", False)):
        return False
    if not bool(runtime_config.get("ENABLE_MCP_OAUTH", False)):
        return False
    password_hash = runtime_config.get("MCP_OAUTH_ADMIN_PASSWORD_SHA256")
    return isinstance(password_hash, str) and bool(password_hash.strip())


def is_mcp_server_enabled(runtime_config):
    """开关开启且至少配置了静态 Bearer 令牌或内置 OAuth 2.1 时启用 MCP。"""
    if not bool(runtime_config.get("ENABLE_MCP_SERVER", False)):
        return False
    static_token = runtime_config.get("MCP_ACCESS_TOKEN")
    has_static_token = isinstance(static_token, str) and bool(static_token.strip())
    return has_static_token or is_mcp_oauth_enabled(runtime_config)


def is_cookie_login_enabled(runtime_config):
    """开关开启且已配置远程登录控制器地址时启用按需远程浏览器登录。"""
    if not bool(runtime_config.get("ENABLE_COOKIE_LOGIN", False)):
        return False
    service_url = runtime_config.get("COOKIE_LOGIN_SERVICE_URL")
    return isinstance(service_url, str) and bool(service_url.strip())


def is_cookie_health_check_enabled(runtime_config):
    """返回是否启用后台 Cookie 定时低频巡检。"""
    return bool(runtime_config.get("ENABLE_COOKIE_HEALTH_CHECK", False))


def get_cookie_health_check_interval_seconds(runtime_config):
    """返回 Cookie 定时巡检间隔（秒），默认 3 小时，最小限制 300 秒防高频请求。"""
    raw = runtime_config.get("COOKIE_HEALTH_CHECK_INTERVAL_SECONDS", 3 * 60 * 60)
    if not isinstance(raw, (int, float)) or isinstance(raw, bool) or raw <= 0:
        return 3 * 60 * 60
    return max(300, int(raw))


def get_runtime_config_dir():
    """返回运行时配置目录；未设置环境变量时沿用项目根目录。"""
    base_dir = os.path.dirname(os.path.abspath(__file__))
    configured_dir = os.environ.get(RUNTIME_CONFIG_DIR_ENV, '').strip()
    if not configured_dir:
        return base_dir
    return os.path.abspath(os.path.join(base_dir, configured_dir))


def get_ytdlp_config_path(mode='video'):
    """返回 yt-dlp 配置路径，仍优先使用配置目录内的 local 覆盖文件。"""
    default_name = 'yt-dlp.conf' if mode == 'video' else 'yta-dlp.conf'
    config_dir = get_runtime_config_dir()
    local_path = os.path.join(
        config_dir,
        default_name.replace('.conf', '.local.conf'),
    )
    if os.path.exists(local_path):
        return local_path
    return os.path.join(config_dir, default_name)


def load_config(default_config=None, config_keys=None):
    """
    加载配置文件
    
    Args:
        default_config: 默认配置，如果为None则使用DEFAULT_CONFIG
        config_keys: 需要转换为绝对路径的配置项，如果为None则使用PATH_CONFIG_KEYS
    
    Returns:
        配置字典
    """
    if default_config is None:
        default_config = DEFAULT_CONFIG.copy()
    if config_keys is None:
        config_keys = PATH_CONFIG_KEYS

    BASE_DIR = os.path.dirname(os.path.abspath(__file__))
    config_path = os.path.join(get_runtime_config_dir(), 'config.json')

    if os.path.exists(config_path):
        try:
            with open(config_path, 'r', encoding='utf-8') as f:
                user_config = json5.load(f)
            default_config.update(user_config)
        except Exception as e:
            print(f"加载配置文件失败，使用默认配置: {e}")

    for key in config_keys:
        if key in default_config:
            default_config[key] = os.path.abspath(os.path.join(BASE_DIR, default_config[key]))

    return default_config
