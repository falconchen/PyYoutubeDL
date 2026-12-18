#!venv/bin/python
from flask import Flask, request, render_template, redirect, url_for, send_from_directory, jsonify, abort, Response, stream_with_context, session
import os
import glob
import html
import time
import json
import re
import subprocess
import sys
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from urllib.parse import parse_qs, unquote, urlparse
import hashlib
import hmac
from werkzeug.utils import safe_join
from config_util import (
    get_playlist_max_items,
    get_ytdlp_config_path,
    is_cookie_login_enabled,
    load_config,
)
import pytz
from datetime import datetime
import requests
from requests.auth import HTTPBasicAuth
from log_util import setup_logger
import ai_summary_store
import mcp_oauth
import mcp_server
import task_queue
import youtube_auth
import youtube_cookie
from url_security import validate_download_url
import click
from flask.cli import with_appcontext

app = Flask(__name__, static_url_path='/static', static_folder='static')
PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))


def get_release_commit():
    """返回当前部署版本；Git 不可用时返回 unknown。"""
    release = os.environ.get('PYTUBEDL_RELEASE', '').strip()
    if release:
        return release
    try:
        return subprocess.check_output(
            ['git', 'rev-parse', 'HEAD'],
            cwd=PROJECT_DIR,
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
    except (OSError, subprocess.CalledProcessError):
        return 'unknown'

# 加载配置
config = load_config()

# 配置日志
logger = setup_logger(
    name='app',
    log_dir=config["LOG_DIR"],
    log_file='app.log',
    max_bytes=config["MAX_LOG_SIZE"],
    backup_count=config["BACKUP_COUNT"],
    timezone=config.get("TIMEZONE", "UTC")
)

# 将logger赋值给app.logger
app.logger = logger

# OAuth state 会话需要稳定密钥；未配置时生成临时密钥（多 worker 部署需在 config.json 配置）
app.secret_key = config.get("FLASK_SECRET_KEY") or os.urandom(24)
if not config.get("FLASK_SECRET_KEY"):
    app.logger.warning("FLASK_SECRET_KEY 未配置，OAuth state 会话在多 worker 部署下可能失效，请在 config.json 中设置稳定密钥。")

URLS_DIR = config["URLS_DIR"]
FILES_DIR = config["FILES_DIR"]
# 兼容历史任务中曾使用过的数字随机后缀，同时限制为安全文件名字符。
TASK_ID_PATTERN = re.compile(r'^[va][A-Za-z0-9_-]{1,127}$')
TASK_STATE_EXTENSIONS = (
    ('.ok', 'completed'),
    ('.fail', 'failed'),
    ('.downloading', 'downloading'),
    ('.txt', 'queued'),
)
DOWNLOADER_LOG_INITIAL_BYTES = 64 * 1024
DOWNLOADER_LOG_MAX_BYTES = 128 * 1024
PROGRESS_MARKER = 'PYDL_PROGRESS|'
BASIC_VIDEO_INFO_MAX_WORKERS = 2
BASIC_VIDEO_INFO_MAX_PENDING_JOBS = BASIC_VIDEO_INFO_MAX_WORKERS
BASIC_VIDEO_INFO_MAX_JOBS = 50
BASIC_VIDEO_INFO_JOB_TTL_SECONDS = 5 * 60
BASIC_VIDEO_INFO_PROCESS_TIMEOUT_SECONDS = 90
BASIC_VIDEO_INFO_EXECUTOR = ThreadPoolExecutor(
    max_workers=BASIC_VIDEO_INFO_MAX_WORKERS,
    thread_name_prefix='basic-video-info',
)
BASIC_VIDEO_INFO_JOBS = {}
BASIC_VIDEO_INFO_JOBS_LOCK = threading.Lock()
ANSI_ESCAPE_PATTERN = re.compile(r'\x1b\[[0-?]*[ -/]*[@-~]')
DEFAULT_PROGRESS_PATTERN = re.compile(
    r'\[download\]\s+(?P<percent>\d+(?:\.\d+)?)%'
    r'(?:\s+of(?:\s+~)?\s+(?P<total>.+?))?'
    r'(?:\s+at\s+(?P<speed>.+?))?'
    r'(?:\s+ETA\s+(?P<eta>\S+))?$'
)
SUBTITLE_EXTENSIONS = {'ass', 'lrc', 'srt', 'ssa', 'ttml', 'vtt'}
VIDEO_SIDECAR_SUBTITLE_FORMATS = ('vtt', 'srt', 'ass', 'ssa', 'ttml')
VIDEO_SIDECAR_LANGUAGE_PREFERENCES = ('zh-hans', 'zh-hant', 'zh', 'en')
AUDIO_EXTENSIONS = {'aac', 'flac', 'm4a', 'mp3', 'ogg', 'opus', 'wav'}
VIDEO_EXTENSIONS = {'avi', 'flv', 'mkv', 'mov', 'mp4', 'webm'}
AUDIO_MIME_TYPES = {
    'aac': 'audio/aac',
    'flac': 'audio/flac',
    'm4a': 'audio/mp4',
    'mp3': 'audio/mpeg',
    'ogg': 'audio/ogg',
    'opus': 'audio/ogg',
    'wav': 'audio/wav',
}
LYRICS_EXTENSIONS = {'lrc', 'srt', 'vtt'}
YOUTUBE_VIDEO_ID_PATTERN = re.compile(r'^[A-Za-z0-9_-]{11}$')
SUBTITLE_TIMESTAMP_PATTERN = re.compile(
    r'^(?:\d{2}:)?\d{2}:\d{2}[.,]\d{3}\s+-->\s+'
)
AI_SUMMARY_MAX_SUBTITLE_CHARS = 120000

# 保证文件夹存在
os.makedirs(URLS_DIR, exist_ok=True)
os.makedirs(FILES_DIR, exist_ok=True)
ai_summary_store.init_db(config["AI_SUMMARY_DB_PATH"])


@app.route('/healthz', methods=['GET'])
def healthz():
    """供部署和反向代理使用的轻量应用健康检查。"""
    return jsonify({'status': 'ok', 'commit': get_release_commit()})

def get_file_hash(filepath):
    """获取文件的MD5哈希值"""
    if not os.path.exists(filepath):
        return None
    with open(filepath, 'rb') as f:
        return hashlib.md5(f.read()).hexdigest()

@app.template_filter('versioned')
def versioned_static(filename):
    """生成带版本号的静态文件URL"""
    filepath = os.path.join(app.static_folder, filename)
    file_hash = get_file_hash(filepath)
    if file_hash:
        return f"{url_for('static', filename=filename)}?v={file_hash[:8]}"
    return url_for('static', filename=filename)

def extract_url(text):
    """从分享文本中提取URL

    支持的格式：
    - 直接的URL：https://example.com/video
    - 小红书分享：... http://xhslink.com/o/AxoI91g6MgD  ...
    - Bilibili分享：【视频标题】 https://b23.tv/Uxjn5Wc
    - 带口令的分享文本等

    Args:
        text (str): 包含URL的原始文本

    Returns:
        str: 提取出的URL，如果未找到返回原始文本
    """
    if not text:
        return text

    # URL正则表达式，匹配 http/https 开头的URL
    url_pattern = r'https?://[^\s\u4e00-\u9fa5\u3000-\u303f\uff00-\uffef]+'
    matches = re.findall(url_pattern, text)

    if matches:
        # 返回第一个匹配的URL，并去除末尾可能的标点符号
        return matches[0].rstrip('.,;:)]\'"。，；：）、）')

    return text


def validate_submitted_url(url):
    """校验会交给 yt-dlp 的用户输入，返回面向用户的错误说明。"""
    validation_config = config
    # 测试环境可能把所有外部域名解析到合成代理网段；worker 级校验仍
    # 使用完整配置，生产请求不会跳过 DNS 防护。
    if app.testing:
        validation_config = {
            **config,
            "DOWNLOAD_URL_RESOLVE_HOSTS": False,
        }
    reason = validate_download_url(url, validation_config)
    if reason:
        app.logger.warning("拒绝不安全下载地址: %s", reason)
        return f"该地址被安全策略拒绝：{reason}"
    return None


def validate_submitted_urls(urls):
    """校验播放列表展开后的每个地址，避免只校验列表入口。"""
    for url in urls:
        error = validate_submitted_url(url)
        if error:
            return error
    return None

def get_current_time():
    timezone = pytz.timezone(config["TIMEZONE"])
    return datetime.now(timezone)


# 播放列表解析超时（秒）。解析依赖网络与 cookies，超时后明确报错而不是静默降级。
PLAYLIST_RESOLVE_TIMEOUT_SECONDS = 60

# 频道主页下被视为内容列表的标签页；community/about/search 等不算
CHANNEL_CONTENT_TABS = {'videos', 'shorts', 'streams', 'podcasts', 'releases'}


def _is_channel_content_path(path):
    """判断 YouTube 路径是否为频道主页或内容标签页（可逐集解析的列表）。"""
    path = (path or '').lower().rstrip('/')
    segments = [segment for segment in path.split('/') if segment]
    if not segments:
        return False
    if segments[0].startswith('@'):
        # /@handle 频道主页，或 /@handle/<内容标签页>
        if len(segments) == 1:
            return True
        return segments[1] in CHANNEL_CONTENT_TABS
    # /channel/<id>、/c/<name>、/user/<name> 及其任意子路径
    return segments[0] in {'channel', 'c', 'user'}


def _pick_ytdlp_conf(mode='video'):
    """选择 yt-dlp 配置文件，优先使用 .local.conf 本机覆盖版本。"""
    return get_ytdlp_config_path(mode)


def looks_like_playlist(url):
    """判断 URL 是否疑似播放列表，命中才执行 yt-dlp 解析，避免单视频提交变慢。"""
    if not isinstance(url, str) or not url.strip():
        return False
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return False
    if not parsed.scheme or not parsed.hostname:
        return False
    host = parsed.hostname.lower().rstrip('.')
    if host in {
        'youtube.com', 'www.youtube.com', 'm.youtube.com',
        'music.youtube.com', 'youtube-nocookie.com',
    }:
        query = parse_qs(parsed.query)
        if query.get('list') and any(query['list']):
            return True
        path = parsed.path.lower()
        if (
            path.startswith('/playlist')
            or path.startswith('/playlists')
            or path.startswith('/mix')
        ):
            return True
        # 频道主页或内容标签页（/@handle/videos、/channel/UCxxx/videos 等）
        if _is_channel_content_path(path):
            return True
    return False


def resolve_playlist_urls(url, conf_path, max_items=None):
    """使用 yt-dlp flat-playlist 模式提取播放列表各条目 URL。

    Args:
        url (str): 播放列表 URL。
        conf_path (str): yt-dlp 配置文件路径（含 cookies 等）。
        max_items (int | None): 只解析前 N 个条目；None 表示不额外限制。

    Returns:
        tuple: (urls, error)。成功时 urls 为条目 URL 列表、error 为 None；
        失败时 urls 为 None、error 为错误说明。
    """
    cmd = [
        sys.executable, '-m', 'yt_dlp',
        '--config-location', conf_path,
        *youtube_cookie.get_ytdlp_extra_cookie_args(config, conf_path),
        '--flat-playlist',
    ]
    if isinstance(max_items, int) and not isinstance(max_items, bool) and max_items > 0:
        cmd.extend(['--playlist-end', str(max_items)])
    cmd.extend([
        '--print', '%(id)s|%(webpage_url)s',
        '--no-warnings',
        '--ignore-errors',
        url,
    ])
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=PLAYLIST_RESOLVE_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, f"解析播放列表失败: {exc}"

    if result.returncode != 0:
        stderr = (result.stderr or '').strip()
        detail = stderr.splitlines()[-1] if stderr else ''
        cookie_site, cookie_reason = youtube_cookie.detect_cookie_error_with_site(stderr or detail, url=url)
        if cookie_reason:
            youtube_cookie.report_cookie_failure(
                config,
                reason=cookie_reason,
                url=url,
                logger=app.logger,
                site=cookie_site,
            )
        return None, f"解析播放列表失败 (yt-dlp 退出码 {result.returncode}): {detail}"

    urls = []
    for line in result.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split('|', 1)
        if len(parts) != 2:
            continue
        entry_url = parts[1].strip()
        if entry_url and entry_url.lower() != 'na':
            urls.append(entry_url)
    return urls, None


def expand_task_urls(url, types=None):
    """将提交的 URL 展开为待下载的 URL 列表。

    疑似播放列表的 URL 会被解析成逐集 URL；普通视频 URL 原样返回。
    解析条目数取所选类型中最大的上限（视频 PLAYLIST_MAX_ITEMS、音频
    PLAYLIST_AUDIO_MAX_ITEMS），各类型的任务数由 create_tasks 再分别截取。
    解析失败时返回错误，由调用方提示用户。

    Returns:
        tuple: (urls, error)。成功时 urls 为 URL 列表、error 为 None。
    """
    if not looks_like_playlist(url):
        return [url], None

    modes = [t for t in (types or ['video']) if t in ('video', 'audio')]
    max_items = max(
        get_playlist_max_items(config, mode) for mode in (modes or ['video'])
    )

    urls, error = resolve_playlist_urls(
        url,
        _pick_ytdlp_conf('video'),
        max_items=max_items,
    )
    if error:
        return None, error

    if not urls:
        return None, "播放列表解析结果为空，请检查链接是否为公开播放列表"
    return urls[:max_items], None


def create_tasks(urls, types):
    """创建下载任务并返回任务ID列表（委托 task_queue 共享实现）。

    视频任务最多创建 PLAYLIST_MAX_ITEMS 个，音频任务最多创建
    PLAYLIST_AUDIO_MAX_ITEMS 个；同时选择时，超出较小上限的条目只创建
    剩余类型的任务。

    Args:
        urls (list): 要下载的 URL 列表（播放列表已展开为逐集 URL）。
        types (list): 下载类型列表，可以是 ['video'] 或 ['audio'] 或两者都有

    Returns:
        list: 创建的任务ID列表
    """
    limits = {
        mode: get_playlist_max_items(config, mode)
        for mode in ('video', 'audio')
    }
    task_ids = []
    for index, url in enumerate(urls):
        active_types = [t for t in types if index < limits.get(t, len(urls))]
        if active_types:
            task_ids += task_queue.create_tasks(
                [url], active_types, URLS_DIR, config["TIMEZONE"],
            )
    return task_ids


def classify_download_stage(extension, vcodec, acodec):
    """根据 yt-dlp 当前产物信息识别正在下载的媒体阶段。"""
    extension = (extension or '').strip().lower()
    vcodec = (vcodec or '').strip().lower()
    acodec = (acodec or '').strip().lower()
    empty_codecs = {'', 'na', 'none', 'null', 'unknown'}
    has_video = vcodec not in empty_codecs
    has_audio = acodec not in empty_codecs

    if extension in SUBTITLE_EXTENSIONS:
        return 'download_subtitles'
    if has_video and not has_audio:
        return 'download_video'
    if has_audio and not has_video:
        return 'download_audio'
    if has_video and has_audio:
        return 'download_media'
    if extension in AUDIO_EXTENSIONS:
        return 'download_audio'
    if extension in VIDEO_EXTENSIONS:
        return 'download_video'
    return 'downloading'


def detect_processing_stage(line):
    """从 yt-dlp 后处理日志识别合并、嵌入字幕等阶段。"""
    if '[EmbedSubtitle]' in line:
        return 'embed_subtitles'
    if '[Merger]' in line or 'Merging formats into' in line:
        return 'merge_media'
    if '[ExtractAudio]' in line:
        return 'extract_audio'
    if '[Metadata]' in line:
        return 'write_metadata'
    if any(marker in line for marker in (
        '[VideoConvertor]',
        '[VideoRemuxer]',
        '[Fixup',
        '[ThumbnailsConvertor]',
        '[MoveFiles]',
    )):
        return 'postprocessing'
    return None


def normalize_progress_value(value):
    """将 yt-dlp 的不可用占位值统一转换为空字符串。"""
    normalized = (value or '').strip()
    if normalized.upper() in {'NA', 'N/A', 'NONE', 'NULL', 'UNKNOWN'}:
        return ''
    return normalized


def valid_nonnegative_number(value):
    """返回有效的非负数；布尔值和非法数据返回 None。"""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number < 0 or not (number < float('inf')):
        return None
    return number


def select_primary_result_file(filenames, task_type):
    """从本地可用产物中选择最大的主媒体文件。"""
    extensions = AUDIO_EXTENSIONS if task_type == 'audio' else VIDEO_EXTENSIONS
    candidates = []
    for filename in filenames:
        extension = os.path.splitext(filename)[1].lower().lstrip('.')
        filepath = safe_join(FILES_DIR, filename)
        if extension not in extensions or not filepath or not os.path.isfile(filepath):
            continue
        candidates.append((os.path.getsize(filepath), filename))
    if not candidates:
        return None
    return max(candidates)[1]


def parse_task_progress(log_path):
    """从任务日志末尾提取 yt-dlp 最近一次下载进度。"""
    if not os.path.isfile(log_path):
        return {}

    try:
        with open(log_path, 'rb') as log_file:
            log_file.seek(0, os.SEEK_END)
            file_size = log_file.tell()
            log_file.seek(max(0, file_size - 128 * 1024))
            content = log_file.read().decode('utf-8', errors='replace')
    except OSError as exc:
        app.logger.warning("读取任务进度日志失败: %s (%s)", log_path, exc)
        return {}

    lines = [
        ANSI_ESCAPE_PATTERN.sub('', line).strip()
        for line in content.splitlines()
    ]
    processing_stage = None
    for line in reversed(lines):
        if processing_stage is None:
            processing_stage = detect_processing_stage(line)

        if line.startswith(PROGRESS_MARKER):
            fields = line[len(PROGRESS_MARKER):].split('|')
            if len(fields) < 6:
                continue
            status, percent_text, downloaded, total, speed, eta = fields[:6]
            percent_match = re.search(r'\d+(?:\.\d+)?', percent_text)
            progress = {
                "phase": status.strip(),
                "downloaded": normalize_progress_value(downloaded),
                "total": normalize_progress_value(total),
                "speed": normalize_progress_value(speed),
                "eta": normalize_progress_value(eta),
                "stage": processing_stage or 'downloading',
            }
            if len(fields) >= 10 and processing_stage is None:
                extension, _format_id, vcodec, acodec = fields[6:10]
                progress["stage"] = classify_download_stage(
                    extension,
                    vcodec,
                    acodec,
                )
            if percent_match:
                progress["percent"] = min(100.0, float(percent_match.group()))
            return progress

        match = DEFAULT_PROGRESS_PATTERN.search(line)
        if match:
            progress = {
                "phase": "downloading",
                "percent": min(100.0, float(match.group('percent'))),
                "stage": processing_stage or "downloading",
            }
            for key in ('total', 'speed', 'eta'):
                value = match.group(key)
                if value:
                    progress[key] = value.strip()
            return progress
    if processing_stage:
        return {
            "phase": "processing",
            "percent": 100.0,
            "stage": processing_stage,
        }
    return {}


def recover_task_files_from_logs(task):
    """从 downloader 移动日志恢复旧任务的最终产物文件名。"""
    log_pattern = os.path.join(config["LOG_DIR"], 'downloader.log*')
    log_paths = sorted(
        glob.glob(log_pattern),
        key=lambda path: os.path.getmtime(path),
        reverse=True,
    )
    recovered_files = []
    files_root = os.path.realpath(FILES_DIR)

    for log_path in log_paths:
        try:
            with open(log_path, 'rb') as log_file:
                log_file.seek(0, os.SEEK_END)
                file_size = log_file.tell()
                log_file.seek(max(0, file_size - 2 * 1024 * 1024))
                content = log_file.read().decode('utf-8', errors='replace')
        except OSError:
            continue

        for line in reversed(content.splitlines()):
            if task not in line or '已移动文件:' not in line or ' -> ' not in line:
                continue
            destination = line.rsplit(' -> ', 1)[1].strip()
            destination_realpath = os.path.realpath(destination)
            try:
                inside_files_dir = (
                    os.path.commonpath([files_root, destination_realpath])
                    == files_root
                )
            except ValueError:
                inside_files_dir = False
            if not inside_files_dir or not os.path.isfile(destination_realpath):
                continue
            filename = os.path.basename(destination_realpath)
            if filename not in recovered_files:
                recovered_files.append(filename)
    return recovered_files


def get_task_info(task):
    """读取单个任务的生命周期状态与最近下载进度。"""
    if not isinstance(task, str) or not TASK_ID_PATTERN.fullmatch(task):
        return {"task": task, "exists": False, "msg": "Invalid task id"}

    task_path = None
    state = None
    for extension, candidate_state in TASK_STATE_EXTENSIONS:
        candidate_path = os.path.join(URLS_DIR, f"{task}{extension}")
        if os.path.isfile(candidate_path):
            task_path = candidate_path
            state = candidate_state
            break

    if not task_path:
        return {
            "task": task,
            "exists": False,
            "state": "missing",
            "msg": "Task file not found",
        }

    try:
        with open(task_path, 'r') as task_file:
            url = task_file.read().strip()
    except OSError as exc:
        return {
            "task": task,
            "exists": False,
            "state": "missing",
            "msg": f"Read error: {exc}",
        }

    timestamp = task[1:15]
    try:
        task_time = time.strptime(timestamp, '%Y%m%d%H%M%S')
        time_fmt = time.strftime('%Y-%m-%d %H:%M:%S', task_time)
    except ValueError:
        time_fmt = timestamp

    task_type = 'video' if task[0] == 'v' else 'audio'
    if state == 'completed':
        progress = {
            "percent": 100.0,
            "phase": "finished",
            "stage": "completed",
        }
    else:
        progress = parse_task_progress(
            os.path.join(config["LOG_DIR"], f"{task}.log")
        )
    if state == 'queued':
        progress = {
            "percent": 0.0,
            "phase": "queued",
            "stage": "queued",
        }
    elif state == 'failed':
        progress["stage"] = "failed"
    elif not progress:
        progress = {
            "percent": 0.0,
            "phase": "starting" if state == 'downloading' else state,
            "stage": "starting" if state == 'downloading' else state,
        }

    task_info = {
        "task": task,
        "exists": True,
        "type": task_type,
        "timestamp": task[1:],
        "time": time_fmt,
        "url": url,
        "state": state,
        "progress": progress,
    }

    # 预览信息必须保持轻量，不能为了封面或标题再次调用 yt-dlp。
    # YouTube 单视频的缩略图地址可以从 URL 直接推导，标题等元数据由前端
    # 另行异步获取；这样任务状态不会被慢速元数据请求阻塞。
    youtube_video_id = extract_youtube_video_id(url)
    task_info["source_url"] = url
    task_info["thumbnail"] = (
        f"https://i.ytimg.com/vi/{youtube_video_id}/hqdefault.jpg"
        if youtube_video_id
        else None
    )
    task_info["metadata_state"] = "preview" if youtube_video_id else "pending"

    if state == 'completed':
        result_path = os.path.join(URLS_DIR, f"{task}.result.json")
        try:
            with open(result_path, 'r') as result_file:
                result_data = json.load(result_file)
        except (OSError, json.JSONDecodeError):
            result_data = {}

        result_files = result_data.get("files", [])
        if not result_files:
            result_files = recover_task_files_from_logs(task)

        available_files = []
        for filename in result_files:
            if not isinstance(filename, str):
                continue
            filepath = safe_join(FILES_DIR, filename)
            if filepath and os.path.isfile(filepath):
                available_files.append(filename)

        task_info["files"] = available_files
        summary = result_data.get("summary", {})
        if not isinstance(summary, dict):
            summary = {}

        final_size_bytes = valid_nonnegative_number(
            summary.get("final_size_bytes")
        )
        elapsed_seconds = valid_nonnegative_number(
            summary.get("elapsed_seconds")
        )
        average_speed = valid_nonnegative_number(
            summary.get("average_speed_bytes_per_second")
        )

        primary_filename = summary.get("primary_file")
        if not isinstance(primary_filename, str):
            primary_filename = None
        if final_size_bytes is None:
            primary_filename = select_primary_result_file(
                available_files,
                task_type,
            )
            if primary_filename:
                primary_path = safe_join(FILES_DIR, primary_filename)
                final_size_bytes = os.path.getsize(primary_path)

        if final_size_bytes is not None:
            progress["final_size_bytes"] = final_size_bytes
        if elapsed_seconds is not None:
            progress["elapsed_seconds"] = elapsed_seconds
        if average_speed is not None:
            progress["average_speed_bytes_per_second"] = average_speed

        playable_extensions = AUDIO_EXTENSIONS if task_type == 'audio' else {'mp4'}
        player_filename = next(
            (
                filename for filename in available_files
                if os.path.splitext(filename)[1].lower().lstrip('.')
                in playable_extensions
            ),
            None,
        )
        if player_filename:
            task_info["player_url"] = url_for(
                'audio_player' if task_type == 'audio' else 'player',
                file=player_filename,
            )
            task_info["download_url"] = url_for(
                'download_file',
                filename=player_filename,
            )

    return task_info


SUBTITLE_LANGUAGE_ALIASES = {
    "chi": "zh",
    "zho": "zh",
    "eng": "en",
    "jpn": "ja",
    "kor": "ko",
}

SUBTITLE_LANGUAGE_LABELS = {
    "zh": "中文",
    "en": "English",
    "ja": "日本語",
    "ko": "한국어",
}

CHINESE_SUBTITLE_VARIANTS = (
    ("zh-Hans", "简体中文"),
    ("zh-Hant", "繁体中文"),
)


def normalize_subtitle_language(language):
    """将 ffprobe 返回的语言代码转换为浏览器常用的 BCP 47 代码。"""
    normalized = (language or "und").strip().lower()
    return SUBTITLE_LANGUAGE_ALIASES.get(normalized, normalized)


def _canonical_subtitle_language(language):
    normalized = normalize_subtitle_language(language).replace('_', '-')
    return {
        'zh-hans': 'zh-Hans',
        'zh-hant': 'zh-Hant',
    }.get(normalized, normalized)


def _subtitle_language_label(language):
    if not language or language == 'und':
        return '字幕'
    if language == 'zh-Hans':
        return '简体中文'
    if language == 'zh-Hant':
        return '繁体中文'
    return SUBTITLE_LANGUAGE_LABELS.get(language, language)


def get_sidecar_subtitles(filename):
    """查找与视频严格同 stem 的外挂字幕，并按语言和格式去重排序。"""
    video_stem, video_extension = os.path.splitext(filename)
    if video_extension.lower() != '.mp4':
        return []
    try:
        directory_entries = os.listdir(FILES_DIR)
    except OSError as exc:
        app.logger.warning("读取外挂字幕目录失败: %s (%s)", FILES_DIR, exc)
        return []

    candidates = []
    for candidate in directory_entries:
        candidate_stem, extension = os.path.splitext(candidate)
        extension = extension.lower().lstrip('.')
        if extension not in VIDEO_SIDECAR_SUBTITLE_FORMATS:
            continue
        if candidate_stem == video_stem:
            language_suffix = ''
        elif candidate_stem.startswith(f'{video_stem}.'):
            language_suffix = candidate_stem[len(video_stem) + 1:]
            if not language_suffix:
                continue
        else:
            continue
        candidate_path = safe_join(FILES_DIR, candidate)
        if not candidate_path or not os.path.isfile(candidate_path):
            continue

        language = _canonical_subtitle_language(language_suffix)
        normalized_language = language.lower()
        try:
            language_rank = VIDEO_SIDECAR_LANGUAGE_PREFERENCES.index(
                normalized_language
            ) + 1
        except ValueError:
            language_rank = len(VIDEO_SIDECAR_LANGUAGE_PREFERENCES) + 1
        if not language_suffix:
            language_rank = 0
        candidates.append((
            language_rank,
            normalized_language,
            VIDEO_SIDECAR_SUBTITLE_FORMATS.index(extension),
            candidate.lower(),
            candidate,
            language,
        ))

    tracks = []
    seen_languages = set()
    for _, normalized_language, _, _, subtitle_filename, language in sorted(candidates):
        if normalized_language in seen_languages:
            continue
        seen_languages.add(normalized_language)
        tracks.append({
            'id': f'sidecar:{subtitle_filename}',
            'source_kind': 'sidecar',
            'subtitle_filename': subtitle_filename,
            'stream_index': None,
            'language': language or 'und',
            'label': _subtitle_language_label(language),
        })
    return tracks


@lru_cache(maxsize=256)
def _probe_embedded_subtitles(filepath, file_mtime_ns, file_size):
    """读取 MP4 的内嵌字幕流；文件属性参数用于自动失效缓存。"""
    del file_mtime_ns, file_size
    try:
        result = subprocess.run(
            [
                "ffprobe", "-v", "error", "-select_streams", "s",
                "-show_entries", "stream=index:stream_tags=language,title",
                "-of", "json", filepath,
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=15,
        )
        streams = json.loads(result.stdout).get("streams", [])
    except (FileNotFoundError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
        app.logger.warning("读取视频字幕流失败，已跳过字幕: %s (%s)", filepath, exc)
        return ()

    subtitles = []
    for stream in streams:
        if not isinstance(stream.get("index"), int):
            continue
        tags = stream.get("tags") or {}
        language = normalize_subtitle_language(tags.get("language"))
        base_label = tags.get("title") or SUBTITLE_LANGUAGE_LABELS.get(language, language if language != "und" else "字幕")
        subtitles.append({
            "stream_index": stream["index"],
            "language": language,
            "base_label": base_label,
        })

    # MP4 的 mov_text 通常会把 zh-Hans 和 zh-Hant 都保存成 zho。
    # yt-dlp.conf 按简体、繁体的顺序请求字幕，因此对前两个无标题的中文轨道恢复语言变体。
    generic_chinese_subtitles = [
        subtitle for subtitle in subtitles
        if subtitle["language"] == "zh" and subtitle["base_label"] == "中文"
    ]
    if len(generic_chinese_subtitles) >= 2:
        for subtitle, (language, label) in zip(
            generic_chinese_subtitles,
            CHINESE_SUBTITLE_VARIANTS,
        ):
            subtitle["language"] = language
            subtitle["base_label"] = label

    totals = {}
    for subtitle in subtitles:
        totals[subtitle["base_label"]] = totals.get(subtitle["base_label"], 0) + 1

    seen = {}
    for subtitle in subtitles:
        base_label = subtitle.pop("base_label")
        seen[base_label] = seen.get(base_label, 0) + 1
        subtitle["label"] = (
            f"{base_label} {seen[base_label]}"
            if totals[base_label] > 1
            else base_label
        )
    return tuple(subtitles)


def get_embedded_subtitles(filename):
    filepath = safe_join(FILES_DIR, filename)
    if not filepath or not os.path.isfile(filepath):
        return []
    stat = os.stat(filepath)
    return [dict(subtitle) for subtitle in _probe_embedded_subtitles(
        filepath,
        stat.st_mtime_ns,
        stat.st_size,
    )]


def get_video_subtitle_tracks(filename):
    """外挂字幕优先；没有外挂字幕时返回规范化的内嵌字幕轨道。"""
    sidecar_tracks = get_sidecar_subtitles(filename)
    if sidecar_tracks:
        return sidecar_tracks
    tracks = get_embedded_subtitles(filename)
    for track in tracks:
        track.setdefault('id', f"embedded:{track.get('stream_index')}")
        track.setdefault('source_kind', 'embedded')
        track.setdefault('subtitle_filename', '')
    return tracks


def extract_subtitle_text(filepath, stream_index):
    """把指定内嵌字幕流转换为适合发送给 AI 的纯文本。"""
    try:
        result = subprocess.run(
            [
                "ffmpeg", "-v", "error", "-i", filepath,
                "-map", f"0:{stream_index}", "-f", "webvtt", "pipe:1",
            ],
            check=True,
            capture_output=True,
            timeout=30,
        )
    except FileNotFoundError as exc:
        raise RuntimeError("找不到 ffmpeg，无法读取视频字幕") from exc
    except (subprocess.SubprocessError, OSError) as exc:
        raise RuntimeError("读取视频字幕失败") from exc

    return subtitle_webvtt_to_text(result.stdout)


def subtitle_webvtt_to_text(subtitle):
    """清理 WebVTT 字节或文本，返回适合发送给 AI 的纯文本。"""
    if isinstance(subtitle, bytes):
        subtitle = subtitle.decode("utf-8", errors="replace")
    text_lines = []
    previous_line = None
    skip_note = False
    for raw_line in subtitle.splitlines():
        line = raw_line.strip()
        if not line:
            skip_note = False
            continue
        if line == "WEBVTT" or line.startswith(("STYLE", "REGION")):
            continue
        if line.startswith("NOTE"):
            skip_note = True
            continue
        if skip_note or SUBTITLE_TIMESTAMP_PATTERN.match(line) or line.isdigit():
            continue
        line = html.unescape(re.sub(r"<[^>]+>", "", line)).strip()
        if line and line != previous_line:
            text_lines.append(line)
            previous_line = line

    subtitle_text = "\n".join(text_lines)
    if len(subtitle_text) > AI_SUMMARY_MAX_SUBTITLE_CHARS:
        subtitle_text = subtitle_text[:AI_SUMMARY_MAX_SUBTITLE_CHARS]
        subtitle_text += "\n（字幕内容过长，已截断）"
    return subtitle_text


def convert_sidecar_subtitle_to_webvtt(filepath):
    """使用 ffmpeg 将外挂字幕统一转换为 WebVTT。"""
    try:
        result = subprocess.run(
            ["ffmpeg", "-v", "error", "-i", filepath, "-f", "webvtt", "pipe:1"],
            check=True,
            capture_output=True,
            timeout=30,
        )
    except FileNotFoundError as exc:
        raise RuntimeError("找不到 ffmpeg，无法读取外挂字幕") from exc
    except (subprocess.SubprocessError, OSError) as exc:
        raise RuntimeError("读取外挂字幕失败") from exc
    return result.stdout


def extract_sidecar_subtitle_text(filepath):
    return subtitle_webvtt_to_text(convert_sidecar_subtitle_to_webvtt(filepath))


def request_ai_summary(filename, subtitle_label, subtitle_text, on_delta=None):
    """流式调用 chat/completions 兼容接口并返回完整总结文本。"""
    api_base_url = str(config.get("AI_API_BASE_URL") or "").strip()
    api_model = str(config.get("AI_API_MODEL") or "").strip()
    api_token = str(config.get("AI_API_TOKEN") or "").strip()
    if not api_base_url or not api_model or not api_token:
        raise RuntimeError("AI 总结尚未完成配置")

    response = requests.post(
        api_base_url,
        headers={
            "Authorization": f"Bearer {api_token}",
            "Content-Type": "application/json",
        },
        json={
            "model": api_model,
            "stream": True,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "你是一名严谨的视频内容总结助手。仅根据提供的字幕总结，"
                        "不要补充字幕中没有的信息。使用简体中文输出，先给出简短概述，"
                        "再列出关键要点；字幕信息不足或含糊时明确说明。"
                    ),
                },
                {
                    "role": "user",
                    "content": (
                        f"视频文件名：{filename}\n"
                        f"字幕：{subtitle_label}\n\n"
                        f"字幕内容：\n{subtitle_text}"
                    ),
                },
            ],
        },
        timeout=(15, 120),
        stream=True,
    )
    response.raise_for_status()
    content_type = response.headers.get('Content-Type', '')
    chunks = []
    if 'text/event-stream' not in content_type.lower():
        try:
            content = response.json()["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise RuntimeError("AI 接口返回了无法识别的数据") from exc
        if isinstance(content, str):
            chunks.append(content)
            if on_delta:
                on_delta(content)
    else:
        for raw_line in response.iter_lines(decode_unicode=False):
            if isinstance(raw_line, bytes):
                raw_line = raw_line.decode('utf-8', errors='replace')
            line = (raw_line or '').strip()
            if not line.startswith('data:'):
                continue
            data = line[5:].strip()
            if data == '[DONE]':
                break
            try:
                event = json.loads(data)
                delta = event['choices'][0].get('delta', {}).get('content')
            except (ValueError, KeyError, IndexError, TypeError):
                continue
            if isinstance(delta, str) and delta:
                chunks.append(delta)
                if on_delta:
                    on_delta(''.join(chunks))
    content = ai_summary_store.repair_utf8_mojibake(''.join(chunks)).strip()
    if not content:
        raise RuntimeError("AI 接口未返回总结内容")
    content += f"\n\n---\n\n模型：{html.escape(api_model)}"
    if on_delta:
        on_delta(content)
    return content


def ai_summary_is_configured():
    return all(
        isinstance(config.get(key), str) and config.get(key).strip()
        for key in ("AI_API_BASE_URL", "AI_API_MODEL", "AI_API_TOKEN")
    )


def ai_summary_access_is_configured():
    return bool(str(config.get("AI_SUMMARY_ACCESS_TOKEN") or "").strip())


def ai_summary_api_response(payload, status=200):
    response = jsonify(payload)
    response.status_code = status
    response.headers['Cache-Control'] = 'no-store, private'
    if status == 202:
        response.headers['Retry-After'] = '2'
    return response


def ai_summary_job_payload(job, legacy=False):
    if job['status'] == 'completed' and job.get('summary'):
        summary = job['summary']
        if legacy:
            return {
                'success': True,
                'status': 'completed',
                'job_id': job['id'],
                'summary': summary['markdown'],
                'subtitle': summary['subtitle_language'] or summary['subtitle_kind'],
                'cached': bool(job.get('cache_hit')),
            }, 200
        return {
            'success': True,
            'status': 'completed',
            'job_id': job['id'],
            'cached': bool(job.get('cache_hit')),
            'summary': summary,
        }, 200
    if job['status'] == 'failed':
        error = {
            'code': job.get('error_code') or 'summary_failed',
            'message': job.get('error_message') or '生成总结失败',
            'retryable': bool(job.get('error_retryable')),
        }
        payload = {
            'success': False,
            'status': 'failed',
            'job_id': job['id'],
            'error': error,
        }
        if legacy:
            payload['message'] = error['message']
        return payload, 422
    return {
        'success': True,
        'status': job['status'],
        'job_id': job['id'],
        'cached': False,
        'partial_markdown': job.get('partial_markdown') or '',
        'stream_revision': job.get('stream_revision') or 0,
    }, 202


def ai_summary_job_stream(job_id, legacy=False):
    """将 SQLite 中的任务增量以 NDJSON 持续发送给浏览器。"""
    initial = ai_summary_store.get_job(config['AI_SUMMARY_DB_PATH'], job_id)
    if not initial:
        return ai_summary_api_response({'success': False, 'message': 'AI 总结任务不存在'}, 404)

    @stream_with_context
    def generate():
        last_marker = None
        last_keepalive = time.monotonic()
        while True:
            job = ai_summary_store.get_job(config['AI_SUMMARY_DB_PATH'], job_id)
            if not job:
                payload = {'success': False, 'status': 'missing', 'message': 'AI 总结任务不存在'}
                yield json.dumps(payload, ensure_ascii=False) + '\n'
                return
            marker = (job['status'], job.get('stream_revision') or 0, job.get('updated_at'))
            if marker != last_marker:
                payload, _ = ai_summary_job_payload(job, legacy=legacy)
                yield json.dumps(payload, ensure_ascii=False) + '\n'
                last_marker = marker
                last_keepalive = time.monotonic()
            if job['status'] in {'completed', 'failed'}:
                return
            if time.monotonic() - last_keepalive >= 15:
                yield json.dumps({'type': 'keepalive'}) + '\n'
                last_keepalive = time.monotonic()
            time.sleep(0.2)

    response = Response(generate(), content_type='application/x-ndjson; charset=utf-8')
    response.headers['Cache-Control'] = 'no-store, private'
    response.headers['X-Accel-Buffering'] = 'no'
    return response


def require_ai_summary_access():
    configured_token = str(config.get("AI_SUMMARY_ACCESS_TOKEN") or "").strip()
    if not configured_token:
        return ai_summary_api_response({
            'success': False,
            'message': 'AI 总结扩展接口尚未配置访问令牌',
        }, 503)
    request_token = request.headers.get('X-Yter-AI-Token', '')
    if not hmac.compare_digest(request_token, configured_token):
        return ai_summary_api_response({
            'success': False,
            'message': 'AI 总结访问令牌无效',
        }, 401)
    return None


def extract_youtube_video_id(source_url):
    """从常见 YouTube 地址中提取 11 位视频 ID。"""
    if not isinstance(source_url, str) or not source_url.strip():
        return None

    try:
        parsed = urlparse(source_url.strip())
    except ValueError:
        return None

    hostname = (parsed.hostname or '').lower()
    if hostname.startswith('www.'):
        hostname = hostname[4:]
    if hostname.startswith('m.'):
        hostname = hostname[2:]

    candidate = None
    if hostname == 'youtu.be':
        candidate = parsed.path.strip('/').split('/', 1)[0]
    elif hostname in {'youtube.com', 'youtube-nocookie.com'}:
        path_parts = [part for part in parsed.path.split('/') if part]
        if parsed.path.rstrip('/') == '/watch':
            candidate = parse_qs(parsed.query).get('v', [None])[0]
        elif len(path_parts) >= 2 and path_parts[0] in {
            'embed', 'live', 'shorts',
        }:
            candidate = path_parts[1]

    if candidate and YOUTUBE_VIDEO_ID_PATTERN.fullmatch(candidate):
        return candidate
    return None


def extract_youtube_video_id_from_text(text):
    """从可能包含多个链接的 metadata 文本中找到首个 YouTube 视频 ID。"""
    if not isinstance(text, str):
        return None
    urls = re.findall(
        r'https?://[^\s\u4e00-\u9fa5\u3000-\u303f\uff00-\uffef]+',
        text,
    )
    for source_url in urls:
        video_id = extract_youtube_video_id(
            source_url.rstrip('.,;:)]\'"。，；：）、）'),
        )
        if video_id:
            return video_id
    return None


def extract_media_source_url(tags):
    """从媒体 metadata 的 purl/comment 标签中提取安全的来源页面 URL。"""
    if not isinstance(tags, dict):
        return ''

    normalized_tags = {
        str(key).lower(): value
        for key, value in tags.items()
        if isinstance(value, str)
    }
    for tag_name in ('purl', 'comment'):
        text = normalized_tags.get(tag_name, '')
        urls = re.findall(
            r'https?://[^\s\u4e00-\u9fa5\u3000-\u303f\uff00-\uffef]+',
            text,
            flags=re.IGNORECASE,
        )
        for raw_url in urls:
            source_url = raw_url.rstrip('.,;:)]\'"。，；：）、）')
            try:
                parsed = urlparse(source_url)
            except ValueError:
                continue
            if parsed.scheme.lower() in {'http', 'https'} and parsed.hostname:
                return source_url
    return ''


def build_audio_cover_candidates(video_id, fallback_url):
    """生成按清晰度和可靠性排序的音频封面候选地址。"""
    candidates = []
    if video_id and YOUTUBE_VIDEO_ID_PATTERN.fullmatch(video_id):
        base_url = f"https://i.ytimg.com/vi/{video_id}"
        candidates.extend([
            f"{base_url}/maxresdefault.jpg",
            f"{base_url}/hqdefault.jpg",
        ])
    if isinstance(fallback_url, str) and fallback_url.strip():
        candidates.append(fallback_url.strip())
    return list(dict.fromkeys(candidates))


def format_media_metadata_date(value):
    """将 yt-dlp 常见的 YYYYMMDD 日期转换为更易读的格式。"""
    if not isinstance(value, str):
        return ''
    value = value.strip()
    if re.fullmatch(r'\d{8}', value):
        return f'{value[:4]}-{value[4:6]}-{value[6:]}'
    return value


def build_media_display_metadata(tags):
    """从 ffprobe 标签中筛选适合直接展示给用户的媒体信息。"""
    if not isinstance(tags, dict):
        tags = {}
    normalized_tags = {
        str(key).lower(): value.strip()
        for key, value in tags.items()
        if isinstance(value, str) and value.strip()
    }
    description = (
        normalized_tags.get('description')
        or normalized_tags.get('synopsis')
        or ''
    )
    return {
        'title': normalized_tags.get('title', ''),
        'artist': normalized_tags.get('artist', ''),
        'album': normalized_tags.get('album', ''),
        'date': format_media_metadata_date(normalized_tags.get('date', '')),
        'genre': normalized_tags.get('genre', ''),
        'description': description,
        'source_url': extract_media_source_url(normalized_tags),
    }


@lru_cache(maxsize=256)
def _probe_media_metadata(filepath, file_mtime_ns, file_size):
    """一次读取播放器需要的媒体标签；文件属性用于缓存自动失效。"""
    del file_mtime_ns, file_size
    try:
        result = subprocess.run(
            [
                'ffprobe', '-v', 'error',
                '-show_entries',
                'format_tags=title,artist,album,date,genre,description,synopsis,purl,comment',
                '-of', 'json', filepath,
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=15,
        )
        payload = json.loads(result.stdout)
        raw_tags = payload.get('format', {}).get('tags', {})
    except (FileNotFoundError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
        app.logger.warning("读取媒体 metadata 失败，使用默认信息: %s (%s)", filepath, exc)
        raw_tags = {}
    return build_media_display_metadata(raw_tags)


@lru_cache(maxsize=256)
def _probe_audio_metadata(filepath, file_mtime_ns, file_size):
    """读取音频 metadata；文件属性参数用于在文件变化时自动失效缓存。"""
    metadata = _probe_media_metadata(filepath, file_mtime_ns, file_size)
    source_url = metadata['source_url']
    video_id = extract_youtube_video_id(source_url)
    return metadata['title'], metadata['artist'], video_id, source_url


@lru_cache(maxsize=256)
def _probe_media_source_url(filepath, file_mtime_ns, file_size):
    """读取视频等媒体文件的来源 URL；文件属性用于缓存自动失效。"""
    return _probe_media_metadata(
        filepath,
        file_mtime_ns,
        file_size,
    )['source_url']


def get_media_source_url(filename):
    """安全读取 FILES_DIR 中媒体文件保存的来源页面 URL。"""
    filepath = safe_join(FILES_DIR, filename)
    if not filepath or not os.path.isfile(filepath):
        return ''
    try:
        stat = os.stat(filepath)
        return _probe_media_source_url(
            filepath,
            stat.st_mtime_ns,
            stat.st_size,
        )
    except OSError as exc:
        app.logger.warning("读取媒体文件属性失败，已忽略来源链接: %s (%s)", filepath, exc)
        return ''


def get_audio_metadata(filename, fallback_cover_url):
    """返回音频页面所需的标题、作者、MIME 和封面候选地址。"""
    filepath = safe_join(FILES_DIR, filename)
    extension = os.path.splitext(filename)[1].lower().lstrip('.')
    fallback_title = os.path.splitext(filename)[0]
    if (
        not filepath
        or extension not in AUDIO_EXTENSIONS
        or not os.path.isfile(filepath)
    ):
        return {
            'title': fallback_title,
            'artist': '',
            'album': '',
            'date': '',
            'genre': '',
            'description': '',
            'source_url': '',
            'mime_type': AUDIO_MIME_TYPES.get(extension, 'audio/mpeg'),
            'cover_candidates': build_audio_cover_candidates(
                None,
                fallback_cover_url,
            ),
        }

    try:
        stat = os.stat(filepath)
        title, artist, video_id, source_url = _probe_audio_metadata(
            filepath,
            stat.st_mtime_ns,
            stat.st_size,
        )
        display_metadata = _probe_media_metadata(
            filepath,
            stat.st_mtime_ns,
            stat.st_size,
        )
    except OSError as exc:
        app.logger.warning("读取音频文件属性失败，使用默认信息: %s (%s)", filepath, exc)
        title, artist, video_id, source_url = '', '', None, ''
        display_metadata = build_media_display_metadata({})

    return {
        'title': title or fallback_title,
        'artist': artist,
        'album': display_metadata['album'],
        'date': display_metadata['date'],
        'genre': display_metadata['genre'],
        'description': display_metadata['description'],
        'source_url': source_url,
        'mime_type': AUDIO_MIME_TYPES.get(extension, 'audio/mpeg'),
        'cover_candidates': build_audio_cover_candidates(
            video_id,
            fallback_cover_url,
        ),
    }


def get_video_metadata(filename):
    """返回视频播放器需要的标题、展示信息、来源链接和封面候选。"""
    filepath = safe_join(FILES_DIR, filename)
    fallback_title = filename
    metadata = build_media_display_metadata({})
    if filepath and os.path.isfile(filepath):
        try:
            stat = os.stat(filepath)
            metadata = dict(_probe_media_metadata(
                filepath,
                stat.st_mtime_ns,
                stat.st_size,
            ))
        except OSError as exc:
            app.logger.warning("读取视频文件属性失败，使用默认信息: %s (%s)", filepath, exc)

    # 保留既有入口，方便调用方覆写或单独读取来源链接。
    source_url = get_media_source_url(filename)
    metadata['source_url'] = source_url
    metadata['title'] = metadata['title'] or fallback_title
    metadata['cover_candidates'] = build_audio_cover_candidates(
        extract_youtube_video_id(source_url),
        '',
    )
    return metadata


def find_audio_lyrics(filename, preferred_languages=None):
    """查找与音频同名的旁挂歌词，并返回浏览器可读取的信息。"""
    audio_stem = os.path.splitext(filename)[0]
    preferred_languages = preferred_languages or []
    normalized_languages = []
    for language in preferred_languages:
        if not isinstance(language, str):
            continue
        normalized = language.strip().lower().replace('_', '-')
        if not normalized:
            continue
        language_variants = [normalized]
        if normalized in {'zh-cn', 'zh-sg'}:
            language_variants.append('zh-hans')
        elif normalized in {'zh-hk', 'zh-mo', 'zh-tw'}:
            language_variants.append('zh-hant')
        language_variants.append(normalized.split('-', 1)[0])
        for variant in language_variants:
            if variant not in normalized_languages:
                normalized_languages.append(variant)

    language_order = normalized_languages + [
        'zh-hans', 'zh-cn', 'zh', 'zh-hant', 'zh-tw', 'en',
    ]
    language_order = list(dict.fromkeys(language_order))
    extension_order = {'lrc': 0, 'vtt': 1, 'srt': 2}
    candidates = []

    try:
        directory_entries = os.listdir(FILES_DIR)
    except OSError as exc:
        app.logger.warning("读取歌词目录失败: %s (%s)", FILES_DIR, exc)
        return None

    for candidate in directory_entries:
        candidate_stem, extension = os.path.splitext(candidate)
        extension = extension.lower().lstrip('.')
        if extension not in LYRICS_EXTENSIONS:
            continue
        if candidate_stem == audio_stem:
            language = ''
        elif candidate_stem.startswith(f'{audio_stem}.'):
            language = candidate_stem[len(audio_stem) + 1:]
        else:
            continue

        candidate_path = safe_join(FILES_DIR, candidate)
        if not candidate_path or not os.path.isfile(candidate_path):
            continue

        normalized_language = language.lower().replace('_', '-')
        try:
            language_rank = language_order.index(normalized_language)
        except ValueError:
            language_rank = len(language_order)
        candidates.append((
            0 if not normalized_language else 1,
            language_rank,
            extension_order[extension],
            candidate.lower(),
            candidate,
            language,
        ))

    if not candidates:
        return None

    _, _, _, _, lyrics_filename, language = min(candidates)
    extension = os.path.splitext(lyrics_filename)[1].lower().lstrip('.')
    return {
        'filename': lyrics_filename,
        'url': url_for('serve_file', filename=lyrics_filename),
        'format': extension,
        'language': language,
    }


def get_audio_sidecar_subtitles(filename):
    """返回音频所有可用于 AI 总结的同名旁挂歌词。"""
    audio_stem, extension = os.path.splitext(filename)
    if extension.lower().lstrip('.') not in AUDIO_EXTENSIONS:
        return []
    candidates = []
    try:
        directory_entries = os.listdir(FILES_DIR)
    except OSError:
        return []
    format_order = {'lrc': 0, 'vtt': 1, 'srt': 2}
    language_order = ('zh-hans', 'zh-cn', 'zh', 'zh-hant', 'zh-tw', 'en')
    for candidate in directory_entries:
        candidate_stem, candidate_extension = os.path.splitext(candidate)
        candidate_extension = candidate_extension.lower().lstrip('.')
        if candidate_extension not in LYRICS_EXTENSIONS:
            continue
        if candidate_stem == audio_stem:
            language_suffix = ''
        elif candidate_stem.startswith(f'{audio_stem}.'):
            language_suffix = candidate_stem[len(audio_stem) + 1:]
        else:
            continue
        candidate_path = safe_join(FILES_DIR, candidate)
        if not candidate_path or not os.path.isfile(candidate_path):
            continue
        language = _canonical_subtitle_language(language_suffix)
        normalized = language.lower()
        try:
            language_rank = language_order.index(normalized) + 1
        except ValueError:
            language_rank = len(language_order) + 1
        if not language_suffix:
            language_rank = 0
        candidates.append((language_rank, normalized, format_order[candidate_extension], candidate.lower(), candidate, language))
    tracks = []
    seen = set()
    for _, normalized, _, _, subtitle_filename, language in sorted(candidates):
        if normalized in seen:
            continue
        seen.add(normalized)
        tracks.append({
            'id': f'sidecar:{subtitle_filename}',
            'source_kind': 'sidecar',
            'subtitle_filename': subtitle_filename,
            'stream_index': None,
            'language': language or 'und',
            'label': _subtitle_language_label(language),
        })
    return tracks


def get_local_summary_tracks(filename):
    """返回本地视频或音频可用于 AI 总结的字幕轨道。"""
    extension = os.path.splitext(filename)[1].lower().lstrip('.')
    if extension in AUDIO_EXTENSIONS:
        sidecars = get_audio_sidecar_subtitles(filename)
        if sidecars:
            return sidecars
        tracks = get_embedded_subtitles(filename)
        for track in tracks:
            track.setdefault('id', f"embedded:{track.get('stream_index')}")
            track.setdefault('source_kind', 'embedded')
            track.setdefault('subtitle_filename', '')
        return tracks
    return get_video_subtitle_tracks(filename)


def get_player_exclude_keywords():
    exclude_keywords = config.get("PLAYER_FILENAME_EXCLUDE_KEYWORDS", [])
    if not isinstance(exclude_keywords, list):
        app.logger.warning("PLAYER_FILENAME_EXCLUDE_KEYWORDS 必须是字符串数组，已忽略无效配置")
        return []
    return [
        keyword for keyword in exclude_keywords
        if isinstance(keyword, str) and keyword
    ]

@app.route('/', methods=['GET', 'POST'])
def index():
    youtube_user = youtube_auth.load_user_profile(config)
    is_authorized = bool(youtube_user) or bool(youtube_auth.load_token(config))
    cookie_status = youtube_cookie.get_cookie_status(config)

    if request.method == 'POST':
        url = request.form.get('url')
        types = request.form.getlist('type')

        # 从分享文本中提取URL
        url = extract_url(url)

        if not url:
            return render_template(
                'index.html',
                url='',
                types=types,
                tasks=[],
                error='请输入有效的视频或播放列表链接',
                show_waline=config.get("SHOW_WALINE_ON_INDEX", False),
                youtube_user=youtube_user,
                is_authorized=is_authorized,
                cookie_status=cookie_status,
            ), 400

        # 播放列表展开为逐集 URL，再逐个创建任务
        urls, error = expand_task_urls(url, types)
        if error:
            cookie_status = youtube_cookie.get_cookie_status(config)
            return render_template(
                'index.html',
                url=url,
                types=types,
                tasks=[],
                error=error,
                show_waline=config.get("SHOW_WALINE_ON_INDEX", False),
                youtube_user=youtube_user,
                is_authorized=is_authorized,
                cookie_status=cookie_status,
            ), 400

        url_error = validate_submitted_urls(urls)
        if url_error:
            return render_template(
                'index.html',
                url=url,
                types=types,
                tasks=[],
                error=url_error,
                show_waline=config.get("SHOW_WALINE_ON_INDEX", False),
                youtube_user=youtube_user,
                is_authorized=is_authorized,
                cookie_status=cookie_status,
            ), 400

        task_ids = create_tasks(urls, types)

        # 构建重定向URL，包含所有参数
        redirect_url = url_for('index', 
                             url=url,
                             types=','.join(types),
                             tasks=','.join(task_ids))
        
        return redirect(redirect_url)

    # GET请求处理
    url = request.args.get('url', '')
    # type 是 types 的别名，兼容误传单数形式的客户端
    types_arg = request.args.get('types') or request.args.get('type') or ''
    types = types_arg.split(',') if types_arg else []
    tasks = request.args.get('tasks', '').split(',') if request.args.get('tasks') else []
    
    return render_template('index.html', 
                         url=url,
                         types=types,
                         tasks=tasks,
                         error='',
                         show_waline=config.get("SHOW_WALINE_ON_INDEX", False),
                         youtube_user=youtube_user,
                         is_authorized=is_authorized,
                         cookie_status=cookie_status)


@app.route('/about')
def about():
    return render_template('about.html')


@app.route('/terms')
def terms():
    return render_template('terms.html')


@app.route('/privacy')
def privacy():
    return render_template('privacy.html')


def _oauth_basic_auth_check():
    """/oauth/start 的 Basic Auth 校验（Python 原生实现，不依赖服务器配置）。

    仅在 ENABLE_OAUTH_BASIC_AUTH 为 true 且 OAUTH_AUTH_USERNAME 与
    OAUTH_AUTH_PASSWORD_SHA256（密码的 sha256 十六进制哈希）均配置时启用。
    默认关闭：若站点已在反向代理层（openresty/nginx 等）配置整站 Basic Auth，
    保持关闭以避免双重弹窗。未启用时放行；校验失败返回 401 响应（浏览器弹出
    认证框），通过返回 None。
    """
    if not config.get('ENABLE_OAUTH_BASIC_AUTH', False):
        return None

    username = config.get('OAUTH_AUTH_USERNAME', '')
    password_sha256 = config.get('OAUTH_AUTH_PASSWORD_SHA256', '')
    if not username or not password_sha256:
        return None

    auth = request.authorization
    if (
        auth is not None
        and hmac.compare_digest(auth.username, username)
        and hmac.compare_digest(
            hashlib.sha256(auth.password.encode('utf-8')).hexdigest(),
            password_sha256,
        )
    ):
        return None

    return Response(
        '需要认证后才能访问授权入口，请在弹窗中输入用户名与密码。',
        status=401,
        headers={'WWW-Authenticate': 'Basic realm="PyYoutubeDL OAuth"'},
    )


@app.route('/oauth/start')
def oauth_start():
    auth_error = _oauth_basic_auth_check()
    if auth_error is not None:
        return auth_error

    flow = youtube_auth.build_oauth_flow(config)
    state = hashlib.sha256(os.urandom(32)).hexdigest()
    authorization_url, state = flow.authorization_url(
        access_type='offline',
        prompt='consent',
        state=state,
    )
    session['oauth_state'] = state
    # PKCE：authorization_url 会生成 code_verifier 并放入 code_challenge，
    # 回调换取令牌时必须带上同一个 code_verifier，故一并存入会话
    session['oauth_code_verifier'] = flow.code_verifier
    return redirect(authorization_url)


@app.route('/oauth/callback')
def oauth_callback():
    error = request.args.get('error')
    if error:
        return render_template(
            'oauth_result.html',
            ok=False,
            message=f"授权被取消或失败：{error}",
        ), 400

    state = request.args.get('state')
    if not state or state != session.pop('oauth_state', None):
        return render_template(
            'oauth_result.html',
            ok=False,
            message="OAuth state 校验失败，请重新发起授权。",
        ), 400

    code = request.args.get('code')
    if not code:
        return render_template(
            'oauth_result.html',
            ok=False,
            message="缺少授权码，请重新发起授权。",
        ), 400

    # 恢复 /oauth/start 时生成的 PKCE code_verifier，否则换取令牌会报
    # invalid_grant: Missing code verifier
    flow = youtube_auth.build_oauth_flow(config)
    flow.code_verifier = session.pop('oauth_code_verifier', None)
    if not flow.code_verifier:
        return render_template(
            'oauth_result.html',
            ok=False,
            message="缺少 PKCE code_verifier（会话可能已丢失），请重新发起授权。",
        ), 400

    try:
        flow.fetch_token(code=code)
        creds = flow.credentials
    except Exception as exc:
        return render_template(
            'oauth_result.html',
            ok=False,
            message=f"换取令牌失败：{exc}",
        ), 400

    if not creds.refresh_token:
        return render_template(
            'oauth_result.html',
            ok=False,
            message="未返回 refresh_token，请重新授权并同意离线访问。",
        ), 400

    youtube_auth.save_token(config, json.loads(creds.to_json()))
    youtube_auth.clear_fail_lock(config)
    # 拉取当前用户信息（头像/名称）用于主页展示；失败不阻断授权成功
    try:
        profile = youtube_auth.fetch_user_profile(config, creds)
        if profile:
            youtube_auth.save_user_profile(config, profile)
        else:
            app.logger.warning("未获取到 YouTube 用户信息（可能没有频道）。")
    except Exception as exc:
        app.logger.warning("获取 YouTube 用户信息失败: %s", exc)
    try:
        import bark_util
        device_token = config.get("BARK_DEVICE_TOKEN")
        if device_token:
            bark_util.bark_notify(device_token, "YouTube 授权成功", "播放列表监控已就绪")
    except Exception:
        pass
    return render_template(
        'oauth_result.html',
        ok=True,
        message="YouTube 授权成功，令牌已保存，播放列表监控已就绪。",
    )

@app.route('/player')
def player():
    exclude_keywords = get_player_exclude_keywords()

    # 获取 files 目录下的所有 mp4 文件
    video_files = [
        filename for filename in os.listdir(FILES_DIR)
        if filename.endswith('.mp4')
        and not any(keyword in filename for keyword in exclude_keywords)
    ]
    
    # 根据文件的最后修改时间进行降序排序（从晚到早）
    video_files.sort(key=lambda f: os.path.getmtime(os.path.join(FILES_DIR, f)), reverse=True)

    requested_file = request.args.get('file', '')
    if requested_file in video_files:
        video_files.remove(requested_file)
        video_files.insert(0, requested_file)

    subtitle_tracks = {}
    video_metadata = {}
    for filename in video_files:
        video_metadata[filename] = get_video_metadata(filename)
        tracks = get_video_subtitle_tracks(filename)
        for track in tracks:
            if track['source_kind'] == 'sidecar':
                track["url"] = url_for(
                    "serve_sidecar_subtitle",
                    subtitle_filename=track['subtitle_filename'],
                )
            else:
                track["url"] = url_for(
                    "serve_subtitle",
                    filename=filename,
                    stream_index=track["stream_index"],
                )
        subtitle_tracks[filename] = tracks

    audio_files = [
        filename for filename in os.listdir(FILES_DIR)
        if os.path.splitext(filename)[1].lower().lstrip('.') in AUDIO_EXTENSIONS
        and not any(keyword in filename for keyword in exclude_keywords)
    ]
    audio_files.sort(key=lambda f: os.path.getmtime(os.path.join(FILES_DIR, f)), reverse=True)
    if requested_file in audio_files:
        audio_files.remove(requested_file)
        audio_files.insert(0, requested_file)
    if requested_file in video_files:
        active_media = 'video'
    elif requested_file in audio_files:
        active_media = 'audio'
    else:
        active_media = 'audio' if (
            request.args.get('tab') == 'audio' or request.path == '/audio-player'
        ) else 'video'

    fallback_cover_url = config.get(
        'AUDIO_PLAYER_FALLBACK_COVER_URL',
        url_for('static', filename='images/audio-cover-default.svg'),
    )
    if not isinstance(fallback_cover_url, str) or not fallback_cover_url.strip():
        fallback_cover_url = url_for(
            'static',
            filename='images/audio-cover-default.svg',
        )

    audio_items = []
    preferred_languages = [
        language
        for language, quality in request.accept_languages
        if quality > 0
    ]
    for filename in audio_files:
        metadata = get_audio_metadata(filename, fallback_cover_url)
        metadata.update({
            'filename': filename,
            'url': url_for('serve_file', filename=filename),
            'lyrics': find_audio_lyrics(filename, preferred_languages),
            'summary_tracks': get_local_summary_tracks(filename),
        })
        audio_items.append(metadata)

    return render_template(
        'player.html',
        video_files=video_files,
        video_metadata=video_metadata,
        subtitle_tracks=subtitle_tracks,
        browser_subtitle_languages=preferred_languages,
        active_media=active_media,
        audio_items=audio_items,
        fallback_cover_url=fallback_cover_url,
        ai_summary_configured=ai_summary_is_configured(),
        show_waline=config.get("SHOW_WALINE_ON_PLAYER", False),
    )
    
@app.route('/audio-player')
def audio_player():
    """兼容已有音频链接，在统一播放页打开音频标签。"""
    return player()


@app.route('/files/<path:filename>')
def serve_file(filename):
    decoded_filename = unquote(filename)  
    return send_from_directory(FILES_DIR, decoded_filename)


@app.route('/downloads/<path:filename>')
def download_file(filename):
    """以附件方式下载 FILES_DIR 中的媒体文件。"""
    decoded_filename = unquote(filename)
    return send_from_directory(
        FILES_DIR,
        decoded_filename,
        as_attachment=True,
    )


@app.route('/subtitles/<path:filename>/<int:stream_index>.vtt')
def serve_subtitle(filename, stream_index):
    """将 MP4 内嵌字幕流转换为浏览器可读取的 WebVTT。"""
    decoded_filename = unquote(filename)
    filepath = safe_join(FILES_DIR, decoded_filename)
    if (
        not filepath
        or os.path.splitext(filepath)[1].lower().lstrip('.') not in ({'mp4'} | AUDIO_EXTENSIONS)
        or not os.path.isfile(filepath)
    ):
        abort(404)

    valid_stream_indexes = {
        track["stream_index"] for track in get_embedded_subtitles(decoded_filename)
    }
    if stream_index not in valid_stream_indexes:
        abort(404)

    try:
        result = subprocess.run(
            [
                "ffmpeg", "-v", "error", "-i", filepath,
                "-map", f"0:{stream_index}", "-f", "webvtt", "pipe:1",
            ],
            check=True,
            capture_output=True,
            timeout=30,
        )
    except FileNotFoundError:
        app.logger.error("找不到 ffmpeg，无法转换视频字幕")
        return Response("ffmpeg is required", status=503, content_type="text/plain; charset=utf-8")
    except (subprocess.SubprocessError, OSError) as exc:
        app.logger.error("转换视频字幕失败: %s (stream=%s, error=%s)", filepath, stream_index, exc)
        return Response("subtitle conversion failed", status=500, content_type="text/plain; charset=utf-8")

    return Response(result.stdout, content_type="text/vtt; charset=utf-8")


@app.route('/subtitles/sidecar/<path:subtitle_filename>.vtt')
def serve_sidecar_subtitle(subtitle_filename):
    """将有效的同名外挂字幕转换为浏览器可读取的 WebVTT。"""
    decoded_filename = unquote(subtitle_filename)
    if decoded_filename != os.path.basename(decoded_filename):
        abort(404)
    valid = any(
        track['subtitle_filename'] == decoded_filename
        for video_filename in os.listdir(FILES_DIR)
        if video_filename.lower().endswith('.mp4')
        for track in get_sidecar_subtitles(video_filename)
    )
    filepath = safe_join(FILES_DIR, decoded_filename)
    if not valid or not filepath or not os.path.isfile(filepath):
        abort(404)
    try:
        subtitle = convert_sidecar_subtitle_to_webvtt(filepath)
    except RuntimeError as exc:
        app.logger.error("转换外挂字幕失败: %s (%s)", filepath, exc)
        return Response(
            "subtitle conversion failed",
            status=500,
            content_type="text/plain; charset=utf-8",
        )
    return Response(subtitle, content_type="text/vtt; charset=utf-8")


@app.route('/api/ai_summary', methods=['POST'])
def api_ai_summary():
    """播放器兼容接口：命中持久化总结或创建本地字幕异步任务。"""
    if not ai_summary_is_configured():
        return ai_summary_api_response({"success": False, "message": "AI 总结尚未完成配置"}, 503)

    data = request.get_json(silent=True) or {}
    job_id = data.get('job_id')
    if isinstance(job_id, str) and job_id:
        job = ai_summary_store.get_job(config['AI_SUMMARY_DB_PATH'], job_id)
        if not job:
            return ai_summary_api_response({
                'success': False,
                'message': 'AI 总结任务不存在',
            }, 404)
        payload, status = ai_summary_job_payload(job, legacy=True)
        return ai_summary_api_response(payload, status)

    filename = data.get("filename")
    stream_index = data.get("stream_index")
    subtitle_source = data.get('subtitle_source')
    subtitle_filename = data.get('subtitle_filename')
    if not isinstance(filename, str) or not filename:
        return ai_summary_api_response({"success": False, "message": "缺少视频文件名"}, 400)
    if stream_index is not None and (
        isinstance(stream_index, bool) or not isinstance(stream_index, int)
    ):
        return ai_summary_api_response({"success": False, "message": "字幕流编号无效"}, 400)

    filepath = safe_join(FILES_DIR, filename)
    if (
        not filepath
        or os.path.splitext(filepath)[1].lower().lstrip('.') not in ({'mp4'} | AUDIO_EXTENSIONS)
        or not os.path.isfile(filepath)
    ):
        return ai_summary_api_response({"success": False, "message": "媒体文件不存在"}, 404)

    tracks = get_local_summary_tracks(filename)
    sidecar_tracks = [
        track for track in tracks if track['source_kind'] == 'sidecar'
    ]
    if not tracks:
        return ai_summary_api_response({"success": False, "message": "当前媒体没有可用字幕或歌词"}, 400)
    if subtitle_source is None:
        # 兼容旧播放器：存在外挂字幕时忽略旧的内嵌流编号并使用首条外挂字幕。
        if sidecar_tracks:
            selected_track = sidecar_tracks[0]
        elif stream_index is None:
            selected_track = tracks[0]
        else:
            selected_track = next(
                (track for track in tracks if track["stream_index"] == stream_index),
                None,
            )
    elif subtitle_source == 'sidecar' and isinstance(subtitle_filename, str):
        selected_track = next(
            (
                track for track in sidecar_tracks
                if track['subtitle_filename'] == subtitle_filename
            ),
            None,
        )
    elif subtitle_source == 'embedded' and not sidecar_tracks:
        selected_track = next(
            (track for track in tracks if track["stream_index"] == stream_index),
            None,
        )
    else:
        selected_track = None
    if selected_track is None:
        return ai_summary_api_response({"success": False, "message": "所选字幕不存在"}, 400)

    profile_key = ai_summary_store.summary_profile_key(config)
    source_url = get_media_source_url(filename)
    normalized_key = None
    if source_url:
        try:
            normalized_key = ai_summary_store.normalize_source_url(source_url)
        except ValueError:
            normalized_key = None
    if normalized_key:
        summary = ai_summary_store.find_summary_for_url(
            config['AI_SUMMARY_DB_PATH'],
            normalized_key,
            profile_key,
        )
        if summary:
            return ai_summary_api_response({
                'success': True,
                'status': 'completed',
                'summary': summary['markdown'],
                'subtitle': summary['subtitle_language'] or summary['subtitle_kind'],
                'cached': True,
            })
    else:
        normalized_key = ai_summary_store.local_source_key(filepath)

    created = ai_summary_store.create_local_job(
        config['AI_SUMMARY_DB_PATH'],
        filename,
        selected_track['stream_index'],
        normalized_key,
        profile_key,
        subtitle_source=selected_track['source_kind'],
        subtitle_filename=selected_track['subtitle_filename'],
    )
    if created['summary']:
        summary = created['summary']
        return ai_summary_api_response({
            'success': True,
            'status': 'completed',
            'summary': summary['markdown'],
            'subtitle': summary['subtitle_language'] or summary['subtitle_kind'],
            'cached': True,
        })
    payload, status = ai_summary_job_payload(created['job'], legacy=True)
    return ai_summary_api_response(payload, status)


@app.route('/api/ai_summary/jobs/<job_id>/stream', methods=['GET'])
def api_ai_summary_stream(job_id):
    """播放器使用的同源流式总结接口。"""
    if not ai_summary_is_configured():
        return ai_summary_api_response({'success': False, 'message': 'AI 总结尚未完成配置'}, 503)
    return ai_summary_job_stream(job_id, legacy=True)


@app.route('/api/ai_summaries', methods=['POST'])
def api_ai_summaries():
    """Chrome 扩展按 URL 查询或创建 AI 总结任务。"""
    denied = require_ai_summary_access()
    if denied:
        return denied
    if not ai_summary_is_configured():
        return ai_summary_api_response({
            'success': False,
            'message': 'AI 总结尚未完成配置',
        }, 503)
    data = request.get_json(silent=True) or {}
    source_url = data.get('url')
    try:
        normalized_url = ai_summary_store.validate_public_url(source_url)
    except ValueError as exc:
        return ai_summary_api_response({
            'success': False,
            'message': str(exc),
        }, 400)
    created = ai_summary_store.create_url_job(
        config['AI_SUMMARY_DB_PATH'],
        source_url.strip(),
        normalized_url,
        ai_summary_store.summary_profile_key(config),
    )
    if created['summary']:
        return ai_summary_api_response({
            'success': True,
            'status': 'completed',
            'cached': True,
            'job_id': None,
            'summary': created['summary'],
        })
    payload, status = ai_summary_job_payload(created['job'])
    return ai_summary_api_response(payload, status)


@app.route('/api/ai_summaries/jobs/<job_id>', methods=['GET'])
def api_ai_summary_job(job_id):
    denied = require_ai_summary_access()
    if denied:
        return denied
    job = ai_summary_store.get_job(config['AI_SUMMARY_DB_PATH'], job_id)
    if not job:
        return ai_summary_api_response({
            'success': False,
            'message': 'AI 总结任务不存在',
        }, 404)
    payload, status = ai_summary_job_payload(job)
    return ai_summary_api_response(payload, status)


@app.route('/api/ai_summaries/jobs/<job_id>/stream', methods=['GET'])
def api_ai_summary_job_stream(job_id):
    """Chrome 扩展使用的鉴权流式总结接口。"""
    denied = require_ai_summary_access()
    if denied:
        return denied
    return ai_summary_job_stream(job_id)

@app.route('/api/add_task', methods=['POST'])
def api_add_task():
    data = request.get_json() if request.is_json else request.form
    url = data.get('url')
    # type 是 types 的别名，兼容误传单数形式的客户端
    types = data.get('types') or data.get('type')

    # 从分享文本中提取URL
    url = extract_url(url)

    if not url or not types:
        return jsonify({"success": False, "msg": "Missing required parameters: url and types"}), 400
    if not isinstance(types, list):
        # 支持表单传递的字符串类型
        types = [types]

    # 播放列表展开为逐集 URL，再逐个创建任务
    urls, error = expand_task_urls(url, types)
    if error:
        return jsonify({"success": False, "msg": error}), 400

    url_error = validate_submitted_urls(urls)
    if url_error:
        return jsonify({"success": False, "msg": url_error}), 400

    # 使用新的辅助函数创建任务
    tasks = create_tasks(urls, types)

    if len(urls) > 1:
        msg = f"播放列表已解析为 {len(urls)} 个视频，共创建 {len(tasks)} 个任务"
    else:
        msg = "Task added successfully" if len(tasks) == 1 else "Tasks added successfully"
    return jsonify({"success": True, "msg": msg, "tasks": tasks})

@app.route('/api/task_info', methods=['POST'])
def api_task_info():
    data = request.get_json() if request.is_json else request.form
    tasks = data.get('tasks')
    if not tasks:
        return jsonify({"success": False, "msg": "Missing required parameter: tasks"}), 400
    if not isinstance(tasks, list):
        tasks = [tasks]
    result = [get_task_info(task) for task in tasks]
    return jsonify({"success": True, "tasks": result})


def read_downloader_log_chunk(filepath, cursor=None, expected_file_id=None):
    """按字节游标读取 downloader.log，兼容日志截断与轮转。"""
    file_stat = os.stat(filepath)
    file_size = file_stat.st_size
    file_identity = f"{file_stat.st_dev}:{file_stat.st_ino}"
    file_id = hashlib.sha256(file_identity.encode('ascii')).hexdigest()[:16]
    reset = cursor is not None and (
        cursor > file_size
        or (expected_file_id and expected_file_id != file_id)
    )

    if cursor is None or reset:
        start = max(0, file_size - DOWNLOADER_LOG_INITIAL_BYTES)
    else:
        start = cursor

    with open(filepath, 'rb') as log_file:
        log_file.seek(start)
        if start > 0 and (cursor is None or reset):
            log_file.readline()

        data = log_file.read(DOWNLOADER_LOG_MAX_BYTES)
        if data and not data.endswith(b'\n') and log_file.tell() < file_size:
            data += log_file.readline(DOWNLOADER_LOG_MAX_BYTES)
        next_cursor = log_file.tell()

    return {
        "text": data.decode('utf-8', errors='replace'),
        "cursor": next_cursor,
        "reset": reset,
        "has_more": next_cursor < file_size,
        "file_id": file_id,
    }


def read_task_log_tail(filepath):
    """读取单个任务日志的末尾，避免首页日志接口暴露完整全局日志。"""
    try:
        with open(filepath, 'rb') as log_file:
            log_file.seek(0, os.SEEK_END)
            file_size = log_file.tell()
            log_file.seek(max(0, file_size - DOWNLOADER_LOG_MAX_BYTES))
            data = log_file.read()
    except OSError:
        return ''
    return data.decode('utf-8', errors='replace')


def redact_task_log_text(text):
    """隐藏日志中的项目绝对路径，保留相对目录和文件名便于排查。"""
    project_root = os.path.abspath(os.path.dirname(__file__))
    return text.replace(project_root, '📁')


@app.route('/api/task_log', methods=['POST'])
def api_task_log():
    """返回指定任务的有序日志，供首页侧栏使用。

    任务专属日志由下载器按 yt-dlp 输出顺序逐行写入。不要在这里再拼接
    ``downloader.log``：全局日志与任务日志是两份独立副本，追加会把较早
    的 ``Destination`` 等行放到最新进度之后，破坏日志顺序。
    """
    data = request.get_json() if request.is_json else request.form
    tasks = data.get('tasks')
    if not tasks:
        return jsonify({"success": False, "msg": "Missing required parameter: tasks"}), 400
    if not isinstance(tasks, list):
        tasks = [tasks]
    tasks = [task for task in tasks if isinstance(task, str) and TASK_ID_PATTERN.fullmatch(task)]
    if not tasks or len(tasks) > 20:
        return jsonify({"success": False, "msg": "Invalid task list"}), 400

    existing_tasks = [
        task for task in tasks if get_task_info(task).get('exists')
    ]
    relevant_lines = []
    seen_lines = set()

    def append_lines(text):
        text = redact_task_log_text(text)
        for line in text.splitlines():
            if line and line not in seen_lines:
                seen_lines.add(line)
                relevant_lines.append(line)

    for task in existing_tasks:
        task_log_path = os.path.join(config['LOG_DIR'], f'{task}.log')
        append_lines(read_task_log_tail(task_log_path))

    return jsonify({
        'success': True,
        'text': '\n'.join(relevant_lines),
        'tasks': tasks,
    })


@app.route('/api/downloader_log', methods=['GET'])
def api_downloader_log():
    def log_response(payload, status=200):
        response = jsonify(payload)
        response.status_code = status
        response.headers['Cache-Control'] = 'no-store, private'
        return response

    configured_token = str(config.get("EXTENSION_LOG_TOKEN", "")).strip()
    if not configured_token:
        return log_response({
            "success": False,
            "msg": "Downloader log API is disabled",
        }, 503)

    request_token = request.headers.get('X-Yter-Log-Token', '')
    if not hmac.compare_digest(request_token, configured_token):
        return log_response({
            "success": False,
            "msg": "Invalid log access token",
        }, 401)

    cursor_value = request.args.get('cursor')
    expected_file_id = request.args.get('file_id')
    cursor = None
    if cursor_value not in (None, ''):
        try:
            cursor = int(cursor_value)
        except ValueError:
            return log_response({
                "success": False,
                "msg": "Invalid cursor",
            }, 400)
        if cursor < 0:
            return log_response({
                "success": False,
                "msg": "Invalid cursor",
            }, 400)

    log_path = os.path.join(config["LOG_DIR"], 'downloader.log')
    if not os.path.isfile(log_path):
        return log_response({
            "success": True,
            "text": "",
            "cursor": 0,
            "reset": cursor not in (None, 0),
            "has_more": False,
            "file_id": None,
        })

    try:
        result = read_downloader_log_chunk(
            log_path,
            cursor,
            expected_file_id=expected_file_id,
        )
    except OSError as exc:
        app.logger.error("读取 downloader.log 失败: %s", exc)
        return log_response({
            "success": False,
            "msg": "Failed to read downloader log",
        }, 500)

    return log_response({"success": True, **result})

@app.route('/favicon.ico')
def favicon():
    return send_from_directory(os.path.join(app.static_folder, 'images'),
                             'favicon.ico', mimetype='image/vnd.microsoft.icon')

@app.route('/api/video_info', methods=['POST'])
def api_video_info():
    data = request.get_json() if request.is_json else request.form
    url = data.get('url')

    # 从分享文本中提取URL
    url = extract_url(url)

    if not url:
        return jsonify({"success": False, "msg": "Missing required parameter: url"}), 400

    url_error = validate_submitted_url(url)
    if url_error:
        return jsonify({"success": False, "msg": url_error}), 400
    
    try:
        conf_path = _pick_ytdlp_conf('video')
        cmd = [
            sys.executable, '-m', 'yt_dlp',
            '--config-location', conf_path,
            # 视频信息查询不继承下载配置中的 -t sleep 等限速等待设置。
            '--sleep-requests', '0',
            '--sleep-interval', '0',
            '--max-sleep-interval', '0',
            '--sleep-subtitles', '0',
            '--dump-single-json',
            '--no-playlist',
            '--no-warnings',
            url,
        ]

        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=True,
        )
        info = json.loads(result.stdout)
        platform = info.get('extractor_key') or info.get('extractor') or '未知平台'
        uploader = (
            info.get('uploader')
            or info.get('channel')
            or info.get('creator')
            or info.get('artist')
            or platform
        )

        video_info = {
            "success": True,
            "title": info.get('title'),
            "description": info.get('description'),
            "duration": info.get('duration'),
            "uploader": uploader,
            "platform": platform,
            "upload_date": info.get('upload_date'),
            "view_count": info.get('view_count'),
            "like_count": info.get('like_count'),
            "thumbnail": info.get('thumbnail'),
            "formats": [{
                "format_id": f.get('format_id'),
                "ext": f.get('ext'),
                "resolution": f.get('resolution'),
                "filesize": f.get('filesize'),
                "format_note": f.get('format_note'),
                "vcodec": f.get('vcodec'),
                "acodec": f.get('acodec'),
            } for f in info.get('formats', []) if f.get('vcodec') != 'none'],
            "audio_formats": [{
                "format_id": f.get('format_id'),
                "ext": f.get('ext'),
                "filesize": f.get('filesize'),
                "acodec": f.get('acodec'),
            } for f in info.get('formats', []) if f.get('vcodec') == 'none'],
        }

        return jsonify(video_info)
            
    except Exception as e:
        if isinstance(e, subprocess.CalledProcessError):
            stderr = (e.stderr or '').strip()
            stdout = (e.stdout or '').strip()
            detail = stderr or stdout or str(e)
        else:
            detail = str(e)
        return jsonify({
            "success": False,
            "msg": f"Failed to get video info: {detail}"
        }), 500


def fetch_basic_video_info(url):
    """在后台线程中调用 yt-dlp，只提取首页预览所需字段。"""
    conf_path = _pick_ytdlp_conf('video')
    cmd = [
        sys.executable, '-m', 'yt_dlp',
        '--config-location', conf_path,
        *youtube_cookie.get_ytdlp_extra_cookie_args(config, conf_path),
        '--sleep-requests', '0',
        '--sleep-interval', '0',
        '--max-sleep-interval', '0',
        '--sleep-subtitles', '0',
        '--no-progress',
        '--no-write-subs',
        '--no-write-auto-subs',
        '--no-playlist',
        '--no-warnings',
        '--print', '%(title)j\t%(uploader)j\t%(duration)j\t%(thumbnail)j',
        url,
    ]
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=True,
            timeout=BASIC_VIDEO_INFO_PROCESS_TIMEOUT_SECONDS,
        )
    except subprocess.CalledProcessError as exc:
        stderr = (exc.stderr or '').strip()
        stdout = (exc.stdout or '').strip()
        detail = stderr or stdout or str(exc)
        cookie_site, cookie_reason = youtube_cookie.detect_cookie_error_with_site(detail, url=url)
        if cookie_reason:
            youtube_cookie.report_cookie_failure(
                config,
                reason=cookie_reason,
                url=url,
                logger=app.logger,
                site=cookie_site,
            )
        raise RuntimeError(detail) from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f'yt-dlp timed out after {BASIC_VIDEO_INFO_PROCESS_TIMEOUT_SECONDS} seconds'
        ) from exc

    output_line = next(
        (line.strip() for line in reversed(result.stdout.splitlines()) if line.strip()),
        '',
    )
    values = output_line.split('\t', 3)
    if len(values) != 4:
        raise ValueError('yt-dlp returned incomplete basic video info')

    def parse_printed_value(value):
        if value in {'NA', 'N/A', 'null', 'None', ''}:
            return None
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return value

    title, uploader, duration, thumbnail = (
        parse_printed_value(value) for value in values
    )
    return {
        'title': title,
        'uploader': uploader,
        'duration': duration,
        'thumbnail': thumbnail,
    }


