import base64
import hashlib
import json
import os
import sys
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as app_module
import config_util
import cookie_login_service
import youtube_cookie


def _sample_cdp_cookies():
    return [
        {
            "domain": ".youtube.com",
            "path": "/",
            "secure": True,
            "expires": 1893456000,
            "name": "LOGIN_INFO",
            "value": "AFmmF2swRQIhAI_test_login_info",
        },
        {
            "domain": ".youtube.com",
            "path": "/",
            "secure": True,
            "expires": 1893456000,
            "name": "__Secure-3PSID",
            "value": "g.a000test_3psid",
        },
        {
            "domain": ".google.com",
            "path": "/",
            "secure": True,
            "expires": 1893456000,
            "name": "SAPISID",
            "value": "test_sapisid",
        },
        {
            "domain": ".example.com",
            "path": "/",
            "secure": False,
            "expires": 1893456000,
            "name": "UNRELATED",
            "value": "should_be_filtered",
        },
    ]


def test_cdp_cookies_filter_validate_and_save(tmp_path):
    cfg = {
        "YOUTUBE_COOKIE_FILE": str(tmp_path / "youtube-cookies.txt"),
        "YOUTUBE_COOKIE_META_FILE": str(tmp_path / "youtube_cookie_meta.json"),
        "YOUTUBE_COOKIE_FAIL_LOCK_FILE": str(tmp_path / "youtube_cookie_fail.lock"),
        "TIMEZONE": "Asia/Shanghai",
    }

    # 游客态 Cookie 不应通过登录态校验
    guest_only = [
        {"domain": ".youtube.com", "path": "/", "secure": True, "expires": 0, "name": "VISITOR_INFO1_LIVE", "value": "abc"},
        {"domain": ".youtube.com", "path": "/", "secure": True, "expires": 0, "name": "YSC", "value": "xyz"},
    ]
    assert youtube_cookie.has_youtube_auth_cookies(guest_only) is False

    # 含登录态 Cookie 应通过校验并过滤掉无关域名
    cookies = _sample_cdp_cookies()
    assert youtube_cookie.has_youtube_auth_cookies(cookies) is True
    netscape = youtube_cookie.cdp_cookies_to_netscape(cookies)
    assert "example.com" not in netscape
    assert "LOGIN_INFO" in netscape
    assert "__Secure-3PSID" in netscape

    # 预先写入失效锁，验证保存新 Cookie 后自动清除失效锁
    youtube_cookie.report_cookie_failure(cfg, "Sign in to confirm you're not a bot", url="https://youtu.be/abc", notify_fn=lambda *a: None)
    assert youtube_cookie.load_cookie_failure(cfg) is not None

    meta = youtube_cookie.save_cookie_file(cfg, netscape, source="remote_login_auto")
    assert meta["cookie_count"] == 3
    assert "LOGIN_INFO" in meta["auth_cookie_names"]
    assert os.path.isfile(cfg["YOUTUBE_COOKIE_FILE"])
    assert (os.stat(cfg["YOUTUBE_COOKIE_FILE"]).st_mode & 0o777) == 0o600
    assert youtube_cookie.load_cookie_failure(cfg) is None

    # 元数据中绝不能保存 Cookie 明文值
    with open(cfg["YOUTUBE_COOKIE_META_FILE"], "r", encoding="utf-8") as handle:
        raw_meta = handle.read()
    assert "AFmmF2swRQIhAI_test_login_info" not in raw_meta
    assert "g.a000test_3psid" not in raw_meta

    status = youtube_cookie.get_cookie_status(cfg)
    assert status["exists"] is True
    assert status["healthy"] is True
    assert status["failed"] is False


