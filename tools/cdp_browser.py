# -*- coding: utf-8 -*-
# Copyright (c) 2025 relakkes@gmail.com
#
# This file is part of MediaCrawler project.
# Repository: https://github.com/NanmiCoder/MediaCrawler/blob/main/tools/cdp_browser.py
# GitHub: https://github.com/NanmiCoder
# Licensed under NON-COMMERCIAL LEARNING LICENSE 1.1
#

# 声明：本代码仅供学习和研究目的使用。使用者应遵守以下原则：
# 1. 不得用于任何商业用途。
# 2. 使用时应遵守目标平台的使用条款和robots.txt规则。
# 3. 不得进行大规模爬取或对平台造成运营干扰。
# 4. 应合理控制请求频率，避免给目标平台带来不必要的负担。
# 5. 不得用于任何非法或不当的用途。
#
# 详细许可条款请参阅项目根目录下的LICENSE文件。
# 使用本代码即表示您同意遵守上述原则和LICENSE中的所有条款。


import os
import asyncio
import socket
import httpx
import signal
import atexit
from typing import Optional, Dict, Any
from playwright.async_api import Browser, BrowserContext, Playwright
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

import config
from tools import edge_profile
from tools.browser_launcher import BrowserLauncher
from tools.profile_lock import ProfileLock
from tools import utils


def _resolve_browser_data_root() -> str:
    """[2026-11-21 auto-video-editor 接入固定] CDP profile 根目录迁出 OneDrive 同步路径。

    上游固定 <项目根>/browser_data(位于 OneDrive 同步盘);同步锁/句柄滞后
    曾致 Edge CDP 启动频繁 60s 超时、进程"起了又退"(console-1d98fe3a7bec
    两平台连挂的实证)。默认改落 %LOCALAPPDATA%/MediaCrawler/browser_data
    (非同步盘);环境变量 MC_BROWSER_DATA_ROOT 可显式覆盖;无 LOCALAPPDATA
    的环境维持上游行为。
    """
    env_root = os.environ.get("MC_BROWSER_DATA_ROOT", "").strip()
    if env_root:
        return env_root
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app_data:
        return os.path.join(local_app_data, "MediaCrawler", "browser_data")
    return os.path.join(os.getcwd(), "browser_data")