def cleanup_basic_video_info_jobs(now=None):
    """移除已结束且超过保留时间的预览任务。调用方必须持有任务锁。"""
    now = time.monotonic() if now is None else now
    expired_job_ids = [
        job_id
        for job_id, job in BASIC_VIDEO_INFO_JOBS.items()
        if job['future'].done()
        and now - job['created_at'] >= BASIC_VIDEO_INFO_JOB_TTL_SECONDS
    ]
    for job_id in expired_job_ids:
        BASIC_VIDEO_INFO_JOBS.pop(job_id, None)


def pending_basic_video_info_response(job_id):
    response = jsonify({
        'success': True,
        'status': 'pending',
        'job_id': job_id,
        'poll_url': url_for('api_video_info_basic_job', job_id=job_id),
    })
    response.status_code = 202
    response.headers['Retry-After'] = '1'
    response.headers['Cache-Control'] = 'no-store'
    return response


@app.route('/api/video_info_basic', methods=['POST'])
def api_video_info_basic():
    """创建轻量视频预览任务，不在请求内同步等待 yt-dlp。"""
    data = request.get_json(silent=True) if request.is_json else request.form
    url = extract_url((data or {}).get('url'))

    if not url:
        return jsonify({"success": False, "msg": "Missing required parameter: url"}), 400

    url_error = validate_submitted_url(url)
    if url_error:
        return jsonify({"success": False, "msg": url_error}), 400

    with BASIC_VIDEO_INFO_JOBS_LOCK:
        cleanup_basic_video_info_jobs()

        for job_id, job in list(BASIC_VIDEO_INFO_JOBS.items()):
            if job['url'] != url:
                continue
            if job['future'].done() and job['future'].exception() is not None:
                BASIC_VIDEO_INFO_JOBS.pop(job_id, None)
                continue
            return pending_basic_video_info_response(job_id)

        if len(BASIC_VIDEO_INFO_JOBS) >= BASIC_VIDEO_INFO_MAX_JOBS:
            completed_jobs = sorted(
                (
                    (job['created_at'], job_id)
                    for job_id, job in BASIC_VIDEO_INFO_JOBS.items()
                    if job['future'].done()
                ),
            )
            for _, completed_job_id in completed_jobs:
                BASIC_VIDEO_INFO_JOBS.pop(completed_job_id, None)
                if len(BASIC_VIDEO_INFO_JOBS) < BASIC_VIDEO_INFO_MAX_JOBS:
                    break

        if len(BASIC_VIDEO_INFO_JOBS) >= BASIC_VIDEO_INFO_MAX_JOBS:
            response = jsonify({
                'success': False,
                'msg': 'Too many pending basic video info jobs',
            })
            response.status_code = 503
            response.headers['Retry-After'] = '2'
            return response

        pending_job_count = sum(
            not job['future'].done()
            for job in BASIC_VIDEO_INFO_JOBS.values()
        )
        if pending_job_count >= BASIC_VIDEO_INFO_MAX_PENDING_JOBS:
            response = jsonify({
                'success': False,
                'msg': 'Basic video info workers are busy',
            })
            response.status_code = 503
            response.headers['Retry-After'] = '2'
            return response

        job_id = uuid.uuid4().hex
        BASIC_VIDEO_INFO_JOBS[job_id] = {
            'url': url,
            'created_at': time.monotonic(),
            'future': BASIC_VIDEO_INFO_EXECUTOR.submit(fetch_basic_video_info, url),
        }

    return pending_basic_video_info_response(job_id)


