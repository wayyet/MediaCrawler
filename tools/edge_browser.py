# -*- coding: utf-8 -*-
"""统一 Edge 会话管理器(MC-EDGE-AUTH-20261211-01 §5.3)。

职责边界(明确不做的事):
- 不做 Cookie/登录态判定 —— 登录成功与否只由平台 client 的
  `probe_login_state()` 决定(§5.3 末段、§5.8);
- 不读取/复制/覆盖用户日常 Edge 默认 Profile(§5.7);
- attach 模式只断开 CDP,绝不关闭用户已有 Edge(§6.2/Phase 8)。

`CDPBrowserManager` 保留可用(兼容层),本类在其上补齐:
模式路由(managed/attach/isolated)、启动前 Profile 校验、跨进程 Profile 锁、
进程所有权与健康检查、脱敏诊断字段。
"""
from __future__ import annotations

from typing import Any, Dict, Optional

from playwright.async_api import BrowserContext, Playwright

import config
from tools import edge_profile, utils
from tools.cdp_browser import CDPBrowserManager


class EdgeBrowserManager(CDPBrowserManager):
    """managed/attach/isolated 三模式统一入口。"""

    def __init__(
        self,
        *,
        launch_attempts: int = 1,
        connect_existing: Optional[bool] = None,
        profile_name: Optional[str] = None,
        debug_address: Optional[str] = None,
        extra_browser_args: Optional[list[str]] = None,
        session_id: str = "",
        mode: Optional[str] = None,
    ) -> None:
        resolved_mode = mode or edge_profile.session_mode()
        if resolved_mode == edge_profile.SESSION_MODE_ATTACH:
            connect_existing = True
        elif connect_existing is None:
            connect_existing = bool(getattr(config, "CDP_CONNECT_EXISTING", False))
        super().__init__(
            launch_attempts=launch_attempts,
            connect_existing=connect_existing,
            profile_name=profile_name,
            debug_address=debug_address or str(getattr(config, "EDGE_CDP_HOST", "") or ""),
            extra_browser_args=extra_browser_args,
        )
        self.session_id = str(session_id or "")
        self.mode = resolved_mode
        # 覆盖基类按默认模式解析的结果,确保 mode 参数生效
        self.profile_spec = edge_profile.resolve_profile_spec(profile_name, mode=resolved_mode)
        self.attach = resolved_mode == edge_profile.SESSION_MODE_ATTACH

    # ---- 生命周期 --------------------------------------------------------
    async def launch_and_connect(
        self,
        playwright: Playwright,
        playwright_proxy: Optional[Dict] = None,
        user_agent: Optional[str] = None,
        headless: bool = False,
    ) -> BrowserContext:
        edge_profile.validate_profile_spec(self.profile_spec)
        context = await super().launch_and_connect(
            playwright,
            playwright_proxy=playwright_proxy,
            user_agent=user_agent,
            headless=headless,
        )
        self._log_identity()
        return context

    async def attach_to_endpoint(
        self,
        playwright: Playwright,
        endpoint: Optional[str] = None,
        playwright_proxy: Optional[Dict] = None,
        user_agent: Optional[str] = None,
    ) -> BrowserContext:
        """attach 模式:只连接用户显式授权的 CDP,不启动、不关闭任何浏览器。"""
        if endpoint:
            url = endpoint if endpoint.startswith("ws") else f"ws://{endpoint}"
            utils.logger.info(
                "[EdgeBrowserManager] Attaching to user-authorised Edge CDP on "
                f"port {self.debug_port or edge_profile.cdp_port()}"
            )
            self.browser = await playwright.chromium.connect_over_cdp(url)
            self.browser_ws_url = url
            context = await self._create_browser_context(playwright_proxy, user_agent)
            self.browser_context = context
            return context
        return await self._connect_existing_browser(
            playwright, playwright_proxy, user_agent
        )

    # ---- 诊断 ------------------------------------------------------------
    def _log_identity(self) -> None:
        fields = self.profile_spec.as_log_fields()
        utils.logger.info(
            "[EdgeBrowserManager] browser_type=%s session_mode=%s profile_id=%s "
            "profile_path=%s cdp_host=%s cdp_port=%s edge_version=%s",
            edge_profile.browser_type(),
            fields["session_mode"],
            fields["profile_id"],
            fields["profile_path"],
            self.debug_address,
            self.debug_port,
            getattr(self, "browser_version", "unknown"),
        )

    def identity(self) -> Dict[str, Any]:
        """脱敏身份信息(写入 ready/marker,禁止凭据)。"""
        return {
            "browser_type": edge_profile.browser_type(),
            "session_mode": self.profile_spec.mode,
            "profile_id": self.profile_spec.profile_id,
            "profile_path_label": edge_profile.profile_label(self.profile_spec.user_data_dir),
            "browser_pid": self.browser_pid,
            "cdp_host": self.debug_address,
            "cdp_port": self.debug_port,
        }

    async def cleanup(self, force: bool = False) -> None:
        """attach 模式只断开连接;managed 模式按配置关闭自有浏览器并释放锁。"""
        if self.attach:
            try:
                if self.browser is not None and self.browser.is_connected():
                    await self.browser.close()
            except Exception as exc:  # pragma: no cover - 断开失败仍要释放锁
                utils.logger.warning(f"[EdgeBrowserManager] Detach failed: {exc}")
            finally:
                self.browser = None
                self.browser_context = None
                self._release_profile_lock()
                utils.logger.info(
                    "[EdgeBrowserManager] attach mode: detached CDP only (Edge process kept alive)"
                )
            return
        await super().cleanup(force=force)
