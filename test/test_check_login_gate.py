"""单测:check_login.py 登录预检检查程序(2026-11-21 auto-video-editor 第10期)。

fake 级覆盖四平台参数适配与三态决策(审查修订版阶段1验收项):不启动真实浏览器,
只断言 check_login 与各平台 crawler/clients 的调用契约 —— PLATFORM 先于 CDP、
ks 签名脚本先于 goto、dy 探针必须拿到 browser_context、SystemExit 不伪装成功。
真实浏览器/扫码流程由受控真机验收覆盖(阶段6),不在此处。
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import check_login as cl  # noqa: E402
import config as mc_config  # noqa: E402


# ---------------------------------------------------------------------------
# fakes:最小 crawler/context/page/client 桩,记录调用顺序与参数
# ---------------------------------------------------------------------------
class _FakePage:
    def __init__(self, log: list[tuple]) -> None:
        self._log = log
        self.closed = False

    async def add_init_script(self, script: str | None = None, *, path: str | None = None) -> None:
        if path is not None:
            self._log.append(("init_script_path", path))
        else:
            self._log.append(("init_script", (script or "")[:20]))

    async def goto(self, url: str) -> None:
        self._log.append(("goto", url))

    async def close(self) -> None:
        self.closed = True
        self._log.append(("page_close", ""))


class _FakeContext:
    def __init__(self, log: list[tuple]) -> None:
        self._log = log

    async def new_page(self) -> _FakePage:
        return _FakePage(self._log)


class _FakeClient:
    def __init__(self, log: list[tuple], states: list[str]) -> None:
        self._log = log
        self._states = states
        self.probe_calls: list[Any] = []

    async def probe_login_state(self, browser_context: Any = None) -> tuple[str, str]:
        self.probe_calls.append(browser_context)
        state = self._states.pop(0) if self._states else cl.STATE_LOGGED_IN
        return (state, f"fake probe -> {state}")


class _FakeCrawler:
    def __init__(self, platform: str, log: list[tuple], client: _FakeClient) -> None:
        self.platform = platform
        self.index_url = f"https://fake.example/{platform}"
        self.cookie_urls = [self.index_url]
        self.user_agent = "fake-ua"
        self.cdp_manager = None
        self.browser_context = None
        self.context_page = None
        self._log = log
        self._client = client

    async def launch_browser_with_cdp(self, playwright, proxy, ua, headless):  # noqa: ANN001
        self._log.append(("cdp_launch", headless))
        self.browser_context = _FakeContext(self._log)
        return self.browser_context

    async def create_xhs_client(self, proxy):  # noqa: ANN001
        return self._client

    async def create_douyin_client(self, proxy):  # noqa: ANN001
        return self._client

    async def create_ks_client(self, proxy):  # noqa: ANN001
        return self._client

    async def create_bilibili_client(self, proxy):  # noqa: ANN001
        return self._client


class _FakeFactory:
    crawler: _FakeCrawler | None = None

    @classmethod
    def create_crawler(cls, platform: str) -> _FakeCrawler:
        assert cls.crawler is not None
        return cls.crawler


class _FakePlaywright:
    async def stop(self) -> None:
        return None


def _install_fake(monkeypatch, platform: str, log: list[tuple], client: _FakeClient) -> _FakeCrawler:
    crawler = _FakeCrawler(platform, log, client)
    _FakeFactory.crawler = crawler
    monkeypatch.setattr("main.CrawlerFactory", _FakeFactory)
    monkeypatch.setattr(mc_config, "PLATFORM", platform)
    return crawler


# ---------------------------------------------------------------------------
# 三态决策(纯函数)
# ---------------------------------------------------------------------------
def test_decide_probe_state_any_logged_in_wins() -> None:
    assert cl._decide_probe_state([("NOT_LOGGED_IN", "a"), ("LOGGED_IN", "b")])[
        0
    ] == cl.STATE_LOGGED_IN


def test_decide_probe_state_double_not_logged_in_triggers_login() -> None:
    state, _ = cl._decide_probe_state(
        [("NOT_LOGGED_IN", "a"), ("NOT_LOGGED_IN", "b")]
    )
    assert state == cl.STATE_NOT_LOGGED_IN


def test_decide_probe_state_check_error_fail_closed() -> None:
    """混入 CHECK_ERROR 一律 fail-closed,不得触发扫码(审查修订版 §2.7)。"""
    for combo in (
        [("CHECK_ERROR", "net"), ("CHECK_ERROR", "net")],
        [("NOT_LOGGED_IN", "a"), ("CHECK_ERROR", "net")],
    ):
        assert cl._decide_probe_state(combo)[0] == cl.STATE_CHECK_ERROR


# ---------------------------------------------------------------------------
# setup:平台参数适配契约
# ---------------------------------------------------------------------------
def test_setup_ks_injects_sign_script_before_goto(monkeypatch) -> None:
    """ks 必须在 goto 之前注入签名捕获脚本,首页为 <index_url>?isHome=1。"""
    log: list[tuple] = []
    client = _FakeClient(log, [cl.STATE_LOGGED_IN])
    _install_fake(monkeypatch, "ks", log, client)
    probe = cl._PlatformProbe("ks", interactive=False)
    asyncio.run(probe.setup(_FakePlaywright()))
    assert ("cdp_launch", mc_config.CDP_HEADLESS) in log
    init_index = next(i for i, (kind, _) in enumerate(log) if kind == "init_script")
    goto_index = log.index(("goto", "https://fake.example/ks?isHome=1"))
    assert init_index < goto_index


def test_setup_other_platforms_goto_bare_index_url(monkeypatch) -> None:
    for platform in ("xhs", "dy", "bili"):
        log: list[tuple] = []
        client = _FakeClient(log, [cl.STATE_LOGGED_IN])
        _install_fake(monkeypatch, platform, log, client)
        probe = cl._PlatformProbe(platform, interactive=False)
        asyncio.run(probe.setup(_FakePlaywright()))
        assert ("goto", f"https://fake.example/{platform}") in log
        assert not any(kind == "init_script" for kind, _ in log)


def test_setup_injected_context_reuses_page_and_cleanup_keeps_browser(monkeypatch) -> None:
    log: list[tuple] = []
    client = _FakeClient(log, [cl.STATE_LOGGED_IN])
    _install_fake(monkeypatch, "xhs", log, client)
    context = _FakeContext(log)
    page = _FakePage(log)
    probe = cl._PlatformProbe("xhs", interactive=False)

    asyncio.run(probe.setup(_FakePlaywright(), browser_context=context, page=page))
    asyncio.run(probe.cleanup(close_browser=False))

    assert not any(kind == "cdp_launch" for kind, _ in log)
    assert page.closed is True
    assert ("goto", "https://fake.example/xhs") in log


def test_setup_injected_dy_page_gets_stealth_before_goto(monkeypatch) -> None:
    log: list[tuple] = []
    client = _FakeClient(log, [cl.STATE_LOGGED_IN])
    _install_fake(monkeypatch, "dy", log, client)
    context = _FakeContext(log)
    page = _FakePage(log)
    probe = cl._PlatformProbe("dy", interactive=False)

    asyncio.run(probe.setup(_FakePlaywright(), browser_context=context, page=page))

    stealth_index = log.index(("init_script_path", "libs/stealth.min.js"))
    goto_index = log.index(("goto", "https://fake.example/dy"))
    assert stealth_index < goto_index
    assert not any(kind == "cdp_launch" for kind, _ in log)


def test_setup_requires_platform_set_before_cdp(monkeypatch) -> None:
    """config.PLATFORM 与请求平台不一致 → assert 拦截(防选错 profile)。"""
    log: list[tuple] = []
    _install_fake(monkeypatch, "xhs", log, _FakeClient(log, [cl.STATE_LOGGED_IN]))
    monkeypatch.setattr(mc_config, "PLATFORM", "dy")  # 故意错配
    probe = cl._PlatformProbe("xhs", interactive=False)
    try:
        asyncio.run(probe.setup(_FakePlaywright()))
        raised = False
    except AssertionError:
        raised = True
    assert raised
    mc_config.PLATFORM = "xhs"


def test_dy_probe_receives_browser_context(monkeypatch) -> None:
    """dy 的探针必须拿到 browser_context(生产 pong 同款签名)。"""
    log: list[tuple] = []
    client = _FakeClient(log, [cl.STATE_LOGGED_IN])
    crawler = _install_fake(monkeypatch, "dy", log, client)
    mc_config.PLATFORM = "dy"
    probe = cl._PlatformProbe("dy", interactive=False)
    asyncio.run(probe.setup(_FakePlaywright()))
    asyncio.run(probe.probe())
    assert client.probe_calls == [crawler.browser_context]


def test_xhs_ks_bili_probe_without_context(monkeypatch) -> None:
    log: list[tuple] = []
    client = _FakeClient(log, [cl.STATE_LOGGED_IN])
    _install_fake(monkeypatch, "xhs", log, client)
    probe = cl._PlatformProbe("xhs", interactive=False)
    asyncio.run(probe.setup(_FakePlaywright()))
    asyncio.run(probe.probe())
    assert client.probe_calls == [None]


# ---------------------------------------------------------------------------
# run():协议输出/扫码交互/SystemExit
# ---------------------------------------------------------------------------
def _fake_async_playwright():
    """async_playwright() 替身:返回带 .start() 协程方法的工厂对象。"""

    class _Factory:
        def start(self):
            async def _start() -> Any:
                class _PW:
                    async def stop(self) -> None:
                        return None

                return _PW()

            return _start()

    return _Factory()


def _run_check(monkeypatch, *, probe_states: list[str], interactive: bool = True,
               login_raises: BaseException | None = None,
               reprobe: tuple[str, str] = (cl.STATE_LOGGED_IN, "after")) -> tuple[int, list[dict], str]:
    """端到端 fake 驱动 run():注入 playwright/探针/登录桩,回收 NDJSON 输出。"""
    log: list[tuple] = []
    client = _FakeClient(log, list(probe_states))
    _install_fake(monkeypatch, "xhs", log, client)
    monkeypatch.setattr(
        "playwright.async_api.async_playwright", _fake_async_playwright
    )
    async def fake_setup(self, playwright) -> None:  # noqa: ANN001
        # self = run() 内部自建的探针实例,必须用它(外层 probe 不参与运行)
        self.crawler = crawler
        self.client = client

    async def fake_interactive_login(self) -> None:  # noqa: ANN001
        if login_raises is not None:
            raise login_raises

    async def fake_reprobe(self) -> tuple[str, str]:  # noqa: ANN001
        return reprobe

    crawler = _FakeCrawler("xhs", log, client)
    monkeypatch.setattr(cl._PlatformProbe, "setup", fake_setup)
    monkeypatch.setattr(cl._PlatformProbe, "interactive_login", fake_interactive_login)
    monkeypatch.setattr(cl._PlatformProbe, "reprobe_after_login", fake_reprobe)
    # probe() 不打桩:由 _FakeClient._states 序列驱动

    class _FakePW:
        async def stop(self) -> None:
            return None

    class _FakePWFactory:
        def start(self):
            async def _start() -> "_FakePW":
                return _FakePW()

            return _start()

    args = type("NS", (), {"platform": "xhs", "interactive": interactive})()
    messages: list[dict] = []
    orig_write = sys.stdout.write

    def capture_write(text: str) -> int:
        for line in text.splitlines():
            line = line.strip()
            if line:
                try:
                    messages.append(json.loads(line))
                except json.JSONDecodeError:
                    pass
        return orig_write(text)

    monkeypatch.setattr(sys.stdout, "write", capture_write)
    rc = asyncio.run(cl.run(args))
    return rc, messages, client


def test_run_logged_in_emits_result_and_exit_zero(monkeypatch, capsys) -> None:
    rc, messages, _ = _run_check(
        monkeypatch, probe_states=[cl.STATE_LOGGED_IN], interactive=True
    )
    assert rc == 0
    result = [m for m in messages if m.get("type") == "result"]
    assert len(result) == 1
    assert result[0]["state"] == cl.STATE_LOGGED_IN
    assert result[0]["platform"] == "xhs"
    assert result[0]["login_attempted"] is False
    assert result[0]["protocol_version"] == cl.PROTOCOL_VERSION


def test_run_not_logged_in_scans_then_repasses(monkeypatch) -> None:
    """两次明确未登录 → interactive 登录(SystemExit 被吞)→ 复检通过。"""
    rc, messages, client = _run_check(
        monkeypatch,
        probe_states=[cl.STATE_NOT_LOGGED_IN, cl.STATE_NOT_LOGGED_IN],
        login_raises=SystemExit(0),  # 上游 sys.exit() 退出码 0,不得伪装失败/成功
        reprobe=(cl.STATE_LOGGED_IN, "after scan"),
    )
    assert rc == 0
    events = [m["event"] for m in messages if m.get("type") == "progress"]
    assert "login_waiting" in events and "login_finished" in events
    result = [m for m in messages if m.get("type") == "result"][0]
    assert result["login_attempted"] is True
    assert result["state"] == cl.STATE_LOGGED_IN


def test_run_check_error_no_qr_exit_one(monkeypatch) -> None:
    """探测异常(CHECK_ERROR)不弹码;exit 1;login_attempted=False。"""
    rc, messages, _ = _run_check(
        monkeypatch,
        probe_states=[cl.STATE_CHECK_ERROR],
        interactive=True,
    )
    assert rc == 1
    events = [m["event"] for m in messages if m.get("type") == "progress"]
    assert "login_waiting" not in events
    result = [m for m in messages if m.get("type") == "result"][0]
    assert result["state"] == cl.STATE_CHECK_ERROR
    assert result["login_attempted"] is False


def test_run_no_interactive_skips_login(monkeypatch) -> None:
    """--no-interactive:明确未登录直接 NOT_LOGGED_IN,不进登录流程。"""
    rc, messages, _ = _run_check(
        monkeypatch,
        probe_states=[cl.STATE_NOT_LOGGED_IN, cl.STATE_NOT_LOGGED_IN],
        interactive=False,
    )
    assert rc == 1
    result = [m for m in messages if m.get("type") == "result"][0]
    assert result["state"] == cl.STATE_NOT_LOGGED_IN
    assert result["login_attempted"] is False