@app.route('/api/video_info_basic/jobs/<job_id>', methods=['GET'])
def api_video_info_basic_job(job_id):
    """查询轻量视频预览任务。"""
    with BASIC_VIDEO_INFO_JOBS_LOCK:
        cleanup_basic_video_info_jobs()
        job = BASIC_VIDEO_INFO_JOBS.get(job_id)

    if job is None:
        return jsonify({
            'success': False,
            'status': 'missing',
            'msg': 'Basic video info job not found',
        }), 404

    future = job['future']
    if not future.done():
        return pending_basic_video_info_response(job_id)

    try:
        video_info = future.result()
    except Exception as exc:
        response = jsonify({
            'success': False,
            'status': 'failed',
            'msg': f'Failed to get basic video info: {exc}',
        })
        response.status_code = 500
        response.headers['Cache-Control'] = 'no-store'
        return response

    response = jsonify({
        'success': True,
        'status': 'completed',
        'job_id': job_id,
        **video_info,
    })
    response.headers['Cache-Control'] = 'no-store'
    return response

def get_youtube_cookie():
    """从API获取YouTube cookie并保存到文件"""
    try:
        ytc_config = config.get('YTC', {})
        api_url = ytc_config.get('API_URL')
        auth_username = ytc_config.get('AUTH_USERNAME')
        auth_password = ytc_config.get('AUTH_PASSWORD')
        cookie_file = ytc_config.get('COOKIE_FILE')

        if not all([api_url, auth_username, auth_password, cookie_file]):
            app.logger.error("YTC配置不完整，请检查config.json")
            return False

        # 确保cookie文件所在目录存在
        cookie_dir = os.path.dirname(cookie_file)
        if cookie_dir:
            os.makedirs(cookie_dir, exist_ok=True)

        # 使用Basic认证获取cookie
        response = requests.get(
            api_url,
            auth=HTTPBasicAuth(auth_username, auth_password),
            timeout=10
        )
        
        if response.status_code == 200:
            # 写入cookie文件
            with open(cookie_file, 'w') as f:
                f.write(response.text)
            youtube_cookie.clear_cookie_failure(config, site='youtube')
            app.logger.info(f"成功更新YouTube cookie文件: {cookie_file}")
            return True
        else:
            app.logger.error(f"获取cookie失败，状态码: {response.status_code}")
            return False
            
    except Exception as e:
        app.logger.error(f"获取YouTube cookie时发生错误: {str(e)}")
        return False

