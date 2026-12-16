"""auto-video-editor 第16期:非交互复核复用一个后台标签页。

需求:登录关卡"每个页面最多弹出一次,状态检查时不得再弹"。旧实现每次
verify_login 都 new_page + bring_to_front + 关闭,检测时窗口跳到新标签页再关掉。
修复后(仅 interactive=False):
  - 每个会话只新开 1 个后台复核页,新开后立即把焦点还给人工登录页;
  - 之后的复核在同一页上 goto,不切前台、不关闭;页面被关后才重建;
  - dy stealth / ks 签名捕获脚本对该页只注入一次(add_init_script 会叠加);
  - interactive=True(需要扫码弹窗)保持旧行为。
"""
from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import check_login as cl  # noqa: E402
import config  # noqa: E402
import web_topic_session as session_mod  # noqa: E402


class _Page:
    def __init__(self, url: str = "about:blank") -> None:
        self.url = url
        self.closed = False
        self.front_calls = 0
        self.gotos: list[str] = []
        self.init_scripts: list[str] = []

    async def bring_to_front(self) -> None:
        self.front_calls += 1

    async def goto(self, url: str) -> None:
        self.url = url
        self.gotos.append(url)

    async def add_init_script(self, script: str | None = None, *, path: str | None = None) -> None:
        self.init_scripts.append(path or (script or "")[:20])

    async def close(self) -> None:
        self.closed = True


class _Context:
    def __init__(self) -> None:
        self.anchor = _Page()
        # 人工登录页:已由 open_platform_tabs(CDP /json/new)打开
        self.login_pages = [_Page("https://www.xiaohongshu.com/explore"),
                            _Page("https://www.douyin.com/")]
        self.pages = [self.anchor, *self.login_pages]
        self.new_pages: list[_Page] = []

    async def new_page(self) -> _Page:
        page = _Page()
        self.new_pages.append(page)
        self.pages.append(page)
        return page


class _Manager:
    def __init__(self) -> None:
        self.context = _Context()

    def is_connected(self) -> bool:
        return True


class _Crawler:
    def __init__(self) -> None:
        self.context_page: Any = None
        self.browser_context: Any = None
        self.index_url = "https://fake.example/"
        self.cookie_urls = [self.index_url]