def test_detect_cookie_error_and_cooldown(tmp_path):
    cfg = {
        "YOUTUBE_COOKIE_FILE": str(tmp_path / "youtube-cookies.txt"),
        "YOUTUBE_COOKIE_META_FILE": str(tmp_path / "youtube_cookie_meta.json"),
        "YOUTUBE_COOKIE_FAIL_LOCK_FILE": str(tmp_path / "youtube_cookie_fail.lock"),
        "YOUTUBE_COOKIE_ALERT_COOLDOWN_SECONDS": 3600,
        "COOKIE_LOGIN_PUBLIC_BASE_URL": "https://yter.example.com",
    }

    assert youtube_cookie.detect_cookie_error_reason(
        "[youtube] abc: Sign in to confirm you’re not a bot.",
        url="https://www.youtube.com/watch?v=abc",
    ) is not None
    assert youtube_cookie.detect_cookie_error_reason(
        "The provided YouTube account cookies are no longer valid.",
        url="https://youtu.be/abc",
    ) is not None
    # 非 YouTube 站点不误报
    assert youtube_cookie.detect_cookie_error_reason(
        "Sign in to confirm you're not a bot",
        url="https://www.bilibili.com/video/BV1xx",
    ) is None

    sent = []
    first = youtube_cookie.report_cookie_failure(
        cfg,
        reason="YouTube 触发登录人机验证",
        url="https://youtu.be/abc",
        notify_fn=lambda title, content: sent.append((title, content)),
    )
    second = youtube_cookie.report_cookie_failure(
        cfg,
        reason="YouTube 触发登录人机验证",
        url="https://youtu.be/def",
        notify_fn=lambda title, content: sent.append((title, content)),
    )
    assert first is True
    assert second is False  # 冷却期内不重复刷屏
    assert len(sent) == 1
    assert "https://yter.example.com/cookie/login" in sent[0][1]


def test_get_ytdlp_extra_cookie_args_respects_explicit_conf(tmp_path):
    cookie_file = tmp_path / "youtube-cookies.txt"
    cookie_file.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
    cfg = {"YOUTUBE_COOKIE_FILE": str(cookie_file)}

    conf_without = tmp_path / "yt-dlp.conf"
    conf_without.write_text("-f best\n# --cookies /old.txt\n", encoding="utf-8")
    assert youtube_cookie.get_ytdlp_extra_cookie_args(cfg, str(conf_without)) == [
        "--cookies",
        str(cookie_file),
    ]

    conf_with = tmp_path / "yt-dlp.local.conf"
    conf_with.write_text("-f best\n--cookies /root/custom.txt\n", encoding="utf-8")
    assert youtube_cookie.get_ytdlp_extra_cookie_args(cfg, str(conf_with)) == []


def test_cookie_login_manager_auto_capture_and_cleanup(tmp_path):
    cfg = {
        "YOUTUBE_COOKIE_FILE": str(tmp_path / "youtube-cookies.txt"),
        "YOUTUBE_COOKIE_META_FILE": str(tmp_path / "youtube_cookie_meta.json"),
        "YOUTUBE_COOKIE_FAIL_LOCK_FILE": str(tmp_path / "youtube_cookie_fail.lock"),
        "COOKIE_LOGIN_SESSION_TIMEOUT_SECONDS": 60,
        "TIMEZONE": "Asia/Shanghai",
    }

    fake_procs = []

    class FakeProc:
        def __init__(self):
            self.pid = 999999
            self.terminated = False

        def poll(self):
            return 0 if self.terminated else None

        def terminate(self):
            self.terminated = True

        def kill(self):
            self.terminated = True

        def wait(self, timeout=None):
            return 0

    spawned_dirs = []

    def fake_spawner(runtime_config, temp_dir, vnc_password):
        assert len(vnc_password) == 8
        spawned_dirs.append(temp_dir)
        p1, p2, p3 = FakeProc(), FakeProc(), FakeProc()
        fake_procs.extend([p1, p2, p3])
        return {"xvnc": p1, "websockify": p2, "chromium": p3}

    # 第 1 次轮询还在 Google 登录页，第 2 次跳转到 youtube.com/robots.txt 并带登录态 Cookie
    states = [
        (["https://accounts.google.com/v3/signin/identifier"], []),
        (["https://www.youtube.com/robots.txt"], _sample_cdp_cookies()),
        (["https://www.youtube.com/robots.txt"], _sample_cdp_cookies()),
    ]
    call_idx = {"n": 0}

    def fake_cdp(host, port):
        idx = min(call_idx["n"], len(states) - 1)
        call_idx["n"] += 1
        return states[idx]

    with patch.object(cookie_login_service, "_terminate_process_group", side_effect=lambda p, **kw: p.terminate() if p else None):
        manager = cookie_login_service.CookieLoginManager(
            config_loader=lambda: cfg,
            cdp_fetcher=fake_cdp,
            process_spawner=fake_spawner,
            poll_interval=0.05,
            settle_seconds=0.05,
        )
        start_res = manager.start_session()
        assert start_res["state"] == "running"
        assert len(start_res["vnc_password"]) == 8

        deadline = time.time() + 3.0
        while time.time() < deadline:
            st = manager.get_status()
            if st["state"] == "captured":
                break
            time.sleep(0.05)

        final_status = manager.get_status()
        assert final_status["state"] == "captured"
        assert final_status["last_capture"]["cookie_count"] == 3
        assert os.path.isfile(cfg["YOUTUBE_COOKIE_FILE"])
        assert all(p.terminated for p in fake_procs)
        assert not os.path.exists(spawned_dirs[0])