@app.cli.command("get-cookie")
@with_appcontext
def get_cookie_command():
    """获取 YouTube cookie 的命令行工具"""
    try:
        if get_youtube_cookie():
            click.echo("成功获取并更新 YouTube cookie")
        else:
            click.echo("获取 YouTube cookie 失败，请检查日志获取详细信息", err=True)
    except Exception as e:
        click.echo(f"执行过程中发生错误: {str(e)}", err=True)

@app.route('/api/get-cookie', methods=['GET', 'POST'])
def api_get_cookie():
    current_time = get_current_time()
    time_str = current_time.strftime('%Y-%m-%d %H:%M:%S')
    success = get_youtube_cookie()
    if success:
        return app.response_class(
            response=json.dumps({"success": True, "msg": "成功获取并更新 YouTube cookie", "time": time_str}, ensure_ascii=False),
            status=200,
            mimetype='application/json'
        )
    else:
        return app.response_class(
            response=json.dumps({"success": False, "msg": "获取 YouTube cookie 失败，请检查日志获取详细信息", "time": time_str}, ensure_ascii=False),
            status=500,
            mimetype='application/json'
        )


def _cookie_login_auth_check():
    """校验 /cookie/login 及控制接口的 Basic Auth。

    优先检查 ENABLE_COOKIE_LOGIN_BASIC_AUTH 与 COOKIE_LOGIN_AUTH_*；
    未单独配置凭据时可回退 OAUTH_AUTH_*。未启用应用内认证时放行（依赖反代层认证）。
    """
    if config.get('ENABLE_COOKIE_LOGIN_BASIC_AUTH', False):
        username = (
            config.get('COOKIE_LOGIN_AUTH_USERNAME')
            or config.get('OAUTH_AUTH_USERNAME')
            or ''
        )
        password_sha256 = (
            config.get('COOKIE_LOGIN_AUTH_PASSWORD_SHA256')
            or config.get('OAUTH_AUTH_PASSWORD_SHA256')
            or ''
        )
        if not username or not password_sha256:
            return None
        auth = request.authorization
        if (
            auth is not None
            and hmac.compare_digest(auth.username, username)
            and hmac.compare_digest(
                hashlib.sha256(auth.password.encode('utf-8')).hexdigest(),
                password_sha256,
            )
        ):
            return None
        return Response(
            '需要认证后才能访问 YouTube Cookie 远程登录入口，请在弹窗中输入用户名与密码。',
            status=401,
            headers={'WWW-Authenticate': 'Basic realm="PyYoutubeDL Cookie Login"'},
        )
    return _oauth_basic_auth_check()


