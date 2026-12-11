# -*- coding: utf-8 -*-
from unittest.mock import AsyncMock, MagicMock

import pytest

import config
import tools.cdp_browser as cdp_mod
from tools.cdp_browser import CDPBrowserManager


@pytest.mark.asyncio
async def test_existing_browser_connects_directly_to_devtools_browser(monkeypatch):
    monkeypatch.setattr(config, "CDP_CONNECT_EXISTING", True)
    monkeypatch.setattr(config, "BROWSER_LAUNCH_TIMEOUT", 60)

    manager = CDPBrowserManager()
    manager.debug_port = 9222
    manager._get_browser_websocket_url = AsyncMock(  # type: ignore[method-assign]
        side_effect=AssertionError("existing browser mode must not call /json/version")
    )

    browser = MagicMock()
    browser.is_connected.return_value = True
    browser.contexts = []

    playwright = MagicMock()
    playwright.chromium.connect_over_cdp = AsyncMock(return_value=browser)

    await manager._connect_via_cdp(playwright)

    playwright.chromium.connect_over_cdp.assert_awaited_once_with(
        "ws://127.0.0.1:9222/devtools/browser",
        timeout=60000,
    )


@pytest.mark.asyncio
async def test_existing_browser_falls_back_to_discovered_websocket_url(monkeypatch):
    monkeypatch.setattr(config, "CDP_CONNECT_EXISTING", True)
    monkeypatch.setattr(config, "BROWSER_LAUNCH_TIMEOUT", 60)

    manager = CDPBrowserManager()
    manager.debug_port = 9222
    manager._get_browser_websocket_url = AsyncMock(  # type: ignore[method-assign]
        return_value="ws://127.0.0.1:9222/devtools/browser/generated-id"
    )

    browser = MagicMock()
    browser.is_connected.return_value = True
    browser.contexts = []

    playwright = MagicMock()
    playwright.chromium.connect_over_cdp = AsyncMock(
        side_effect=[RuntimeError("direct websocket failed"), browser]
    )

    await manager._connect_via_cdp(playwright)

    manager._get_browser_websocket_url.assert_awaited_once_with(9222)
    assert playwright.chromium.connect_over_cdp.await_args_list[0].args == (
        "ws://127.0.0.1:9222/devtools/browser",
    )
    assert playwright.chromium.connect_over_cdp.await_args_list[0].kwargs == {
        "timeout": 60000,
    }
    assert playwright.chromium.connect_over_cdp.await_args_list[1].args == (
        "ws://127.0.0.1:9222/devtools/browser/generated-id",
    )
    assert playwright.chromium.connect_over_cdp.await_args_list[1].kwargs == {
        "timeout": 60000,
    }


@pytest.mark.asyncio
async def test_launched_browser_uses_discovered_websocket_url(monkeypatch):
    monkeypatch.setattr(config, "CDP_CONNECT_EXISTING", False)

    manager = CDPBrowserManager()
    manager.debug_port = 9223
    manager._get_browser_websocket_url = AsyncMock(  # type: ignore[method-assign]
        return_value="ws://127.0.0.1:9223/devtools/browser/generated-id"
    )

    browser = MagicMock()
    browser.is_connected.return_value = True
    browser.contexts = []

    playwright = MagicMock()
    playwright.chromium.connect_over_cdp = AsyncMock(return_value=browser)

    await manager._connect_via_cdp(playwright)

    manager._get_browser_websocket_url.assert_awaited_once_with(9223)
    playwright.chromium.connect_over_cdp.assert_awaited_once_with(
        "ws://127.0.0.1:9223/devtools/browser/generated-id"
    )


def test_default_manager_keeps_legacy_launch_contract(monkeypatch):
    monkeypatch.setattr(config, "CDP_CONNECT_EXISTING", False)
    manager = CDPBrowserManager()
    assert manager.launch_attempts == 2
    assert manager.profile_name is None
    # [MC-EDGE-AUTH-20261211-01 §5.1] 通用管理器旧默认 0.0.0.0 一律收敛到回环
    assert manager.debug_address == "127.0.0.1"
    assert manager.extra_browser_args == ()
    monkeypatch.setattr(config, "CDP_CONNECT_EXISTING", True)
    assert manager.connect_existing is True


