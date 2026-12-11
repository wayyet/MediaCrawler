from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any

import pytest

import config
import web_topic_session as session_mod
from tools import utils
from tools.web_topic_profile import MigrationPlan, PlatformSnapshot
from var import crawler_type_var


class _Page:
    def __init__(self) -> None:
        self.closed = False
        self.fronted = False

    async def bring_to_front(self) -> None:
        self.fronted = True

    async def goto(self, url: str) -> None:
        self.url = url

    async def close(self) -> None:
        self.closed = True


class _Context:
    def __init__(self) -> None:
        self.pages = [_Page()]
        self.new_pages: list[_Page] = []

    async def new_page(self) -> _Page:
        page = _Page()
        self.new_pages.append(page)
        self.pages.append(page)
        return page


class _Manager:
    instances: list["_Manager"] = []

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.context = _Context()
        self.debug_port = 9333
        self.browser_ws_url = "ws://127.0.0.1:9333/devtools/browser/stable"
        self.launch_calls = 0
        self.cleanup_calls = 0
        self.connected = True
        self.browser_pid = None
        self.instances.append(self)

    async def launch_and_connect(self, playwright: Any, **kwargs: Any) -> _Context:
        self.launch_calls += 1
        self.launch_kwargs = kwargs
        return self.context

    def is_connected(self) -> bool:
        return self.connected

    async def cleanup(self, force: bool = False) -> None:
        self.cleanup_calls += 1
        self.connected = False


class _Playwright:
    async def stop(self) -> None:
        return None


class _ParentWatch:
    def __init__(self, parent_pid: int, on_dead: Any) -> None:
        self.started = False
        self.stopped = False

    def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True


class _Crawler:
    def __init__(self, behavior: str = "ok") -> None:
        self.behavior = behavior
        self.search_calls = 0
        self.index_url = "https://fake.example/xhs"
        self.cookie_urls = [self.index_url]

    async def start(self) -> None:
        raise AssertionError("session must not call crawler.start")

    async def search(self) -> None:
        self.search_calls += 1
        if self.behavior == "sleep":
            await asyncio.sleep(10)
        if self.behavior == "exit":
            raise SystemExit(0)


class _Client:
    async def probe_login_state(self, browser_context: Any = None) -> tuple[str, str]:
        return session_mod.STATE_LOGGED_IN, "ok"


class _Probe:
    def __init__(self, platform: str, behavior: str = "ok") -> None:
        self.platform = platform
        self.crawler = _Crawler(behavior)
        self.client = _Client()
        self.cleanup_calls: list[bool] = []

    async def probe(self) -> tuple[str, str]:
        return await self.client.probe_login_state()

    async def interactive_login(self) -> None:
        return None

    async def reprobe_after_login(self) -> tuple[str, str]:
        return session_mod.STATE_LOGGED_IN, "ok"

    async def cleanup(self, close_browser: bool = True) -> None:
        self.cleanup_calls.append(close_browser)


def _session(tmp_path: Path, **overrides: Any) -> session_mod.WebTopicSession:
    kwargs: dict[str, Any] = {
        "session_id": "test-session",
        "platform_chain": ("xhs", "dy"),
        "cdp_port": 9333,
        "headless": False,
        "save_root": str(tmp_path),
        "parent_pid": os.getpid(),
    }
    kwargs.update(overrides)
    return session_mod.WebTopicSession(**kwargs)


def _ready_session(tmp_path: Path) -> tuple[session_mod.WebTopicSession, _Manager]:
    session = _session(tmp_path)
    manager = _Manager()
    session.manager = manager
    session.context = manager.context
    session.ready = True
    return session, manager


def _restore_search_config(monkeypatch) -> None:
    for name in (
        "PLATFORM",
        "LOGIN_TYPE",
        "CRAWLER_TYPE",
        "KEYWORDS",
        "CRAWLER_MAX_NOTES_COUNT",
        "ENABLE_GET_COMMENTS",
        "ENABLE_GET_SUB_COMMENTS",
        "ENABLE_GET_MEDIA",
        "ENABLE_GET_WORDCLOUD",
        "SAVE_DATA_OPTION",
        "SAVE_DATA_PATH",
    ):
        monkeypatch.setattr(config, name, getattr(config, name))