def _build_cookie_login_vnc_url(vnc_password):
    """根据 COOKIE_LOGIN_VNC_PATH 拼装 noVNC 嵌入地址（密码放在 hash 中避免进入访问日志）。"""
    raw_base = (config.get('COOKIE_LOGIN_VNC_PATH') or '/cookie/vnc/').strip()
    if not raw_base:
        raw_base = '/cookie/vnc/'
    if not raw_base.endswith('/'):
        raw_base += '/'
    parsed = urlparse(raw_base)
    subpath = parsed.path.strip('/')
    ws_path = f'{subpath}/websockify' if subpath else 'websockify'
    return (
        f'{raw_base}vnc.html'
        f'?autoconnect=1&resize=scale&reconnect=1&path={ws_path}'
        f'#password={vnc_password}'
    )


def _call_cookie_login_service(method, path, payload=None, timeout=20):
    """调用 cookie-login sidecar 内部控制 API。"""
    if not is_cookie_login_enabled(config):
        return None, ('按需远程登录功能未启用（请在 config.json 配置 ENABLE_COOKIE_LOGIN 与 COOKIE_LOGIN_SERVICE_URL）', 503)

    base_url = str(config.get('COOKIE_LOGIN_SERVICE_URL') or '').strip().rstrip('/')
    token = str(config.get('COOKIE_LOGIN_INTERNAL_TOKEN') or '').strip()
    headers = {'Accept': 'application/json'}
    if token:
        headers['X-Cookie-Login-Token'] = token

    try:
        response = requests.request(
            method=method,
            url=f'{base_url}{path}',
            json=payload if payload is not None else None,
            headers=headers,
            timeout=timeout,
        )
    except requests.RequestException as exc:
        app.logger.error('调用 cookie-login 服务失败: %s', exc)
        return None, (f'无法连接远程登录控制器: {exc}', 502)

    try:
        data = response.json()
    except ValueError:
        return None, (f'远程登录控制器返回无效响应 (HTTP {response.status_code})', 502)

    if response.status_code >= 400:
        return None, (data.get('msg') or f'远程登录控制器返回错误 (HTTP {response.status_code})', response.status_code)
    return data, None