def test_app_cookie_login_routes_and_auth(tmp_path):
    pw = "secret-pass-123"
    pw_hash = hashlib.sha256(pw.encode("utf-8")).hexdigest()
    test_cfg = {
        **app_module.config,
        "YOUTUBE_COOKIE_FILE": str(tmp_path / "youtube-cookies.txt"),
        "YOUTUBE_COOKIE_META_FILE": str(tmp_path / "youtube_cookie_meta.json"),
        "YOUTUBE_COOKIE_FAIL_LOCK_FILE": str(tmp_path / "youtube_cookie_fail.lock"),
        "ENABLE_COOKIE_LOGIN": True,
        "COOKIE_LOGIN_SERVICE_URL": "http://cookie-login:5199",
        "COOKIE_LOGIN_INTERNAL_TOKEN": "internal-secret",
        "COOKIE_LOGIN_VNC_PATH": "/cookie/vnc/",
        "ENABLE_COOKIE_LOGIN_BASIC_AUTH": True,
        "COOKIE_LOGIN_AUTH_USERNAME": "admin",
        "COOKIE_LOGIN_AUTH_PASSWORD_SHA256": pw_hash,
    }
    auth_header = {
        "Authorization": "Basic " + base64.b64encode(f"admin:{pw}".encode("utf-8")).decode("ascii")
    }

    with patch.dict(app_module.config, test_cfg, clear=False):
        client = app_module.app.test_client()

        # 未认证访问 /cookie/login 必须返回 401
        resp = client.get("/cookie/login")
        assert resp.status_code == 401

        # 认证后可打开页面
        resp = client.get("/cookie/login", headers=auth_header)
        assert resp.status_code == 200
        page_html = resp.get_data(as_text=True)
        assert "站点 Cookie 远程登录" in page_html
        assert "Bilibili" in page_html

        # 非法站点返回 400
        bad_resp = client.post("/api/cookie/login/start", headers=auth_header, json={"site": "unknown"})
        assert bad_resp.status_code == 400

        # 启动会话接口正确透传内部令牌与站点并拼出带 hash password 与 subpath 的 noVNC URL
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "success": True,
            "state": "running",
            "site": "bilibili",
            "site_label": "Bilibili",
            "session_id": "abc123",
            "remaining_seconds": 300,
            "vnc_password": "Ab12Cd34",
            "cookie_status": youtube_cookie.get_cookie_status(test_cfg),
        }
        with patch.object(app_module.requests, "request", return_value=mock_resp) as mock_req:
            resp = client.post("/api/cookie/login/start", headers=auth_header, json={"site": "bilibili"})
            assert resp.status_code == 200
            data = resp.get_json()
            assert data["success"] is True
            assert "vnc_password" not in data
            assert data["vnc_url"] == "/cookie/vnc/vnc.html?autoconnect=1&resize=scale&reconnect=1&path=cookie/vnc/websockify#password=Ab12Cd34"
            assert mock_req.call_args.kwargs["headers"]["X-Cookie-Login-Token"] == "internal-secret"
            assert mock_req.call_args.kwargs["json"]["site"] == "bilibili"

        # 失效锁存在时，首页应展示警告横幅与重新登录链接
        youtube_cookie.report_cookie_failure(test_cfg, "YouTube Cookie 已失效", notify_fn=lambda *a: None)
        idx_resp = client.get("/")
        assert idx_resp.status_code == 200
        html_body = idx_resp.get_data(as_text=True)
        assert "站点 Cookie 可能已失效" in html_body
        assert "/cookie/login?site=youtube" in html_body


