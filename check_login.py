"""MediaCrawler 登录预检闸门的单平台检查程序(auto-video-editor 第10期,审查修订版 §4.1)。

被 auto-video-editor 适配器 `mediacrawler_client.verify_login()` 以子进程方式调用:

    .venv/Scripts/python.exe check_login.py --platform xhs [--no-interactive]

stdout **只**输出 NDJSON 协议消息(每行一个 JSON;MediaCrawler 普通日志走 stderr,
logging 默认 handler 即 stderr)。协议版本 1:

    {"protocol_version":1,"type":"progress","event":"probing|browser_launched|login_waiting|login_finished","platform":"xhs"}
    {"protocol_version":1,"type":"result","platform":"xhs","state":"LOGGED_IN|NOT_LOGGED_IN|CHECK_ERROR",
     "login_attempted":true|false,"elapsed_ms":12345,"detail":"..."}

三态语义(审查修订版 §2.7/§3.3):
    LOGGED_IN      有明确登录证据(与生产 pong 同一底层接口的明确成功)
    NOT_LOGGED_IN  有明确未登录证据(连续两次探测均明确未登录)→ interactive 时走生产扫码流程
    CHECK_ERROR    网络/接口/页面/程序异常;**不得**据此弹二维码,闸门 fail-closed

生产同路径保证(勿简化):
    - 先设 `config.PLATFORM` 再启动 CDP,否则 profile 选错(cdp_browser.py 用全局 PLATFORM 拼
      `cdp_<platform>_user_data_dir`);
    - ks 必须在 goto **之前**注入 KS_SIGN_CAPTURE_SCRIPT,首页为 `<index_url>?isHome=1`;
    - dy 的探针/登录签名依赖浏览器页面(create_douyin_client 内部取页面 UA);
    - 登录流程结束后必须 `client.update_cookies()` 刷新客户端 Cookie 快照再复检(生产 core 同款);
    - 不调用 `crawler.start()`(会继续执行真实搜索),只复用其初始化方法。

[2026-11-21 auto-video-editor 接入固定] 本文件为本地新增,上游无此文件;MC git pull 无冲突。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from typing import Any, Callable, Optional

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

import config  # noqa: E402  (MediaCrawler 全局配置;PLATFORM/LOGIN_TYPE 在运行时覆写)
from tools.edge_profile import profile_label, resolve_profile_spec  # noqa: E402

PROTOCOL_VERSION = 1

STATE_LOGGED_IN = "LOGGED_IN"
STATE_NOT_LOGGED_IN = "NOT_LOGGED_IN"
STATE_CHECK_ERROR = "CHECK_ERROR"

# 连续两次探测的最小间隔(秒):吸收 xhs 等平台 pong 风控抖动的假阴性
_PROBE_RETRY_INTERVAL_SECONDS = 3.0


def _emit(payload: dict[str, Any]) -> None:
    payload.setdefault("protocol_version", PROTOCOL_VERSION)
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, default=str) + "\n")
    sys.stdout.flush()


def _emit_progress(event: str, platform: str, **extra: Any) -> None:
    payload: dict[str, Any] = {"type": "progress", "event": event, "platform": platform}
    payload.update(extra)
    _emit(payload)


def _emit_result(
    platform: str,
    state: str,
    login_attempted: bool,
    elapsed_ms: int,
    detail: str,
    identity: Optional[dict[str, Any]] = None,
) -> None:
    payload: dict[str, Any] = {
        "type": "result",
        "platform": platform,
        "state": state,
        "login_attempted": bool(login_attempted),
        "elapsed_ms": int(elapsed_ms),
        # detail 只含异常类型/简短原因,不含 Cookie、Token、二维码内容
        "detail": str(detail or "")[:500],
    }
    if identity:
        # 脱敏会话身份:用于核对"预检与生产是否同一 Profile"(§Phase 1 验收)
        payload["profile_id"] = identity.get("profile_id")
        payload["profile_path_label"] = identity.get("profile_path_label")
        payload["session_mode"] = identity.get("session_mode")
    _emit(payload)


class _PlatformProbe:
    """单平台检查器:复用对应 Crawler 类的生产初始化方法,不含搜索逻辑。"""

    def __init__(self, platform: str, interactive: bool) -> None:
        self.platform = platform
        self.interactive = interactive
        self.crawler: Any = None
        self.client: Any = None

    # ---- 生产同路径初始化(与各平台 core.start() 逐段对齐,minus 搜索) ----

    async def setup(
        self,
        playwright: Any,
        browser_context: Any = None,
        page: Any = None,
        injected_scripts: Optional[set[str]] = None,
    ) -> None:
        """``injected_scripts``:复用同一页面时传入(auto-video-editor 第16期后台复核页)。

        Playwright 的 page.add_init_script 会在该页面之后每次导航都执行,复用页面时
        重复注入会叠加;传入集合后每个脚本对该页面只注入一次。缺省 None = 旧行为。
        """
        # CDP profile 由全局 config.PLATFORM 决定,必须在启动 CDP 前设置(§2.5)
        assert config.PLATFORM == self.platform, (
            f"config.PLATFORM={config.PLATFORM!r} != requested {self.platform!r}"
        )
        from main import CrawlerFactory

        crawler = CrawlerFactory.create_crawler(platform=self.platform)
        self.crawler = crawler
        # UA 传参对齐各平台生产 core:dy 传 None(douyin/core.py:84),其余传
        # 实例 user_agent;getattr 兜底无该属性的平台
        owns_browser = browser_context is None
        if owns_browser:
            browser_context = await crawler.launch_browser_with_cdp(
                playwright,
                None,
                getattr(crawler, "user_agent", None),
                headless=config.CDP_HEADLESS,
            )
        crawler.browser_context = browser_context
        if page is None:
            page = await browser_context.new_page()
        crawler.context_page = page
        if not owns_browser and self.platform == "dy":
            if injected_scripts is None or "stealth" not in injected_scripts:
                await page.add_init_script(path="libs/stealth.min.js")
                if injected_scripts is not None:
                    injected_scripts.add("stealth")
        if self.platform == "ks":
            # 生产 core 在 goto 之前注入签名捕获脚本(core.py:105)
            from media_platform.kuaishou.help import KS_SIGN_CAPTURE_SCRIPT

            if injected_scripts is None or "ks_sign" not in injected_scripts:
                await page.add_init_script(KS_SIGN_CAPTURE_SCRIPT)
                if injected_scripts is not None:
                    injected_scripts.add("ks_sign")
        await page.goto(self._home_url())
        self.client = await self._create_client()

    def _home_url(self) -> str:
        if self.platform == "ks":
            return f"{self.crawler.index_url}?isHome=1"
        return self.crawler.index_url

    async def _create_client(self) -> Any:
        if self.platform == "xhs":
            return await self.crawler.create_xhs_client(None)
        if self.platform == "dy":
            return await self.crawler.create_douyin_client(None)
        if self.platform == "ks":
            return await self.crawler.create_ks_client(None)
        if self.platform == "bili":
            return await self.crawler.create_bilibili_client(None)
        raise ValueError(f"unsupported platform: {self.platform!r}")

    # ---- 探测/登录(签名与生产 core 一致;dy 必须传 browser_context) ----

    async def probe(self) -> tuple[str, str]:
        if self.platform == "dy":
            return await self.client.probe_login_state(self.crawler.browser_context)
        return await self.client.probe_login_state()

    async def interactive_login(self) -> None:
        """复用生产 XxxLogin.begin()(二维码弹窗 + 等待扫码循环);不重造登录逻辑。"""
        login_cls, login_module = self._login_class()
        login_obj = login_cls(
            login_type=config.LOGIN_TYPE,
            login_phone="",
            browser_context=self.crawler.browser_context,
            context_page=self.crawler.context_page,
            cookie_str=config.COOKIES,
        )
        await login_obj.begin()

    def _login_class(self) -> tuple[type, str]:
        if self.platform == "xhs":
            from media_platform.xhs.login import XiaoHongShuLogin

            return XiaoHongShuLogin, "media_platform.xhs.login"
        if self.platform == "dy":
            from media_platform.douyin.login import DouYinLogin

            return DouYinLogin, "media_platform.douyin.login"
        if self.platform == "ks":
            from media_platform.kuaishou.login import KuaishouLogin

            return KuaishouLogin, "media_platform.kuaishou.login"
        if self.platform == "bili":
            from media_platform.bilibili.login import BilibiliLogin

            return BilibiliLogin, "media_platform.bilibili.login"
        raise ValueError(f"unsupported platform: {self.platform!r}")

    async def reprobe_after_login(self) -> tuple[str, str]:
        """登录后先刷新客户端 Cookie 快照再复检(§2.6;生产 core 同款顺序)。"""
        try:
            await self.client.update_cookies(
                browser_context=self.crawler.browser_context,
                urls=self.crawler.cookie_urls,
            )
        except Exception as e:
            return (STATE_CHECK_ERROR, f"update_cookies {type(e).__name__}: {e}")
        return await self.probe()

    async def cleanup(self, close_browser: bool = True) -> None:
        """清理顺序对齐 main.py async_cleanup(main.py:123-143)。"""
        crawler = self.crawler
        if not crawler:
            return
        if not close_browser:
            page = getattr(crawler, "context_page", None)
            if page is not None:
                try:
                    await page.close()
                except Exception as e:
                    msg = str(e).lower()
                    if "closed" not in msg and "disconnected" not in msg:
                        print(f"[check_login] cleanup page error: {e}", file=sys.stderr)
            crawler.context_page = None
            return
        if getattr(crawler, "cdp_manager", None):
            try:
                await crawler.cdp_manager.cleanup(force=True)
            except Exception as e:
                msg = str(e).lower()
                if "closed" not in msg and "disconnected" not in msg:
                    print(f"[check_login] cleanup cdp error: {e}", file=sys.stderr)
        elif getattr(crawler, "browser_context", None):
            try:
                await crawler.browser_context.close()
            except Exception as e:
                msg = str(e).lower()
                if "closed" not in msg and "disconnected" not in msg:
                    print(f"[check_login] cleanup context error: {e}", file=sys.stderr)


def _decide_probe_state(states: list[tuple[str, str]]) -> tuple[str, str]:
    """两次探测 → 三态决策(§3.3):任一 LOGGED_IN 通过;全部明确未登录才触发扫码;
    混入 CHECK_ERROR 一律视为 CHECK_ERROR(fail-closed,不弹二维码)。"""
    details = "; ".join(f"{s}: {d}" for s, d in states)
    if any(s == STATE_LOGGED_IN for s, _ in states):
        return (STATE_LOGGED_IN, details)
    if all(s == STATE_NOT_LOGGED_IN for s, _ in states):
        return (STATE_NOT_LOGGED_IN, details)
    return (STATE_CHECK_ERROR, details)


async def inspect_login(
    probe: _PlatformProbe,
    *,
    interactive: bool,
    on_progress: Optional[Callable[[str], None]] = None,
) -> tuple[str, str, bool]:
    """执行双探测、可选扫码与登录后复检,供独立预检和共享会话复用。"""
    first = await probe.probe()
    states = [first]
    if first[0] == STATE_NOT_LOGGED_IN:
        await asyncio.sleep(_PROBE_RETRY_INTERVAL_SECONDS)
        states.append(await probe.probe())
    state, detail = _decide_probe_state(states)
    if state != STATE_NOT_LOGGED_IN:
        return state, detail, False
    if not interactive:
        return state, f"interactive disabled; {detail}", False

    if on_progress is not None:
        on_progress("login_waiting")
    login_attempted = True
    login_err = ""
    try:
        await probe.interactive_login()
    except SystemExit as e:
        login_err = f"login flow SystemExit(code={e.code!r})"
    except Exception as e:
        login_err = f"login flow {type(e).__name__}: {e}"
    if on_progress is not None:
        on_progress("login_finished")
    state, after = await probe.reprobe_after_login()
    detail = f"{detail}; {login_err}" if login_err else detail
    return state, f"{detail}; after-login {after}", login_attempted


async def run(args: argparse.Namespace) -> int:
    started = time.monotonic()
    platform = str(args.platform)
    # 运行时覆写全局配置:CDP profile 与登录方式与生产扫码路径一致
    config.PLATFORM = platform
    config.LOGIN_TYPE = "qrcode"
    # [MC-EDGE-AUTH-20261211-01 Phase 1] 预检使用与生产**同一** Profile 解析策略:
    # 不再按平台隐式创建 cdp_xhs,而是拿到 managed/isolated 统一的 spec。
    spec = resolve_profile_spec(None)
    identity = {
        "profile_id": spec.profile_id,
        "session_mode": spec.mode,
        "profile_path_label": profile_label(spec.user_data_dir),
    }
    print(
        "[check_login] session_mode={session_mode} profile_id={profile_id} "
        "profile_path={profile_path_label}".format(**identity),
        file=sys.stderr,
    )
    login_attempted = False
    state, detail = STATE_CHECK_ERROR, "not run"
    probe = _PlatformProbe(platform, interactive=bool(args.interactive))
    playwright = None
    try:
        from playwright.async_api import async_playwright

        playwright = await async_playwright().start()
        await probe.setup(playwright)
        _emit_progress("browser_launched", platform, **identity)
        _emit_progress("probing", platform)
        state, detail, login_attempted = await inspect_login(
            probe,
            interactive=bool(args.interactive),
            on_progress=lambda event: _emit_progress(event, platform),
        )
    except Exception as e:
        state, detail = STATE_CHECK_ERROR, f"{type(e).__name__}: {e}"
    finally:
        try:
            await probe.cleanup()
        finally:
            if playwright is not None:
                try:
                    await playwright.stop()
                except Exception:
                    pass
    elapsed_ms = int((time.monotonic() - started) * 1000)
    _emit_result(platform, state, login_attempted, elapsed_ms, detail, identity)
    return 0 if state == STATE_LOGGED_IN else 1


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="MediaCrawler single-platform login preflight probe (NDJSON protocol v1)"
    )
    parser.add_argument("--platform", required=True, choices=("xhs", "dy", "ks", "bili"))
    parser.add_argument(
        "--no-interactive",
        dest="interactive",
        action="store_false",
        help="只探测不弹扫码(明确未登录直接返回 NOT_LOGGED_IN)",
    )
    parser.set_defaults(interactive=True)
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())