@app.route('/cookie/login', methods=['GET'])
def cookie_login_page():
    auth_error = _cookie_login_auth_check()
    if auth_error is not None:
        return auth_error
    status = youtube_cookie.get_cookie_status(config)
    raw_site = (request.args.get('site') or '').strip().lower()
    if raw_site in youtube_cookie.SUPPORTED_SITES:
        selected_site = raw_site
    else:
        selected_site = status.get('primary_failed_site') or youtube_cookie.DEFAULT_SITE
    return render_template(
        'cookie_login.html',
        cookie_status=status,
        selected_site=selected_site,
        login_enabled=is_cookie_login_enabled(config),
        session_timeout=config.get('COOKIE_LOGIN_SESSION_TIMEOUT_SECONDS', 300),
    )


@app.route('/api/cookie/status', methods=['GET'])
def api_cookie_status():
    response = jsonify({'success': True, **youtube_cookie.get_cookie_status(config)})
    response.headers['Cache-Control'] = 'no-store'
    return response


@app.route('/api/cookie/check', methods=['POST'])
def api_cookie_check():
    auth_error = _cookie_login_auth_check()
    if auth_error is not None:
        return auth_error
    req_data = request.get_json(silent=True) or {}
    raw_site = req_data.get('site')
    sites = None
    if raw_site:
        try:
            sites = [youtube_cookie.normalize_site(raw_site)]
        except ValueError as exc:
            return jsonify({'success': False, 'msg': str(exc)}), 400
    results = youtube_cookie.run_cookie_health_checks(config, sites=sites, logger=app.logger)
    response = jsonify({
        'success': True,
        'results': results,
        'cookie_status': youtube_cookie.get_cookie_status(config),
    })
    response.headers['Cache-Control'] = 'no-store'
    return response