def test_post_login_youtube_url_detection():
    assert cookie_login_service.is_post_login_youtube_url("https://www.youtube.com/robots.txt") is True
    assert cookie_login_service.is_post_login_youtube_url("https://www.youtube.com/") is True
    assert cookie_login_service.is_post_login_youtube_url("https://accounts.google.com/v3/signin") is False
    assert cookie_login_service.is_post_login_youtube_url("https://www.youtube.com/signin?action=1") is False
    assert cookie_login_service.is_post_login_youtube_url("https://consent.youtube.com/m") is False
    assert cookie_login_service.is_post_login_url("https://www.bilibili.com/", site="bilibili") is True
    assert cookie_login_service.is_post_login_url("https://passport.bilibili.com/login", site="bilibili") is False


def _sample_bilibili_cdp_cookies():
    return [
        {
            "domain": ".bilibili.com",
            "path": "/",
            "secure": True,
            "expires": 1893456000,
            "name": "SESSDATA",
            "value": "test_sessdata_token_value",
        },
        {
            "domain": ".bilibili.com",
            "path": "/",
            "secure": False,
            "expires": 1893456000,
            "name": "bili_jct",
            "value": "test_bili_jct_value",
        },
        {
            "domain": ".bilibili.com",
            "path": "/",
            "secure": False,
            "expires": 1893456000,
            "name": "buvid3",
            "value": "test_buvid3",
        },
    ]


def test_multi_site_lossless_merge_and_bilibili_failure(tmp_path):
    cfg = {
        "YOUTUBE_COOKIE_FILE": str(tmp_path / "youtube-cookies.txt"),
        "YOUTUBE_COOKIE_META_FILE": str(tmp_path / "youtube_cookie_meta.json"),
        "YOUTUBE_COOKIE_FAIL_LOCK_FILE": str(tmp_path / "youtube_cookie_fail.lock"),
        "YOUTUBE_COOKIE_ALERT_COOLDOWN_SECONDS": 3600,
        "COOKIE_LOGIN_PUBLIC_BASE_URL": "https://yt.hicms.eu.org",
        "TIMEZONE": "Asia/Shanghai",
    }

    # B站游客态不应通过校验
    guest_bili = [{"domain": ".bilibili.com", "path": "/", "secure": False, "expires": 0, "name": "buvid3", "value": "only_guest"}]
    assert youtube_cookie.has_site_auth_cookies(guest_bili, site="bilibili") is False

    # 1. 先保存 YouTube Cookie
    yt_text = youtube_cookie.cdp_cookies_to_netscape(_sample_cdp_cookies(), site="youtube")
    youtube_cookie.save_cookie_file(cfg, yt_text, site="youtube")

    # 2. 再保存 Bilibili Cookie，必须保留原有 YouTube Cookie
    bili_text = youtube_cookie.cdp_cookies_to_netscape(_sample_bilibili_cdp_cookies(), site="bilibili")
    youtube_cookie.save_cookie_file(cfg, bili_text, site="bilibili")

    with open(cfg["YOUTUBE_COOKIE_FILE"], "r", encoding="utf-8") as handle:
        merged_raw = handle.read()
    assert "LOGIN_INFO" in merged_raw
    assert "__Secure-3PSID" in merged_raw
    assert "SESSDATA" in merged_raw
    assert "bili_jct" in merged_raw

    status = youtube_cookie.get_cookie_status(cfg)
    assert status["sites"]["youtube"]["healthy"] is True
    assert status["sites"]["bilibili"]["healthy"] is True

    # 3. 识别 Bilibili 412 风控错误并独立记录/推送告警
    site, reason = youtube_cookie.detect_cookie_error_with_site(
        "[BiliBili] BV1xx: Unable to download webpage: HTTP Error 412: Precondition Failed",
        url="https://www.bilibili.com/video/BV1xx",
    )
    assert site == "bilibili"
    assert "412" in reason

    sent = []
    assert youtube_cookie.report_cookie_failure(
        cfg, reason, url="https://www.bilibili.com/video/BV1xx", site=site,
        notify_fn=lambda title, content: sent.append((title, content)),
    ) is True
    assert "Bilibili" in sent[0][0]
    assert "https://yt.hicms.eu.org/cookie/login?site=bilibili" in sent[0][1]

    status_after_fail = youtube_cookie.get_cookie_status(cfg)
    assert status_after_fail["sites"]["youtube"]["healthy"] is True
    assert status_after_fail["sites"]["bilibili"]["failed"] is True
    assert status_after_fail["primary_failed_site"] == "bilibili"

    # 4. 重新保存 Bilibili Cookie 后，仅清除 Bilibili 失效锁，且 YouTube 仍在文件中
    youtube_cookie.save_cookie_file(cfg, bili_text, site="bilibili")
    status_recovered = youtube_cookie.get_cookie_status(cfg)
    assert status_recovered["failed"] is False
    assert status_recovered["sites"]["youtube"]["healthy"] is True
    assert status_recovered["sites"]["bilibili"]["healthy"] is True