class CDPBrowserManager:
    """
    CDP browser manager, responsible for launching and managing browsers connected via CDP
    """

    def __init__(
        self,
        *,
        launch_attempts: int = 2,
        connect_existing: Optional[bool] = None,
        profile_name: Optional[str] = None,
        debug_address: str = "0.0.0.0",
        extra_browser_args: Optional[list[str]] = None,
    ):
        self.launcher = BrowserLauncher()
        self.browser: Optional[Browser] = None
        self.browser_context: Optional[BrowserContext] = None
        self.browser_ws_url: Optional[str] = None
        self.debug_port: Optional[int] = None
        self.launch_attempts = max(1, int(launch_attempts))
        self._connect_existing_override = (
            None if connect_existing is None else bool(connect_existing)
        )
        self.profile_name = str(profile_name) if profile_name else None
        # [MC-EDGE-AUTH-20261211-01 §5.1] 调试地址强制回环:自动化浏览器的 CDP
        # 不能暴露到非本机网卡(通用管理器旧默认值是 0.0.0.0)。
        self.debug_address = edge_profile.normalize_debug_address(debug_address)
        self.extra_browser_args = tuple(extra_browser_args or ())
        self._cleanup_registered = False
        # [§5.1/Phase 1] 统一 Profile 解析:预检(check_login)与生产
        # (web_topic_session)只要都不显式指定 isolated,就得到同一个 Profile。
        self.profile_spec = edge_profile.resolve_profile_spec(self.profile_name)
        self.profile_lock: Optional[ProfileLock] = None
        self.browser_pid: Optional[int] = None

    @property
    def connect_existing(self) -> bool:
        if self._connect_existing_override is not None:
            return self._connect_existing_override
        # attach 模式永远只连不启(§5.4/Phase 6)
        if getattr(self.profile_spec, "mode", None) == edge_profile.SESSION_MODE_ATTACH:
            return True
        return config.CDP_CONNECT_EXISTING

    def _register_cleanup_handlers(self):
        """
        Register cleanup handlers to ensure browser process cleanup on program exit
        """
        if self._cleanup_registered:
            return

        def sync_cleanup():
            """Synchronous cleanup function for atexit"""
            if self.launcher and self.launcher.browser_process:
                utils.logger.info("[CDPBrowserManager] atexit: Cleaning up browser process")
                self.launcher.cleanup()
            self._release_profile_lock()

        # Register atexit cleanup
        atexit.register(sync_cleanup)

        # Register signal handlers (only when no custom handlers exist, to avoid overriding main entry signal handling logic)
        prev_sigint = signal.getsignal(signal.SIGINT)
        prev_sigterm = signal.getsignal(signal.SIGTERM)

        def signal_handler(signum, frame):
            """Signal handler"""
            utils.logger.info(f"[CDPBrowserManager] Received signal {signum}, cleaning up browser process")
            if self.launcher and self.launcher.browser_process:
                self.launcher.cleanup()

            if signum == signal.SIGINT:
                if prev_sigint == signal.default_int_handler:
                    return prev_sigint(signum, frame)
                raise KeyboardInterrupt

            raise SystemExit(0)

        install_sigint = prev_sigint in (signal.default_int_handler, signal.SIG_DFL)
        install_sigterm = prev_sigterm == signal.SIG_DFL

        # Register SIGINT (Ctrl+C) and SIGTERM
        if install_sigint:
            signal.signal(signal.SIGINT, signal_handler)
        else:
            utils.logger.info("[CDPBrowserManager] SIGINT handler already exists, skipping registration to avoid override")

        if install_sigterm:
            signal.signal(signal.SIGTERM, signal_handler)
        else:
            utils.logger.info("[CDPBrowserManager] SIGTERM handler already exists, skipping registration to avoid override")

        self._cleanup_registered = True
        utils.logger.info("[CDPBrowserManager] Cleanup handlers registered")

    async def launch_and_connect(
        self,
        playwright: Playwright,
        playwright_proxy: Optional[Dict] = None,
        user_agent: Optional[str] = None,
        headless: bool = False,
    ) -> BrowserContext:
        """
        Launch browser and connect via CDP
        """
        try:
            if self.connect_existing:
                # Connect to an existing browser that already has remote debugging enabled
                return await self._connect_existing_browser(playwright, playwright_proxy, user_agent)

            # 0. 启动前校验 Profile(§5.1):拒绝日常默认 Profile / 非目录 / 非法模式
            edge_profile.validate_profile_spec(self.profile_spec)

            # 1. Detect browser path
            browser_path = await self._get_browser_path()

            # 2. Get available port
            self.debug_port = self.launcher.find_available_port(edge_profile.cdp_port())

            # 3. Acquire cross-process profile lock (§5.4)
            self._acquire_profile_lock()

            # 4. Launch browser
            await self._launch_browser(browser_path, headless)

            # 5. Register cleanup handlers (ensure cleanup on abnormal exit)
            self._register_cleanup_handlers()

            # 6. Connect via CDP
            await self._connect_via_cdp(playwright)

            # 7. Create browser context
            browser_context = await self._create_browser_context(
                playwright_proxy, user_agent
            )

            self.browser_context = browser_context
            return browser_context

        except Exception as e:
            utils.logger.error(f"[CDPBrowserManager] CDP browser launch failed: {e}")
            await self.cleanup()
            raise

    def _acquire_profile_lock(self) -> None:
        """[§5.4] 同一 Profile 只允许一个会话写占用;占用进程已退出则安全回收。"""
        if self.connect_existing or not getattr(self.profile_spec, "owned", True):
            return
        timeout = float(getattr(config, "EDGE_PROFILE_LOCK_TIMEOUT", 30) or 0)
        lock = ProfileLock(
            self.profile_spec.user_data_dir,
            session_id=f"pid-{os.getpid()}",
            timeout=timeout,
        )
        info = lock.acquire()
        self.profile_lock = lock
        utils.logger.info(
            "[CDPBrowserManager] Profile lock acquired: profile_id=%s profile=%s owner_pid=%s",
            self.profile_spec.profile_id,
            edge_profile.profile_label(self.profile_spec.user_data_dir),
            info.pid,
        )

    def _release_profile_lock(self) -> None:
        if self.profile_lock is not None:
            self.profile_lock.release()
            self.profile_lock = None

    async def _connect_existing_browser(
        self,
        playwright: Playwright,
        playwright_proxy: Optional[Dict] = None,
        user_agent: Optional[str] = None,
    ) -> BrowserContext:
        """
        Connect to an existing browser that already has remote debugging enabled.
        User needs to enable remote debugging via chrome://inspect/#remote-debugging
        or launch Chrome with --remote-debugging-port flag.
        """
        self.debug_port = edge_profile.cdp_port()
        utils.logger.info(
            f"[CDPBrowserManager] Connecting to existing browser on port {self.debug_port}..."
        )
        utils.logger.info(
            "[CDPBrowserManager] Make sure remote debugging is enabled in your browser: "
            "chrome://inspect/#remote-debugging"
        )

        # Wait for the browser's CDP port to become available
        # The user may need time to enable remote debugging or confirm the connection dialog
        timeout = config.BROWSER_LAUNCH_TIMEOUT
        utils.logger.info(
            f"[CDPBrowserManager] Waiting up to {timeout}s for browser CDP connection..."
        )
        connected = False
        for i in range(timeout):
            if await self._test_cdp_connection(self.debug_port):
                connected = True
                break
            if i % 5 == 0 and i > 0:
                utils.logger.info(
                    f"[CDPBrowserManager] Still waiting for browser... ({i}s elapsed) "
                    "Please enable remote debugging: chrome://inspect/#remote-debugging"
                )
            await asyncio.sleep(1)

        if not connected:
            raise RuntimeError(
                f"Cannot connect to existing browser on port {self.debug_port} "
                f"after waiting {timeout}s. Please ensure:\n"
                "  1. Your browser is running\n"
                "  2. Remote debugging is enabled (chrome://inspect/#remote-debugging)\n"
                f"  3. The debug port is {self.debug_port} (configure via CDP_DEBUG_PORT)"
            )

        # Connect via CDP (reuse existing method)
        await self._connect_via_cdp(playwright)

        # Create browser context (reuse existing method, will prefer existing context)
        browser_context = await self._create_browser_context(playwright_proxy, user_agent)
        self.browser_context = browser_context

        utils.logger.info("[CDPBrowserManager] Successfully connected to existing browser")
        return browser_context

    async def _get_browser_path(self) -> str:
        """
        Get browser path

        [MC-EDGE-AUTH-20261211-01 §5.2] 按 BROWSER_TYPE 解析:edge 模式只接受
        Microsoft Edge,缺 Edge 时明确失败,不回退 Chrome(否则登录态复用失效)。
        """
        detected = self.launcher.detect_browser_paths()
        browser_path = edge_profile.resolve_browser_executable(
            getattr(config, "BROWSER_TYPE", edge_profile.BROWSER_TYPE_EDGE),
            custom_path=getattr(config, "CUSTOM_BROWSER_PATH", ""),
            fallback_paths=detected,
        )
        browser_name, browser_version = self.launcher.verify_browser_executable(browser_path)
        if (
            str(getattr(config, "BROWSER_TYPE", "")).strip().lower()
            == edge_profile.BROWSER_TYPE_EDGE
            and browser_name != "Microsoft Edge"
        ):
            raise edge_profile.EdgeProfileConfigError(
                f"BROWSER_TYPE=edge 但解析到的可执行文件不是 Edge({browser_path})"
            )

        utils.logger.info(
            f"[CDPBrowserManager] Detected browser: {browser_name} ({browser_version})"
        )
        utils.logger.info(
            "[CDPBrowserManager] Browser executable label: "
            + edge_profile.profile_label(browser_path)
        )
        self.browser_name = browser_name
        self.browser_version = browser_version
        return browser_path

    async def _test_cdp_connection(self, debug_port: int) -> bool:
        """
        Test if CDP connection is available
        """
        host = self.debug_address
        try:
            # Simple socket connection test
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.settimeout(5)
                result = s.connect_ex((host, debug_port))
                if result == 0:
                    utils.logger.info(
                        f"[CDPBrowserManager] CDP port {debug_port} is accessible"
                    )
                    return True
                else:
                    utils.logger.warning(
                        f"[CDPBrowserManager] CDP port {debug_port} is not accessible"
                    )
                    return False
        except Exception as e:
            utils.logger.warning(f"[CDPBrowserManager] CDP connection test failed: {e}")
            return False

    async def _launch_browser(self, browser_path: str, headless: bool):
        """
        Launch browser process
        """
        # Set user data directory (if save login state is enabled)
        user_data_dir = None
        if config.SAVE_LOGIN_STATE:
            # [MC-EDGE-AUTH-20261211-01 Phase 1] 路径只来自统一解析层,不再由调用方
            # 拼 profile_name —— 这是"预检/生产 Profile 分裂"的修复点。
            user_data_dir = str(self.profile_spec.user_data_dir)
            os.makedirs(user_data_dir, exist_ok=True)
            utils.logger.info(
                "[CDPBrowserManager] User data directory label: %s (profile_id=%s)",
                edge_profile.profile_label(self.profile_spec.user_data_dir),
                self.profile_spec.profile_id,
            )

        # Launch browser
        # [2026-11-21 auto-video-editor 接入固定] 启动失败重试一次:首次失败后
        # 清理占用本 profile 的残留浏览器进程(仅按 --user-data-dir 精确匹配,
        # 不碰用户日常浏览器)并换新端口再试;两次都失败才抛错,由上层回退
        # 标准模式。背景:闸门探活浏览器与爬取共用同一 profile,探活刚结束
        # 爬取进程就"起了又退"(console-1d98fe3a7bec 实证,两平台各白等 60s)。
        for attempt in range(1, self.launch_attempts + 1):
            launch_kwargs: dict[str, Any] = {
                "browser_path": browser_path,
                "debug_port": self.debug_port,
                "headless": headless,
                "user_data_dir": user_data_dir,
                # [§5.1] 调试接口只绑回环,并显式指定 Profile 目录(Default/Profile N)
                "debug_address": self.debug_address,
            }
            if self.profile_spec.profile_directory:
                launch_kwargs["profile_directory"] = self.profile_spec.profile_directory
            if self.extra_browser_args:
                launch_kwargs["extra_args"] = list(self.extra_browser_args)
            self.launcher.browser_process = self.launcher.launch_browser(**launch_kwargs)
            if self.launcher.browser_process is not None:
                self.browser_pid = getattr(self.launcher.browser_process, "pid", None)

            # Wait for browser to be ready
            if self.launcher.wait_for_browser_ready(
                self.debug_port, config.BROWSER_LAUNCH_TIMEOUT
            ):
                break
            utils.logger.error(
                f"[CDPBrowserManager] Browser launch attempt {attempt}/{self.launch_attempts} failed "
                f"on port {self.debug_port}"
            )
            if attempt < self.launch_attempts:
                self._cleanup_stale_profile_browsers(user_data_dir)
                self.debug_port = self.launcher.find_available_port(self.debug_port + 1)
                utils.logger.info(
                    f"[CDPBrowserManager] Retrying browser launch on new port {self.debug_port}"
                )
        else:
            attempts_detail = (
                "retried once" if self.launch_attempts == 2 else f"attempts={self.launch_attempts}"
            )
            raise RuntimeError(
                f"Browser failed to start within {config.BROWSER_LAUNCH_TIMEOUT} seconds "
                f"({attempts_detail})"
            )

        # Extra wait for CDP service to fully start
        await asyncio.sleep(1)

        # Test CDP connection
        if not await self._test_cdp_connection(self.debug_port):
            utils.logger.warning(
                "[CDPBrowserManager] CDP connection test failed, but will continue to try connecting"
            )

    def _cleanup_stale_profile_browsers(self, user_data_dir: Optional[str]) -> None:
        """[2026-11-21 auto-video-editor 接入固定] 清理占用本 profile 的残留
        浏览器进程(实现统一收敛到 BrowserLauncher.kill_stale_profile_browsers)。
        """
        self.launcher.kill_stale_profile_browsers(user_data_dir)

    async def _get_browser_websocket_url(self, debug_port: int) -> str:
        """
        Get browser WebSocket connection URL
        """
        try:
            # trust_env=False: never route localhost CDP traffic through system
            # proxy env (HTTP_PROXY etc.) - proxying 127.0.0.1:9223 returns 502
            async with httpx.AsyncClient(trust_env=False) as client:
                response = await client.get(
                    f"http://{self.debug_address}:{debug_port}/json/version", timeout=10
                )
                if response.status_code == 200:
                    data = response.json()
                    ws_url = data.get("webSocketDebuggerUrl")
                    if ws_url:
                        utils.logger.info(
                            f"[CDPBrowserManager] Got browser WebSocket URL: {ws_url}"
                        )
                        return ws_url
                    else:
                        raise RuntimeError("webSocketDebuggerUrl not found")
                else:
                    raise RuntimeError(f"HTTP {response.status_code}: {response.text}")
        except Exception as e:
            utils.logger.error(f"[CDPBrowserManager] Failed to get WebSocket URL: {e}")
            raise

    async def _connect_via_cdp(self, playwright: Playwright):
        """
        Connect to browser via CDP
        """
        try:
            if self.connect_existing:
                # Existing browser remote debugging in Chrome 136+ does not expose
                # /json/version. Connect directly and wait for user confirmation.
                ws_url = f"ws://{self.debug_address}:{self.debug_port}/devtools/browser"
                utils.logger.info(f"[CDPBrowserManager] Connecting to existing browser via CDP: {ws_url}")
                utils.logger.info(
                    "[CDPBrowserManager] Please check your browser for a confirmation dialog and accept it"
                )
                try:
                    self.browser = await playwright.chromium.connect_over_cdp(
                        ws_url, timeout=config.BROWSER_LAUNCH_TIMEOUT * 1000
                    )
                except Exception as direct_error:
                    utils.logger.warning(
                        "[CDPBrowserManager] Direct existing-browser CDP connection failed: "
                        f"{direct_error}. Trying /json/version discovery..."
                    )
                    try:
                        ws_url = await self._get_browser_websocket_url(self.debug_port)
                    except Exception as discovery_error:
                        if isinstance(direct_error, PlaywrightTimeoutError):
                            hint = (
                                f"Could not attach to the browser on port {self.debug_port} within "
                                f"{config.BROWSER_LAUNCH_TIMEOUT}s. Either the remote debugging dialog was "
                                "not accepted, or a tab or window is not responding (a sleeping tab, or "
                                "another profile left open for a long time). Accept the dialog, close or "
                                "reload those tabs or profiles, then run again."
                            )
                        else:
                            # Failed fast without timing out: the port is reachable but did not
                            # accept a browser CDP connection, so a sleeping tab is not the cause.
                            hint = (
                                f"Port {self.debug_port} is reachable but refused the browser CDP "
                                "connection. Check that CDP_DEBUG_PORT is the browser's remote debugging "
                                "port and that the remote debugging dialog was not denied, then run again."
                            )
                        raise RuntimeError(
                            f"{hint} (direct: {direct_error}; /json/version: {discovery_error})"
                        ) from direct_error
                    utils.logger.info(
                        f"[CDPBrowserManager] Connecting to existing browser via discovered CDP: {ws_url}"
                    )
                    self.browser = await playwright.chromium.connect_over_cdp(
                        ws_url, timeout=config.BROWSER_LAUNCH_TIMEOUT * 1000
                    )
            else:
                # For launched browser, get WebSocket URL first
                ws_url = await self._get_browser_websocket_url(self.debug_port)
                utils.logger.info(f"[CDPBrowserManager] Connecting to browser via CDP: {ws_url}")
                self.browser = await playwright.chromium.connect_over_cdp(ws_url)

            self.browser_ws_url = ws_url
            if self.browser.is_connected():
                utils.logger.info("[CDPBrowserManager] Successfully connected to browser")
                utils.logger.info(
                    f"[CDPBrowserManager] Browser contexts count: {len(self.browser.contexts)}"
                )
                # Windows 上 `msedge.exe --version` 不返回版本;CDP 上报的 browser.version
                # 才是权威值(§5.2 第 5 条:启动后需自证实际浏览器版本)。
                cdp_version = getattr(self.browser, "version", None)
                if cdp_version and getattr(self, "browser_version", None) in (None, "Unknown Version", "unknown"):
                    self.browser_version = str(cdp_version)
                    utils.logger.info(
                        f"[CDPBrowserManager] Browser version (CDP): {self.browser_version}"
                    )
            else:
                raise RuntimeError("CDP connection failed")

        except Exception as e:
            utils.logger.error(f"[CDPBrowserManager] CDP connection failed: {e}")
            raise

    async def _create_browser_context(
        self, playwright_proxy: Optional[Dict] = None, user_agent: Optional[str] = None
    ) -> BrowserContext:
        """
        Create or get browser context
        """
        if not self.browser:
            raise RuntimeError("Browser not connected")

        # Get existing context or create new context
        contexts = self.browser.contexts

        if contexts:
            # Use existing first context
            browser_context = contexts[0]
            utils.logger.info("[CDPBrowserManager] Using existing browser context")
        else:
            # Create new context
            context_options = {
                "viewport": {"width": 1920, "height": 1080},
                "accept_downloads": True,
            }

            # Set user agent
            if user_agent:
                context_options["user_agent"] = user_agent
                utils.logger.info(f"[CDPBrowserManager] Setting user agent: {user_agent}")

            # Note: Proxy settings may not work in CDP mode since browser is already launched
            if playwright_proxy:
                utils.logger.warning(
                    "[CDPBrowserManager] Warning: Proxy settings may not work in CDP mode, "
                    "recommend configuring system proxy or browser proxy extension before launching browser"
                )

            browser_context = await self.browser.new_context(**context_options)
            utils.logger.info("[CDPBrowserManager] Created new browser context")

        return browser_context

    async def add_stealth_script(self, script_path: str = "libs/stealth.min.js"):
        """
        Add anti-detection script
        """
        if self.browser_context and os.path.exists(script_path):
            try:
                await self.browser_context.add_init_script(path=script_path)
                utils.logger.info(
                    f"[CDPBrowserManager] Added anti-detection script: {script_path}"
                )
            except Exception as e:
                utils.logger.warning(f"[CDPBrowserManager] Failed to add anti-detection script: {e}")

    async def add_cookies(self, cookies: list):
        """
        Add cookies
        """
        if self.browser_context:
            try:
                await self.browser_context.add_cookies(cookies)
                utils.logger.info(f"[CDPBrowserManager] Added {len(cookies)} cookies")
            except Exception as e:
                utils.logger.warning(f"[CDPBrowserManager] Failed to add cookies: {e}")

    async def get_cookies(self) -> list:
        """
        Get current cookies
        """
        if self.browser_context:
            try:
                cookies = await self.browser_context.cookies()
                return cookies
            except Exception as e:
                utils.logger.warning(f"[CDPBrowserManager] Failed to get cookies: {e}")
                return []
        return []

    async def cleanup(self, force: bool = False):
        """
        Cleanup resources

        Args:
            force: Whether to force cleanup browser process (ignoring AUTO_CLOSE_BROWSER config)
        """
        try:
            # Close browser context
            if self.browser_context:
                try:
                    # Check if context is already closed
                    # Try to get page list, if fails means already closed
                    try:
                        pages = self.browser_context.pages
                        if pages is not None:
                            await self.browser_context.close()
                            utils.logger.info("[CDPBrowserManager] Browser context closed")
                    except:
                        utils.logger.debug("[CDPBrowserManager] Browser context already closed")
                except Exception as context_error:
                    # Only log warning if error is not due to already being closed
                    error_msg = str(context_error).lower()
                    if "closed" not in error_msg and "disconnected" not in error_msg:
                        utils.logger.warning(
                            f"[CDPBrowserManager] Failed to close browser context: {context_error}"
                        )
                    else:
                        utils.logger.debug(f"[CDPBrowserManager] Browser context already closed: {context_error}")
                finally:
                    self.browser_context = None

            # Disconnect browser
            if self.browser:
                try:
                    # Check if browser is still connected
                    if self.browser.is_connected():
                        await self.browser.close()
                        utils.logger.info("[CDPBrowserManager] Browser connection disconnected")
                    else:
                        utils.logger.debug("[CDPBrowserManager] Browser connection already disconnected")
                except Exception as browser_error:
                    # Only log warning if error is not due to already being closed
                    error_msg = str(browser_error).lower()
                    if "closed" not in error_msg and "disconnected" not in error_msg:
                        utils.logger.warning(
                            f"[CDPBrowserManager] Failed to close browser connection: {browser_error}"
                        )
                    else:
                        utils.logger.debug(f"[CDPBrowserManager] Browser connection already closed: {browser_error}")
                finally:
                    self.browser = None

            # Close browser process (skip if connected to existing browser - we didn't launch it)
            if self.connect_existing or not getattr(self.profile_spec, "owned", True):
                utils.logger.info(
                    "[CDPBrowserManager] Attached to an external browser, skipping process cleanup"
                )
            elif force or self._auto_close_enabled():
                # force=True means force close, ignoring AUTO_CLOSE_BROWSER config
                # Used for handling abnormal exit or manual cleanup
                if self.launcher and self.launcher.browser_process:
                    self.launcher.cleanup()
                else:
                    utils.logger.debug("[CDPBrowserManager] No browser process to cleanup")
            else:
                utils.logger.info(
                    "[CDPBrowserManager] Browser process kept running (AUTO_CLOSE_BROWSER=False)"
                )

            # [§5.4] 释放跨进程 Profile 锁:必须在浏览器关闭/落盘之后
            self._release_profile_lock()

        except Exception as e:
            utils.logger.error(f"[CDPBrowserManager] Error during resource cleanup: {e}")
            self._release_profile_lock()

    def _auto_close_enabled(self) -> bool:
        configured = getattr(config, "EDGE_AUTO_CLOSE_BROWSER", None)
        mode = getattr(self.profile_spec, "mode", None)
        if mode in (edge_profile.SESSION_MODE_MANAGED, edge_profile.SESSION_MODE_ATTACH) and configured is not None:
            return bool(configured)
        return bool(config.AUTO_CLOSE_BROWSER)

    def is_connected(self) -> bool:
        """
        Check if connected to browser
        """
        return self.browser is not None and self.browser.is_connected()

    async def health_check(self) -> Dict[str, Any]:
        """[§5.3] 会话健康检查(脱敏),供 supervisor / 日志核对使用。"""
        payload: Dict[str, Any] = {
            "connected": self.is_connected(),
            "profile_id": self.profile_spec.profile_id,
            "session_mode": self.profile_spec.mode,
            "profile_path_label": edge_profile.profile_label(self.profile_spec.user_data_dir),
            "debug_host": self.debug_address,
            "debug_port": self.debug_port,
            "browser_pid": self.browser_pid,
        }
        if self.profile_lock is not None:
            payload["profile_lock"] = self.profile_lock.describe()
        if self.browser is not None:
            try:
                payload["contexts"] = len(self.browser.contexts)
                payload["version"] = self.browser.version
            except Exception:
                pass
        return payload

    async def get_browser_info(self) -> Dict[str, Any]:
        """
        Get browser info
        """
        if not self.browser:
            return {}

        try:
            version = self.browser.version
            contexts_count = len(self.browser.contexts)

            return {
                "version": version,
                "contexts_count": contexts_count,
                "debug_port": self.debug_port,
                "is_connected": self.is_connected(),
                "profile_id": self.profile_spec.profile_id,
                "session_mode": self.profile_spec.mode,
                "browser_name": getattr(self, "browser_name", None),
                "browser_version": getattr(self, "browser_version", None),
            }
        except Exception as e:
            utils.logger.warning(f"[CDPBrowserManager] Failed to get browser info: {e}")
            return {}