@app.route('/api/cookie/login/session', methods=['GET'])
def api_cookie_login_session():
    auth_error = _cookie_login_auth_check()
    if auth_error is not None:
        return auth_error
    data, error = _call_cookie_login_service('GET', '/internal/session/status', timeout=10)
    if error is not None:
        msg, status_code = error
        return jsonify({'success': False, 'msg': msg, 'cookie_status': youtube_cookie.get_cookie_status(config)}), status_code
    response = jsonify({'success': True, **data})
    response.headers['Cache-Control'] = 'no-store'
    return response


@app.route('/api/cookie/login/start', methods=['POST'])
def api_cookie_login_start():
    auth_error = _cookie_login_auth_check()
    if auth_error is not None:
        return auth_error
    req_data = request.get_json(silent=True) or {}
    try:
        site = youtube_cookie.normalize_site(req_data.get('site') or youtube_cookie.DEFAULT_SITE)
    except ValueError as exc:
        return jsonify({'success': False, 'msg': str(exc)}), 400
    payload = {'restart': bool(req_data.get('restart')), 'site': site}
    data, error = _call_cookie_login_service('POST', '/internal/session/start', payload=payload, timeout=25)
    if error is not None:
        msg, status_code = error
        return jsonify({'success': False, 'msg': msg}), status_code
    vnc_password = data.pop('vnc_password', '')
    if vnc_password:
        data['vnc_url'] = _build_cookie_login_vnc_url(vnc_password)
    response = jsonify({'success': True, **data})
    response.headers['Cache-Control'] = 'no-store'
    return response


