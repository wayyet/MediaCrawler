"""Edge 登录态复用验收(§Phase 1/3/7、§12):预检与生产同一 Profile、探针为唯一判据。"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import pytest

import check_login as cl
import config
import web_topic_session as session_mod
from tools import web_topic_profile as profile
from tools.cdp_browser import CDPBrowserManager
from tools.edge_browser import EdgeBrowserManager
from tools.edge_profile import resolve_profile_spec


# ---------------------------------------------------------------------------
# Phase 1:P0 Profile 一致性(逐平台断言)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("platform", ["xhs", "dy", "ks", "bili"])
def test_precheck_and_production_resolve_same_profile(monkeypatch, tmp_path: Path, platform: str) -> None:
    monkeypatch.setattr(config, "EDGE_SESSION_MODE", "managed")
    monkeypatch.setattr(config, "EDGE_USER_DATA_DIR", str(tmp_path / "edge"))
    monkeypatch.setattr(config, "PLATFORM", platform)

    precheck_spec = resolve_profile_spec(None)          # check_login 的取法
    production_spec = resolve_profile_spec("web_topic")  # web_topic_session 的取法
    cdp_spec = CDPBrowserManager().profile_spec          # 平台 core / 预检实际启动路径
    edge_spec = EdgeBrowserManager(profile_name="web_topic").profile_spec

    paths = {
        precheck_spec.user_data_dir,
        production_spec.user_data_dir,
        cdp_spec.user_data_dir,
        edge_spec.user_data_dir,
    }
    assert len(paths) == 1, f"Profile 分裂:{paths}"
    assert {spec.profile_id for spec in (precheck_spec, production_spec, cdp_spec, edge_spec)} == {
        "edge-managed"
    }


def test_isolated_mode_still_splits_by_design(monkeypatch, tmp_path: Path) -> None:
    """回退模式下分裂是显式选择的旧行为,不再是默认。"""
    monkeypatch.setattr(config, "EDGE_SESSION_MODE", "isolated")
    monkeypatch.setattr(config, "PLATFORM", "xhs")
    monkeypatch.setattr("tools.cdp_browser._resolve_browser_data_root", lambda: str(tmp_path))
    assert resolve_profile_spec(None).user_data_dir != resolve_profile_spec("web_topic").user_data_dir


# ---------------------------------------------------------------------------
# Phase 3:预检结果带脱敏身份,且登录判定仍走平台探针
# ---------------------------------------------------------------------------
class _FakePage:
    async def add_init_script(self, *args: Any, **kwargs: Any) -> None:
        return None

    async def goto(self, url: str) -> None:
        self.url = url

    async def close(self) -> None:
        self.closed = True


class _FakeContext:
    async def new_page(self) -> _FakePage:
        return _FakePage()


class _FakeCrawler:
    def __init__(self, platform: str, state: str) -> None:
        self.platform = platform
        self.index_url = f"https://fake.example/{platform}"
        self.cookie_urls = [self.index_url]
        self.user_agent = "ua"
        self.browser_context = None
        self.context_page = None
        self.cdp_manager = None
        self.state = state

    async def _client(self, proxy: Any = None) -> Any:
        state = self.state

        class _Client:
            async def probe_login_state(self, browser_context: Any = None):
                return state, f"probe={state}"

            async def update_cookies(self, **kwargs: Any) -> None:
                return None

        return _Client()

    async def create_xhs_client(self, proxy: Any = None):
        return await self._client()

    async def create_douyin_client(self, proxy: Any = None):
        return await self._client()

    async def create_ks_client(self, proxy: Any = None):
        return await self._client()

    async def create_bilibili_client(self, proxy: Any = None):
        return await self._client()


def _run_precheck(monkeypatch, capsys, state: str, tmp_path: Path) -> dict:
    monkeypatch.setattr(config, "EDGE_SESSION_MODE", "managed")
    monkeypatch.setattr(config, "EDGE_USER_DATA_DIR", str(tmp_path / "edge"))
    monkeypatch.setattr(config, "PLATFORM", "xhs")
    crawler = _FakeCrawler("xhs", state)

    class _Factory:
        @classmethod
        def create_crawler(cls, platform: str):
            return crawler

    class _PW:
        async def start(self) -> "_PW":
            return self

        async def stop(self) -> None:
            return None

    monkeypatch.setattr("main.CrawlerFactory", _Factory)
    monkeypatch.setattr("playwright.async_api.async_playwright", lambda: _PW())

    async def fake_setup(self, playwright: Any, browser_context: Any = None, page: Any = None) -> None:
        self.crawler = crawler
        crawler.browser_context = _FakeContext()
        crawler.context_page = _FakePage()
        self.client = await crawler.create_xhs_client(None)

    monkeypatch.setattr(cl._PlatformProbe, "setup", fake_setup)
    args = type("NS", (), {"platform": "xhs", "interactive": False})()
    rc = asyncio.run(cl.run(args))
    messages = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]
    result = next(m for m in messages if m.get("type") == "result")
    result["_rc"] = rc
    return result


def test_precheck_result_carries_same_redacted_profile(monkeypatch, capsys, tmp_path: Path) -> None:
    result = _run_precheck(monkeypatch, capsys, cl.STATE_LOGGED_IN, tmp_path)

    expected = resolve_profile_spec(None)
    assert result["state"] == cl.STATE_LOGGED_IN
    assert result["profile_id"] == expected.profile_id == "edge-managed"
    assert result["session_mode"] == "managed"
    assert result["profile_path_label"]
    # 只输出脱敏标签,不泄露绝对路径
    assert str(tmp_path) not in result["profile_path_label"]
    assert result["_rc"] == 0


def test_precheck_check_error_is_fail_closed_without_qr(monkeypatch, capsys, tmp_path: Path) -> None:
    result = _run_precheck(monkeypatch, capsys, cl.STATE_CHECK_ERROR, tmp_path)
    assert result["state"] == cl.STATE_CHECK_ERROR
    assert result["login_attempted"] is False
    assert result["_rc"] == 1


def test_precheck_not_logged_in_does_not_fake_success(monkeypatch, capsys, tmp_path: Path) -> None:
    result = _run_precheck(monkeypatch, capsys, cl.STATE_NOT_LOGGED_IN, tmp_path)
    assert result["state"] == cl.STATE_NOT_LOGGED_IN
    assert result["_rc"] == 1


# ---------------------------------------------------------------------------
# §5.8 + Phase 4:探针结果回填 marker(唯一认证判据)
# ---------------------------------------------------------------------------
def _session(tmp_path: Path) -> session_mod.WebTopicSession:
    return session_mod.WebTopicSession(
        session_id="s",
        platform_chain=("xhs", "dy"),
        cdp_port=9333,
        headless=False,
        save_root=str(tmp_path),
        parent_pid=0,
    )


@pytest.mark.parametrize(
    ("probe_state", "expected"),
    [
        ("LOGGED_IN", profile.AUTH_VERIFIED),
        ("NOT_LOGGED_IN", profile.AUTH_REQUIRED),
        ("CHECK_ERROR", profile.AUTH_CHECK_ERROR),
    ],
)
def test_session_records_platform_probe_result(monkeypatch, tmp_path: Path, probe_state: str, expected: str) -> None:
    monkeypatch.setattr(config, "EDGE_SESSION_MODE", "managed")
    monkeypatch.setattr(config, "EDGE_USER_DATA_DIR", str(tmp_path / "edge"))
    session = _session(tmp_path)

    session._record_auth("xhs", probe_state, "detail")

    entry = profile.load_migration_marker(tmp_path / "edge")["platforms"]["xhs"]
    assert entry["auth_status"] == expected
    assert entry["verified_at"] is not None if expected == profile.AUTH_VERIFIED else True


def test_session_marker_failure_does_not_break_command(monkeypatch, tmp_path: Path) -> None:
    session = _session(tmp_path)

    def boom(*args: Any, **kwargs: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(session_mod, "record_auth_result", boom)
    session._record_auth("xhs", "LOGGED_IN")  # 必须被吞掉,不抛给命令链


# ---------------------------------------------------------------------------
# Phase 6/8:attach 模式停机只断开,不杀进程
# ---------------------------------------------------------------------------
def test_attach_session_cleanup_does_not_kill_profile_browsers(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(config, "EDGE_SESSION_MODE", "attach")
    monkeypatch.setattr(config, "EDGE_USER_DATA_DIR", str(tmp_path / "edge"))
    killed: list[int] = []
    monkeypatch.setattr(session_mod, "_cleanup_profile_browsers", lambda: killed.append(1))

    session = _session(tmp_path)
    manager = EdgeBrowserManager()
    manager.browser = None
    manager.browser_context = None
    session.manager = manager
    session.ready = True
    session.playwright = None
    session.parent_watch = None

    asyncio.run(session.cleanup())

    assert manager.attach is True
    assert killed == []
    assert session.summary["closed"] is True


def test_managed_session_cleanup_reclaims_profile_browsers(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(config, "EDGE_SESSION_MODE", "managed")
    monkeypatch.setattr(config, "EDGE_USER_DATA_DIR", str(tmp_path / "edge"))
    killed: list[int] = []
    monkeypatch.setattr(session_mod, "_cleanup_profile_browsers", lambda: killed.append(1))

    session = _session(tmp_path)
    manager = EdgeBrowserManager(profile_name="web_topic")
    session.manager = manager
    session.ready = True
    session.playwright = None
    session.parent_watch = None

    asyncio.run(session.cleanup())

    assert killed == [1]


# ---------------------------------------------------------------------------
# §5.7:禁止把日常默认 Profile 当作专用 Profile
# ---------------------------------------------------------------------------
def test_managed_profile_never_targets_daily_edge(monkeypatch, tmp_path: Path) -> None:
    from tools.edge_profile import validate_profile_spec

    monkeypatch.setattr(config, "EDGE_SESSION_MODE", "managed")
    monkeypatch.setattr(config, "EDGE_USER_DATA_DIR", str(tmp_path / "daily"))
    from tools import edge_profile

    monkeypatch.setattr(edge_profile, "daily_edge_user_data_dir", lambda: tmp_path / "daily")
    with pytest.raises(Exception) as excinfo:
        validate_profile_spec(resolve_profile_spec(None))
    assert "日常 Edge 默认 Profile" in str(excinfo.value)