def test_cookie_login_manager_bilibili_auto_capture(tmp_path):
    cfg = {
        "YOUTUBE_COOKIE_FILE": str(tmp_path / "youtube-cookies.txt"),
        "YOUTUBE_COOKIE_META_FILE": str(tmp_path / "youtube_cookie_meta.json"),
        "YOUTUBE_COOKIE_FAIL_LOCK_FILE": str(tmp_path / "youtube_cookie_fail.lock"),
        "COOKIE_LOGIN_SESSION_TIMEOUT_SECONDS": 60,
        "TIMEZONE": "Asia/Shanghai",
    }

    class FakeProc:
        def __init__(self):
            self.pid = 999998
            self.terminated = False

        def poll(self):
            return 0 if self.terminated else None

        def terminate(self):
            self.terminated = True

        def kill(self):
            self.terminated = True

        def wait(self, timeout=None):
            return 0

    seen_sites = []

    def fake_spawner(runtime_config, temp_dir, vnc_password, site):
        seen_sites.append(site)
        return {"xvnc": FakeProc(), "websockify": FakeProc(), "chromium": FakeProc()}

    states = [
        (["https://passport.bilibili.com/login"], []),
        (["https://www.bilibili.com/"], _sample_bilibili_cdp_cookies()),
        (["https://www.bilibili.com/"], _sample_bilibili_cdp_cookies()),
    ]
    call_idx = {"n": 0}

    def fake_cdp(host, port):
        idx = min(call_idx["n"], len(states) - 1)
        call_idx["n"] += 1
        return states[idx]

    with patch.object(cookie_login_service, "_terminate_process_group", side_effect=lambda p, **kw: p.terminate() if p else None):
        manager = cookie_login_service.CookieLoginManager(
            config_loader=lambda: cfg,
            cdp_fetcher=fake_cdp,
            process_spawner=fake_spawner,
            poll_interval=0.05,
            settle_seconds=0.05,
        )
        res = manager.start_session(site="bilibili")
        assert res["site"] == "bilibili"
        assert seen_sites == ["bilibili"]

        deadline = time.time() + 3.0
        while time.time() < deadline:
            st = manager.get_status()
            if st["state"] == "captured":
                break
            time.sleep(0.05)

        final_st = manager.get_status()
        assert final_st["state"] == "captured"
        assert final_st["site"] == "bilibili"
        assert final_st["cookie_status"]["sites"]["bilibili"]["healthy"] is True