@app.route('/api/cookie/login/capture', methods=['POST'])
def api_cookie_login_capture():
    auth_error = _cookie_login_auth_check()
    if auth_error is not None:
        return auth_error
    data, error = _call_cookie_login_service('POST', '/internal/session/capture', payload={}, timeout=15)
    if error is not None:
        msg, status_code = error
        return jsonify({'success': False, 'msg': msg}), status_code
    response = jsonify({'success': True, **data})
    response.headers['Cache-Control'] = 'no-store'
    return response


@app.route('/api/cookie/login/stop', methods=['POST'])
def api_cookie_login_stop():
    auth_error = _cookie_login_auth_check()
    if auth_error is not None:
        return auth_error
    data, error = _call_cookie_login_service('POST', '/internal/session/stop', payload={}, timeout=15)
    if error is not None:
        msg, status_code = error
        return jsonify({'success': False, 'msg': msg}), status_code
    response = jsonify({'success': True, **data})
    response.headers['Cache-Control'] = 'no-store'
    return response


class _AppMcpBackend:
    """将 app.py 既有业务函数桥接给 mcp_server，保持运行时配置与测试 patch 动态生效。"""

    def get_config(self):
        return config

    def get_logger(self):
        return app.logger

    def get_urls_dir(self):
        return URLS_DIR

    def get_files_dir(self):
        return FILES_DIR

    def get_log_dir(self):
        return config['LOG_DIR']

    def get_video_extensions(self):
        return VIDEO_EXTENSIONS

    def get_audio_extensions(self):
        return AUDIO_EXTENSIONS

    def extract_url(self, text):
        return extract_url(text)

    def validate_submitted_url(self, url):
        return validate_submitted_url(url)

    def validate_submitted_urls(self, urls):
        return validate_submitted_urls(urls)

    def looks_like_playlist(self, url):
        return looks_like_playlist(url)

    def resolve_playlist_urls(self, url, conf_path, max_items=None):
        return resolve_playlist_urls(url, conf_path, max_items=max_items)

    def create_tasks(self, urls, types):
        return create_tasks(urls, types)

    def get_task_info(self, task_id):
        return get_task_info(task_id)

    def read_task_log_tail(self, filepath):
        return read_task_log_tail(filepath)

    def redact_task_log_text(self, text):
        return redact_task_log_text(text)

    def get_player_exclude_keywords(self):
        return get_player_exclude_keywords()

    def get_media_source_url(self, filename):
        return get_media_source_url(filename)

    def get_local_summary_tracks(self, filename):
        return get_local_summary_tracks(filename)

    def extract_sidecar_subtitle_text(self, filepath):
        return extract_sidecar_subtitle_text(filepath)

    def extract_subtitle_text(self, filepath, stream_index):
        return extract_subtitle_text(filepath, stream_index)

    def ai_summary_is_configured(self):
        return ai_summary_is_configured()

    def pick_ytdlp_conf(self, mode='video'):
        return _pick_ytdlp_conf(mode)


_mcp_oauth_bp = mcp_oauth.create_mcp_oauth_blueprint(
    get_config=lambda: config,
    is_testing=lambda: bool(app.testing),
)
_mcp_server_bp = mcp_server.create_mcp_blueprint(_AppMcpBackend())
app.register_blueprint(_mcp_oauth_bp)
app.register_blueprint(_mcp_server_bp)
app.mcp_rate_limiter = _mcp_server_bp.rate_limiter


@app.cli.command("mcp-grants")
@click.option("--all", "include_revoked", is_flag=True, help="同时显示已撤销的授权记录")
@with_appcontext
def mcp_grants_command(include_revoked):
    """列出已授权访问 MCP 的 OAuth 应用。"""
    grants = mcp_oauth.list_grants(
        config["MCP_OAUTH_DB_PATH"],
        include_revoked=include_revoked,
    )
    if not grants:
        click.echo("当前没有 MCP OAuth 授权记录。")
        return
    tz = pytz.timezone(config.get("TIMEZONE", "UTC"))
    for grant in grants:
        created = datetime.fromtimestamp(grant["created_at"], tz).strftime("%Y-%m-%d %H:%M:%S")
        last_used = datetime.fromtimestamp(grant["last_used_at"], tz).strftime("%Y-%m-%d %H:%M:%S")
        status = "已撤销" if grant.get("revoked_at") else "有效"
        domain_tag = f"（已核实: {grant['verified_domain']}）" if grant.get("verified_domain") else ""
        click.echo(
            f"{grant['id']}  [{status}]  {grant['client_name']}{domain_tag}  "
            f"回调: {grant['redirect_host']}  创建: {created}  最近使用: {last_used}"
        )


@app.cli.command("mcp-revoke")
@click.argument("grant_id", required=False)
@click.option("--all", "revoke_all", is_flag=True, help="撤销全部有效的 MCP OAuth 授权")
@with_appcontext
def mcp_revoke_command(grant_id, revoke_all):
    """撤销指定或全部 MCP OAuth 授权。"""
    db_path = config["MCP_OAUTH_DB_PATH"]
    if revoke_all:
        count = mcp_oauth.revoke_all_grants(db_path)
        click.echo(f"已撤销 {count} 条 MCP OAuth 授权。")
        return
    if not grant_id:
        click.echo("请提供 grant_id，或使用 --all 撤销全部授权。", err=True)
        sys.exit(2)
    if mcp_oauth.revoke_grant(db_path, grant_id):
        click.echo(f"已撤销授权：{grant_id}")
    else:
        click.echo(f"未找到有效授权记录：{grant_id}", err=True)
        sys.exit(1)


if __name__ == "__main__":
    # 启动时获取cookie
    # 仅当配置了 YTC 时才在启动时获取 cookie
    if config.get("YTC"):
        get_youtube_cookie()
    app.run(
        host=config.get("FLASK_HOST", "0.0.0.0"),
        port=config.get("FLASK_PORT", 5100),
        debug=config.get("FLASK_DEBUG", True)
    )