@pytest.mark.asyncio
async def test_start_launches_one_browser_and_migrates_into_same_context(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    order: list[str] = []
    manager = _Manager()
    playwright = _Playwright()
    plan = MigrationPlan(results={"xhs": {"status": "missing"}}, reason="no_source_profiles")

    async def fake_collect(*args: Any, **kwargs: Any) -> MigrationPlan:
        order.append("collect")
        assert kwargs["profile_id"] == "edge-managed"
        return plan

    async def fake_apply(context: Any, migration_plan: MigrationPlan, **kwargs: Any) -> dict:
        assert context is manager.context
        order.append("apply")
        return {"performed": False, "reason": "no_source_profiles", "platforms": {}}

    original_launch = manager.launch_and_connect

    async def fake_launch(*args: Any, **kwargs: Any) -> _Context:
        order.append("launch")
        return await original_launch(*args, **kwargs)

    manager.launch_and_connect = fake_launch

    class _PWFactory:
        async def start(self) -> _Playwright:
            return playwright

    manager_kwargs: dict[str, Any] = {}

    def fake_manager(**kwargs: Any) -> _Manager:
        manager_kwargs.update(kwargs)
        return manager

    monkeypatch.setattr(config, "SAVE_LOGIN_STATE", config.SAVE_LOGIN_STATE)
    monkeypatch.setattr(config, "EDGE_SESSION_MODE", "managed")
    monkeypatch.setattr(config, "EDGE_USER_DATA_DIR", str(tmp_path / "edge"))
    monkeypatch.setattr(session_mod, "EdgeBrowserManager", fake_manager)
    monkeypatch.setattr(session_mod, "ParentWatch", _ParentWatch)
    monkeypatch.setattr(session_mod, "collect_migration_plan", fake_collect)
    monkeypatch.setattr(session_mod, "apply_migration_plan", fake_apply)
    monkeypatch.setattr(session_mod, "_find_browser_pid", lambda path: 123)
    monkeypatch.setattr(session_mod, "_cleanup_profile_browsers", lambda: None)
    monkeypatch.setattr("playwright.async_api.async_playwright", lambda: _PWFactory())
    session = _session(tmp_path)
    original_show_qrcode = utils.show_qrcode

    await session.start()
    assert utils.show_qrcode is not original_show_qrcode
    ready_line = next(
        line for line in capsys.readouterr().out.splitlines() if '"type": "ready"' in line
    )
    ready = json.loads(ready_line)
    await session.cleanup()

    assert manager.launch_calls == 1
    assert manager_kwargs["launch_attempts"] == 1
    assert manager_kwargs["profile_name"] == "web_topic"
    assert manager_kwargs["debug_address"] == "127.0.0.1"
    assert manager_kwargs["session_id"] == "test-session"
    assert manager.launch_kwargs["headless"] is False
    assert order == ["collect", "launch", "apply"]
    assert ready["launch_count"] == 1 and ready["browser_pid"] == 123
    assert ready["browser_ws_id"]
    # 统一身份:预检与生产可对比的脱敏字段
    assert ready["profile_id"] == "edge-managed"
    assert ready["session_mode"] == "managed"
    assert ready["profile_path_label"]
    assert utils.show_qrcode is original_show_qrcode


@pytest.mark.asyncio
async def test_migration_import_runs_platform_probe_before_ready(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """迁移后必须跑平台探针;探针结果回填 marker,快照导入本身不算登录成功。"""
    manager = _Manager()
    playwright = _Playwright()
    snapshot = PlatformSnapshot(platform="xhs", cookies=[{"name": "a"}])
    plan = MigrationPlan(
        snapshots={"xhs": snapshot},
        results={"xhs": {"snapshot_status": "not_started"}},
        source_found=True,
        reason="ready",
        fingerprints={"xhs": "fp"},
    )
    recorded: list[tuple[str, str]] = []
    verified: list[str] = []

    async def fake_collect(*args: Any, **kwargs: Any) -> MigrationPlan:
        return plan

    async def fake_apply(context: Any, migration_plan: MigrationPlan, **kwargs: Any) -> dict:
        verify = kwargs["verify"]
        verified.append(await verify("xhs"))
        return {"performed": True, "reason": "migrated", "platforms": {}}

    class _PWFactory:
        async def start(self) -> _Playwright:
            return playwright

    class _LoggedInClient:
        async def probe_login_state(self, browser_context: Any = None) -> tuple[str, str]:
            return session_mod.STATE_LOGGED_IN, "ok"

    async def fake_platform_probe(platform: str) -> _Probe:
        probe = _Probe(platform)
        probe.client = _LoggedInClient()
        return probe

    monkeypatch.setattr(config, "EDGE_SESSION_MODE", "managed")
    monkeypatch.setattr(config, "EDGE_USER_DATA_DIR", str(tmp_path / "edge"))
    monkeypatch.setattr(session_mod, "EdgeBrowserManager", lambda **kwargs: manager)
    monkeypatch.setattr(session_mod, "ParentWatch", _ParentWatch)
    monkeypatch.setattr(session_mod, "collect_migration_plan", fake_collect)
    monkeypatch.setattr(session_mod, "apply_migration_plan", fake_apply)
    monkeypatch.setattr(session_mod, "record_auth_result", lambda *a, **k: recorded.append((a[0], a[1])))
    monkeypatch.setattr(session_mod, "_find_browser_pid", lambda path: 123)
    monkeypatch.setattr(session_mod, "_cleanup_profile_browsers", lambda: None)
    monkeypatch.setattr("playwright.async_api.async_playwright", lambda: _PWFactory())
    session = _session(tmp_path)
    session._platform_probe = fake_platform_probe  # type: ignore[method-assign]

    await session.start()
    await session.cleanup()

    assert verified and verified[0][0] == session_mod.STATE_LOGGED_IN
    assert recorded == []  # verify 由 apply 内部回填,会话不重复写


@pytest.mark.asyncio
async def test_platform_probe_injects_shared_context_and_page(
    tmp_path: Path, monkeypatch
) -> None:
    _restore_search_config(monkeypatch)
    session, manager = _ready_session(tmp_path)
    captured: dict[str, Any] = {}

    class _FakeProbe:
        def __init__(self, platform: str, interactive: bool) -> None:
            captured["platform"] = platform

        async def setup(self, playwright: Any, *, browser_context: Any, page: Any) -> None:
            captured["context"] = browser_context
            captured["page"] = page

    monkeypatch.setattr(session_mod, "_PlatformProbe", _FakeProbe)
    probe = await session._platform_probe("xhs")

    assert captured["context"] is manager.context
    assert captured["page"] is manager.context.new_pages[-1]
    assert captured["page"].fronted is True
    assert config.PLATFORM == "xhs"
    assert probe is not None


@pytest.mark.asyncio
async def test_verify_and_search_share_session_without_relaunch(
    tmp_path: Path, monkeypatch
) -> None:
    _restore_search_config(monkeypatch)
    session, manager = _ready_session(tmp_path)
    probes = {"xhs": _Probe("xhs"), "dy": _Probe("dy")}
    contexts: list[Any] = []

    async def fake_platform_probe(platform: str) -> _Probe:
        contexts.append(session.context)
        return probes[platform]

    monkeypatch.setattr(session, "_platform_probe", fake_platform_probe)
    token = crawler_type_var.set("before")
    try:
        xhs = await session._verify_login({"request_id": 1, "platform": "xhs"})
        dy = await session._verify_login({"request_id": 2, "platform": "dy"})
        search = await session._search(
            {
                "request_id": 3,
                "platform": "xhs",
                "query": "夏季防晒",
                "max_results": 10,
                "run_dir": str(tmp_path / "run"),
            }
        )
    finally:
        crawler_type_var.reset(token)

    assert xhs["state"] == session_mod.STATE_LOGGED_IN
    assert dy["state"] == session_mod.STATE_LOGGED_IN
    assert search["ok"] is True
    assert manager.launch_calls == 0
    assert contexts == [manager.context, manager.context, manager.context]
    assert probes["xhs"].crawler.search_calls == 1
    assert probes["dy"].crawler.search_calls == 0
    assert probes["xhs"].cleanup_calls == [False, False]
    assert probes["dy"].cleanup_calls == [False]


@pytest.mark.asyncio
async def test_command_timeout_cancels_platform_without_killing_session(
    tmp_path: Path, monkeypatch
) -> None:
    _restore_search_config(monkeypatch)
    session, manager = _ready_session(tmp_path)
    probe = _Probe("xhs", behavior="sleep")

    async def fake_platform_probe(platform: str) -> _Probe:
        return probe

    monkeypatch.setattr(session, "_platform_probe", fake_platform_probe)
    result = await session._execute(
        {
            "request_id": 1,
            "command": "search",
            "platform": "xhs",
            "query": "q",
            "max_results": 1,
            "run_dir": str(tmp_path / "run"),
            "timeout_seconds": 1,
        }
    )

    assert result["ok"] is False and result["timeout"] is True
    assert result["error_code"] == "NETWORK_ERROR"
    assert manager.connected is True and session.lost is False
    assert probe.cleanup_calls == [False]


@pytest.mark.asyncio
async def test_platform_system_exit_is_contained(tmp_path: Path, monkeypatch) -> None:
    _restore_search_config(monkeypatch)
    session, manager = _ready_session(tmp_path)
    probe = _Probe("xhs", behavior="exit")

    async def fake_platform_probe(platform: str) -> _Probe:
        return probe

    monkeypatch.setattr(session, "_platform_probe", fake_platform_probe)
    result = await session._search(
        {
            "request_id": 1,
            "platform": "xhs",
            "query": "q",
            "max_results": 1,
            "run_dir": str(tmp_path / "run"),
        }
    )

    assert result["ok"] is False
    assert "SystemExit" in result["message"]
    assert manager.connected is True and session.lost is False


@pytest.mark.asyncio
async def test_cleanup_closes_owned_manager_once(tmp_path: Path, monkeypatch) -> None:
    session, manager = _ready_session(tmp_path)
    playwright = _Playwright()
    session.playwright = playwright
    session.parent_watch = _ParentWatch(os.getpid(), lambda: None)
    session.original_show_qrcode = utils.show_qrcode
    monkeypatch.setattr(session_mod, "_cleanup_profile_browsers", lambda: None)

    await session.cleanup()
    await session.cleanup()

    assert manager.cleanup_calls == 1
    assert session.parent_watch.stopped is True
    assert session.summary["closed"] is True