def test_loopback_is_forced_even_if_config_says_wildcard(monkeypatch):
    monkeypatch.setattr(config, "EDGE_CDP_HOST", "0.0.0.0")
    manager = CDPBrowserManager(debug_address="0.0.0.0")
    assert manager.debug_address == "127.0.0.1"


@pytest.mark.asyncio
async def test_session_manager_launches_once_with_shared_profile_and_loopback(
    monkeypatch, tmp_path
):
    """managed(默认)模式:预检与生产共用同一个专用 Edge User Data 根。"""
    from tools import edge_profile

    monkeypatch.setattr(config, "SAVE_LOGIN_STATE", True)
    monkeypatch.setattr(config, "BROWSER_LAUNCH_TIMEOUT", 1)
    monkeypatch.setattr(config, "EDGE_SESSION_MODE", "managed")
    monkeypatch.setattr(config, "EDGE_USER_DATA_DIR", str(tmp_path / "edge"))
    monkeypatch.setattr(cdp_mod.asyncio, "sleep", AsyncMock())
    manager = CDPBrowserManager(
        launch_attempts=1,
        connect_existing=False,
        profile_name="web_topic",
        debug_address="127.0.0.1",
        extra_browser_args=("--no-restore-last-session", "about:blank"),
    )
    manager.debug_port = 9222
    manager._get_browser_path = AsyncMock(return_value="/fake/browser")
    manager._test_cdp_connection = AsyncMock(return_value=True)
    manager.launcher = MagicMock()
    manager.launcher.find_available_port.return_value = 9333
    manager.launcher.wait_for_browser_ready.return_value = True

    await manager._launch_browser("/fake/browser", headless=False)

    assert manager.profile_spec.profile_id == "edge-managed"
    manager.launcher.launch_browser.assert_called_once_with(
        browser_path="/fake/browser",
        debug_port=9222,
        headless=False,
        user_data_dir=str(tmp_path / "edge"),
        debug_address="127.0.0.1",
        profile_directory="Default",
        extra_args=["--no-restore-last-session", "about:blank"],
    )
    assert edge_profile.profile_label(tmp_path / "edge")


@pytest.mark.asyncio
async def test_isolated_mode_keeps_legacy_per_platform_profile(monkeypatch, tmp_path):
    """显式 isolated 回退:仍按 cdp_<name>_user_data_dir 拼路径(旧行为可回滚)。"""
    monkeypatch.setattr(config, "SAVE_LOGIN_STATE", True)
    monkeypatch.setattr(config, "BROWSER_LAUNCH_TIMEOUT", 1)
    monkeypatch.setattr(config, "EDGE_SESSION_MODE", "isolated")
    monkeypatch.setattr(cdp_mod, "_resolve_browser_data_root", lambda: str(tmp_path))
    monkeypatch.setattr(cdp_mod.asyncio, "sleep", AsyncMock())
    manager = CDPBrowserManager(
        launch_attempts=1, connect_existing=False, profile_name="web_topic"
    )
    manager.debug_port = 9222
    manager._get_browser_path = AsyncMock(return_value="/fake/browser")
    manager._test_cdp_connection = AsyncMock(return_value=True)
    manager.launcher = MagicMock()
    manager.launcher.find_available_port.return_value = 9333
    manager.launcher.wait_for_browser_ready.return_value = True

    await manager._launch_browser("/fake/browser", headless=False)

    assert manager.profile_spec.user_data_dir == tmp_path / "cdp_web_topic_user_data_dir"
    kwargs = manager.launcher.launch_browser.call_args.kwargs
    assert kwargs["user_data_dir"] == str(tmp_path / "cdp_web_topic_user_data_dir")
    assert kwargs["debug_address"] == "127.0.0.1"