class _FakeProbe:
    """替身:setup 记录拿到的页面;cleanup 与真实实现一致(有 context_page 就关闭它)。"""

    instances: list["_FakeProbe"] = []
    state = cl.STATE_LOGGED_IN

    def __init__(self, platform: str, interactive: bool) -> None:
        self.platform = platform
        self.crawler = _Crawler()
        self.page: Any = None
        self.injected: Any = "unset"
        self.login_calls = 0
        _FakeProbe.instances.append(self)

    async def setup(self, playwright: Any, *, browser_context: Any, page: Any,
                    injected_scripts: Any = None) -> None:
        self.page = page
        self.injected = injected_scripts
        self.crawler.browser_context = browser_context
        self.crawler.context_page = page
        await page.goto(f"https://fake.example/{self.platform}")

    async def probe(self) -> tuple[str, str]:
        return _FakeProbe.state, "fake"

    async def interactive_login(self) -> None:
        self.login_calls += 1

    async def reprobe_after_login(self) -> tuple[str, str]:
        return _FakeProbe.state, "fake"

    async def cleanup(self, close_browser: bool = True) -> None:
        page = self.crawler.context_page
        if page is not None:
            await page.close()
        self.crawler.context_page = None


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    _FakeProbe.instances = []
    _FakeProbe.state = cl.STATE_LOGGED_IN
    monkeypatch.setattr(session_mod, "_PlatformProbe", _FakeProbe)
    monkeypatch.setattr(session_mod, "record_auth_result", lambda *a, **k: None)
    monkeypatch.setattr(cl, "_PROBE_RETRY_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(config, "PLATFORM", config.PLATFORM)
    monkeypatch.setattr(config, "LOGIN_TYPE", config.LOGIN_TYPE)


def _ready_session(tmp_path: Path) -> tuple[session_mod.WebTopicSession, _Context]:
    session = session_mod.WebTopicSession(
        session_id="bg-verify", platform_chain=("xhs", "dy", "ks", "bili"), cdp_port=9333,
        headless=False, save_root=str(tmp_path), parent_pid=os.getpid(),
    )
    manager = _Manager()
    session.manager = manager
    session.context = manager.context
    session.anchor_page = manager.context.anchor
    session.ready = True
    return session, manager.context


def _verify(session, platform: str, *, interactive: bool = False) -> dict:
    return asyncio.run(session._verify_login(
        {"request_id": platform, "platform": platform, "interactive": interactive}
    ))


def test_noninteractive_verify_opens_one_background_page_per_session(tmp_path):
    session, ctx = _ready_session(tmp_path)
    for platform in ("xhs", "dy", "ks", "bili", "xhs", "dy"):   # 预检 + 重新检测 + 确认复核
        assert _verify(session, platform)["state"] == cl.STATE_LOGGED_IN
    assert len(ctx.new_pages) == 1, "每个会话最多新开 1 个后台复核页"
    page = ctx.new_pages[0]
    assert page.front_calls == 0 and page.closed is False
    assert all(p.page is page for p in _FakeProbe.instances)
    assert all(p.injected is session.verify_page_scripts for p in _FakeProbe.instances)
    # 新开时把焦点还给第一个人工登录页,且只还一次;登录页本身不被导航
    assert ctx.login_pages[0].front_calls == 1
    assert ctx.login_pages[0].gotos == [] and ctx.login_pages[1].gotos == []
    assert session.summary["verify_page_open_count"] == 1


def test_not_logged_in_noninteractive_never_starts_qr_login(tmp_path):
    session, ctx = _ready_session(tmp_path)
    _FakeProbe.state = cl.STATE_NOT_LOGGED_IN
    out = _verify(session, "dy")
    assert out["state"] == cl.STATE_NOT_LOGGED_IN and out["login_attempted"] is False
    assert _FakeProbe.instances[0].login_calls == 0
    assert len(ctx.new_pages) == 1


def test_background_page_recreated_only_after_closed(tmp_path):
    session, ctx = _ready_session(tmp_path)
    _verify(session, "xhs")
    session.verify_page_scripts.add("stealth")
    ctx.new_pages[0].closed = True            # 例如人工手动关掉了该标签页
    _verify(session, "xhs")
    _verify(session, "dy")
    assert len(ctx.new_pages) == 2
    assert session.verify_page is ctx.new_pages[1]
    assert session.verify_page_scripts == set(), "新页面没有任何 init script"


def test_interactive_verify_keeps_foreground_behavior(tmp_path):
    session, ctx = _ready_session(tmp_path)
    _verify(session, "xhs", interactive=True)
    _verify(session, "xhs", interactive=True)
    assert len(ctx.new_pages) == 2            # 扫码登录需要前台页面:旧行为不变
    assert all(p.front_calls == 1 and p.closed for p in ctx.new_pages)
    assert session.verify_page is None


# ---------------------------------------------------------------------------
# check_login._PlatformProbe.setup:复用页面时 init script 只注入一次
# ---------------------------------------------------------------------------
class _SetupCrawler:
    def __init__(self, platform: str, client: Any) -> None:
        self.index_url = f"https://fake.example/{platform}"
        self.cookie_urls = [self.index_url]
        self.user_agent = "ua"
        self.browser_context = None
        self.context_page = None
        self._client = client

    async def create_xhs_client(self, proxy):  # noqa: ANN001
        return self._client

    async def create_douyin_client(self, proxy):  # noqa: ANN001
        return self._client

    async def create_ks_client(self, proxy):  # noqa: ANN001
        return self._client

    async def create_bilibili_client(self, proxy):  # noqa: ANN001
        return self._client


def test_setup_injects_each_script_once_on_reused_page(monkeypatch):
    page = _Page()
    injected: set[str] = set()

    class _Factory:
        @staticmethod
        def create_crawler(platform: str) -> _SetupCrawler:
            return _SetupCrawler(platform, client=object())

    monkeypatch.setattr("main.CrawlerFactory", _Factory)
    for platform in ("dy", "ks", "dy", "ks", "xhs"):
        monkeypatch.setattr(config, "PLATFORM", platform)
        probe = cl._PlatformProbe(platform, interactive=False)
        asyncio.run(probe.setup(None, browser_context=object(), page=page,
                                injected_scripts=injected))
    assert page.init_scripts.count("libs/stealth.min.js") == 1
    assert len([s for s in page.init_scripts if s != "libs/stealth.min.js"]) == 1
    assert injected == {"stealth", "ks_sign"}
    assert page.gotos[-1] == "https://fake.example/xhs"


def test_setup_without_injected_scripts_keeps_old_behavior(monkeypatch):
    page = _Page()

    class _Factory:
        @staticmethod
        def create_crawler(platform: str) -> _SetupCrawler:
            return _SetupCrawler(platform, client=object())

    monkeypatch.setattr("main.CrawlerFactory", _Factory)
    monkeypatch.setattr(config, "PLATFORM", "dy")
    for _ in range(2):
        asyncio.run(cl._PlatformProbe("dy", interactive=False).setup(
            None, browser_context=object(), page=page))
    assert page.init_scripts.count("libs/stealth.min.js") == 2