def test_active_cookie_health_checks_and_no_false_alarms(tmp_path):
    cfg = {
        "YOUTUBE_COOKIE_FILE": str(tmp_path / "youtube-cookies.txt"),
        "YOUTUBE_COOKIE_META_FILE": str(tmp_path / "youtube_cookie_meta.json"),
        "YOUTUBE_COOKIE_FAIL_LOCK_FILE": str(tmp_path / "youtube_cookie_fail.lock"),
        "YOUTUBE_COOKIE_ALERT_COOLDOWN_SECONDS": 3600,
        "COOKIE_LOGIN_PUBLIC_BASE_URL": "https://yt.hicms.eu.org",
        "TIMEZONE": "Asia/Shanghai",
    }

    # 先只保存 YouTube，不保存 Bilibili
    yt_text = youtube_cookie.cdp_cookies_to_netscape(_sample_cdp_cookies(), site="youtube")
    youtube_cookie.save_cookie_file(cfg, yt_text, site="youtube")

    class FakeResp:
        def __init__(self, status_code, text="", headers=None, json_data=None):
            self.status_code = status_code
            self.text = text
            self.headers = headers or {}
            self._json = json_data

        def json(self):
            if self._json is None:
                raise ValueError("not json")
            return self._json

    # 1. YouTube 正常，Bilibili 未配置应直接 skipped（不发起请求、不告警）
    called_urls = []
    sent = []

    def ok_requester(url, **kwargs):
        called_urls.append(url)
        return FakeResp(200, text='<html>ytcfg.set({"LOGGED_IN":true});</html>')

    res_ok = youtube_cookie.run_cookie_health_checks(
        cfg,
        notify_fn=lambda t, c: sent.append((t, c)),
        requester=ok_requester,
    )
    assert res_ok["youtube"]["status"] == "ok"
    assert res_ok["bilibili"]["status"] == "skipped"
    assert called_urls == ["https://www.youtube.com/account"]
    assert sent == []
    assert youtube_cookie.get_cookie_status(cfg)["sites"]["youtube"]["last_checked_at"] is not None

    # 2. 保存 Bilibili，并模拟网络超时（暂态错误绝不误报 Bark）
    bili_text = youtube_cookie.cdp_cookies_to_netscape(_sample_bilibili_cdp_cookies(), site="bilibili")
    youtube_cookie.save_cookie_file(cfg, bili_text, site="bilibili")

    def timeout_requester(url, **kwargs):
        raise TimeoutError("simulated timeout")

    res_timeout = youtube_cookie.run_cookie_health_checks(
        cfg,
        notify_fn=lambda t, c: sent.append((t, c)),
        requester=timeout_requester,
    )
    assert res_timeout["youtube"]["status"] == "inconclusive"
    assert res_timeout["bilibili"]["status"] == "inconclusive"
    assert sent == []
    assert youtube_cookie.get_cookie_status(cfg)["failed"] is False

    # 3. 模拟双站点明确失效：YouTube 302 跳转登录页、Bilibili 返回 code=-101
    def expired_requester(url, **kwargs):
        if "youtube.com" in url:
            return FakeResp(302, headers={"Location": "https://accounts.google.com/ServiceLogin?service=youtube"})
        return FakeResp(200, json_data={"code": -101, "data": {"isLogin": False}})

    res_expired = youtube_cookie.run_cookie_health_checks(
        cfg,
        notify_fn=lambda t, c: sent.append((t, c)),
        requester=expired_requester,
    )
    assert res_expired["youtube"]["status"] == "failed"
    assert res_expired["youtube"]["notified"] is True
    assert res_expired["bilibili"]["status"] == "failed"
    assert res_expired["bilibili"]["notified"] is True
    assert len(sent) == 2
    assert any("site=youtube" in body for _, body in sent)
    assert any("site=bilibili" in body for _, body in sent)

    # 4. 校验间隔配置默认值（3 小时 = 10800 秒）和最小值保护（300 秒）
    assert config_util.get_cookie_health_check_interval_seconds({}) == 10800
    assert config_util.get_cookie_health_check_interval_seconds({"COOKIE_HEALTH_CHECK_INTERVAL_SECONDS": 10}) == 300
    assert config_util.is_cookie_health_check_enabled({}) is False
    assert config_util.is_cookie_health_check_enabled({"ENABLE_COOKIE_HEALTH_CHECK": True}) is True


def test_api_cookie_check_endpoint(tmp_path):
    test_cfg = {
        **app_module.config,
        "YOUTUBE_COOKIE_FILE": str(tmp_path / "youtube-cookies.txt"),
        "YOUTUBE_COOKIE_META_FILE": str(tmp_path / "youtube_cookie_meta.json"),
        "YOUTUBE_COOKIE_FAIL_LOCK_FILE": str(tmp_path / "youtube_cookie_fail.lock"),
        "ENABLE_COOKIE_LOGIN_BASIC_AUTH": False,
        "ENABLE_OAUTH_BASIC_AUTH": False,
    }
    with patch.dict(app_module.config, test_cfg, clear=False):
        client = app_module.app.test_client()
        resp = client.post("/api/cookie/check", json={})
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["success"] is True
        assert data["results"]["youtube"]["status"] == "skipped"
        assert data["results"]["bilibili"]["status"] == "skipped"
