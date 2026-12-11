"""Edge 会话管理器 / 路径解析 / 运行归属(§5.2、§5.3、Phase 2/6/8)单测。

不启动真实浏览器:只验证配置解析、模式路由、Profile 校验、锁归属与清理边界。
真机验收(实际 Edge 启动、首页登录)不在此文件。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

import config
import tools.cdp_browser as cdp_mod
from tools import edge_profile
from tools.browser_launcher import BrowserLauncher
from tools.edge_browser import EdgeBrowserManager
from tools.edge_profile import (
    EdgeNotInstalledError,
    EdgeProfileConfigError,
    ProfileSpec,
    resolve_browser_executable,
    resolve_profile_spec,
    validate_profile_spec,
)


# ---------------------------------------------------------------------------
# 配置/路径解析
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("value", [None, "", "0.0.0.0", "::", "localhost", "127.0.0.1"])
def test_debug_address_is_always_loopback(value: str | None) -> None:
    assert edge_profile.normalize_debug_address(value) == "127.0.0.1"


@pytest.mark.parametrize("value", ["192.168.1.20", "10.0.0.5", "example.com"])
def test_non_loopback_debug_address_is_rejected(value: str) -> None:
    with pytest.raises(EdgeProfileConfigError):
        edge_profile.normalize_debug_address(value)


def test_invalid_session_mode_is_rejected(monkeypatch) -> None:
    monkeypatch.setattr(config, "EDGE_SESSION_MODE", "shared-daily")
    with pytest.raises(EdgeProfileConfigError):
        edge_profile.session_mode()


def test_managed_mode_ignores_profile_name(monkeypatch, tmp_path: Path) -> None:
    """P0:预检(无 profile_name)与生产(profile_name=web_topic)必须同一路径。"""
    monkeypatch.setattr(config, "EDGE_SESSION_MODE", "managed")
    monkeypatch.setattr(config, "EDGE_USER_DATA_DIR", str(tmp_path / "edge"))
    precheck = resolve_profile_spec(None)
    production = resolve_profile_spec("web_topic")
    assert precheck.user_data_dir == production.user_data_dir
    assert precheck.profile_id == production.profile_id == "edge-managed"
    assert precheck.owned is True and production.owned is True


def test_isolated_mode_keeps_per_platform_split(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(config, "EDGE_SESSION_MODE", "isolated")
    monkeypatch.setattr(config, "PLATFORM", "xhs")
    monkeypatch.setattr(cdp_mod, "_resolve_browser_data_root", lambda: str(tmp_path))
    precheck = resolve_profile_spec(None)
    production = resolve_profile_spec("web_topic")
    assert precheck.user_data_dir.name == "cdp_xhs_user_data_dir"
    assert production.user_data_dir.name == "cdp_web_topic_user_data_dir"
    assert precheck.profile_id == "isolated-xhs"


def test_attach_mode_is_not_owned(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(config, "EDGE_SESSION_MODE", "attach")
    monkeypatch.setattr(config, "EDGE_USER_DATA_DIR", str(tmp_path / "edge"))
    spec = resolve_profile_spec(None)
    assert spec.mode == "attach"
    assert spec.owned is False
    assert spec.profile_id == "edge-attach"


def test_validate_rejects_daily_edge_default_profile(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(edge_profile, "daily_edge_user_data_dir", lambda: tmp_path / "daily")
    spec = ProfileSpec(
        profile_id="edge-managed",
        mode="managed",
        user_data_dir=tmp_path / "daily",
        profile_directory="Default",
        owned=True,
    )
    with pytest.raises(EdgeProfileConfigError) as excinfo:
        validate_profile_spec(spec)
    assert "日常 Edge 默认 Profile" in str(excinfo.value)


def test_validate_rejects_file_path_and_bad_profile_directory(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(edge_profile, "daily_edge_user_data_dir", lambda: None)
    file_path = tmp_path / "not-a-dir"
    file_path.write_text("x", encoding="utf-8")
    with pytest.raises(EdgeProfileConfigError):
        validate_profile_spec(
            ProfileSpec("edge-managed", "managed", file_path, "Default", True)
        )
    with pytest.raises(EdgeProfileConfigError):
        validate_profile_spec(
            ProfileSpec("edge-managed", "managed", tmp_path / "edge", "../escape", True)
        )


# ---------------------------------------------------------------------------
# 浏览器可执行文件解析(§5.2)
# ---------------------------------------------------------------------------
def test_edge_mode_fails_explicitly_without_edge(monkeypatch) -> None:
    monkeypatch.setattr(edge_profile, "edge_candidate_paths", lambda: [])
    monkeypatch.setattr(config, "CUSTOM_BROWSER_PATH", "")
    with pytest.raises(EdgeNotInstalledError):
        resolve_browser_executable("edge")
    # 明确失败,不静默回退 Chrome
    assert True


def test_edge_mode_picks_edge_not_chrome(monkeypatch, tmp_path: Path) -> None:
    edge_exe = tmp_path / "msedge.exe"
    edge_exe.write_text("", encoding="utf-8")
    chrome_exe = tmp_path / "chrome.exe"
    chrome_exe.write_text("", encoding="utf-8")
    monkeypatch.setattr(edge_profile, "edge_candidate_paths", lambda: [str(edge_exe)])
    monkeypatch.setattr(config, "CUSTOM_BROWSER_PATH", "")
    assert resolve_browser_executable("edge") == str(edge_exe)
    # auto 模式仍按调用方给的检测顺序(旧行为可保留)
    assert (
        resolve_browser_executable("auto", fallback_paths=[str(chrome_exe), str(edge_exe)])
        == str(chrome_exe)
    )


def test_edge_mode_rejects_non_edge_custom_path(monkeypatch, tmp_path: Path) -> None:
    chrome_exe = tmp_path / "chrome.exe"
    chrome_exe.write_text("", encoding="utf-8")
    monkeypatch.setattr(config, "CUSTOM_BROWSER_PATH", str(chrome_exe))
    with pytest.raises(EdgeProfileConfigError):
        resolve_browser_executable("edge")


def test_launcher_detects_edge_path(monkeypatch, tmp_path: Path) -> None:
    edge_exe = tmp_path / "msedge.exe"
    edge_exe.write_text("", encoding="utf-8")
    monkeypatch.setattr(edge_profile, "edge_candidate_paths", lambda: [str(tmp_path / "missing"), str(edge_exe)])
    assert BrowserLauncher().detect_edge_path() == str(edge_exe)


# ---------------------------------------------------------------------------
# EdgeBrowserManager:模式路由 / 锁 / 清理边界
# ---------------------------------------------------------------------------
def test_legacy_connect_existing_maps_to_attach_mode(monkeypatch, tmp_path: Path) -> None:
    """旧配置 CDP_CONNECT_EXISTING=True 的语义是"连已有调试浏览器" → attach。"""
    monkeypatch.setattr(config, "EDGE_SESSION_MODE", "managed")
    monkeypatch.setattr(config, "CDP_CONNECT_EXISTING", True)
    monkeypatch.setattr(config, "EDGE_USER_DATA_DIR", str(tmp_path / "edge"))
    assert edge_profile.session_mode() == "attach"
    manager = EdgeBrowserManager(profile_name="web_topic")
    assert manager.attach is True
    assert manager.connect_existing is True


def test_managed_mode_never_attaches_with_default_config(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(config, "EDGE_SESSION_MODE", "managed")
    monkeypatch.setattr(config, "CDP_CONNECT_EXISTING", False)
    monkeypatch.setattr(config, "EDGE_USER_DATA_DIR", str(tmp_path / "edge"))
    manager = EdgeBrowserManager(profile_name="web_topic")
    assert manager.attach is False
    assert manager.connect_existing is False


def test_managed_manager_acquires_and_releases_profile_lock(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(config, "EDGE_SESSION_MODE", "managed")
    monkeypatch.setattr(config, "EDGE_USER_DATA_DIR", str(tmp_path / "edge"))
    monkeypatch.setattr(config, "EDGE_PROFILE_LOCK_TIMEOUT", 1)
    manager = EdgeBrowserManager(profile_name="web_topic", session_id="sess-1")
    manager._acquire_profile_lock()
    lock_file = manager.profile_lock.lock_path
    assert lock_file.exists()
    manager._release_profile_lock()
    assert not lock_file.exists()


def test_attach_mode_never_acquires_lock_or_kills_process(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(config, "EDGE_SESSION_MODE", "attach")
    monkeypatch.setattr(config, "EDGE_USER_DATA_DIR", str(tmp_path / "edge"))
    manager = EdgeBrowserManager()
    assert manager.attach is True
    assert manager.connect_existing is True
    manager._acquire_profile_lock()  # no-op
    assert manager.profile_lock is None

    manager.launcher = __import__("unittest.mock", fromlist=["MagicMock"]).MagicMock()
    import asyncio

    asyncio.run(manager.cleanup(force=True))
    manager.launcher.cleanup.assert_not_called()
    assert manager.launcher.kill_stale_profile_browsers.call_count == 0


def test_identity_is_redacted(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(config, "EDGE_SESSION_MODE", "managed")
    monkeypatch.setattr(config, "EDGE_USER_DATA_DIR", str(tmp_path / "edge"))
    manager = EdgeBrowserManager(profile_name="web_topic")
    manager.debug_port = 9333
    identity = manager.identity()
    assert identity["profile_id"] == "edge-managed"
    assert identity["session_mode"] == "managed"
    assert "profile_path" not in identity
    # 脱敏标签不含完整路径,但保留末级目录 + 短哈希,便于比对同一 Profile
    assert "edge" in identity["profile_path_label"]
    assert str(tmp_path) not in identity["profile_path_label"]
    assert identity["cdp_host"] == "127.0.0.1"


def test_managed_cleanup_closes_owned_browser(monkeypatch, tmp_path: Path) -> None:
    from unittest.mock import AsyncMock, MagicMock

    monkeypatch.setattr(config, "EDGE_SESSION_MODE", "managed")
    monkeypatch.setattr(config, "EDGE_USER_DATA_DIR", str(tmp_path / "edge"))
    monkeypatch.setattr(config, "EDGE_PROFILE_LOCK_TIMEOUT", 1)
    monkeypatch.setattr(config, "EDGE_AUTO_CLOSE_BROWSER", True)
    manager = EdgeBrowserManager(profile_name="web_topic")
    manager.launcher = MagicMock()
    manager.launcher.browser_process = MagicMock()
    manager.browser = MagicMock()
    manager.browser.is_connected.return_value = True
    manager.browser.close = AsyncMock()
    manager.browser_context = None
    manager._acquire_profile_lock()
    lock_file = manager.profile_lock.lock_path

    import asyncio

    asyncio.run(manager.cleanup(force=True))

    manager.launcher.cleanup.assert_called_once()
    assert not lock_file.exists()


@pytest.mark.parametrize(
    ("configured", "expected"),
    [(True, True), (False, False)],
)
def test_managed_mode_honours_edge_auto_close(monkeypatch, tmp_path: Path, configured, expected) -> None:
    monkeypatch.setattr(config, "EDGE_SESSION_MODE", "managed")
    monkeypatch.setattr(config, "EDGE_USER_DATA_DIR", str(tmp_path / "edge"))
    monkeypatch.setattr(config, "EDGE_AUTO_CLOSE_BROWSER", configured)
    manager = EdgeBrowserManager(profile_name="web_topic")
    assert manager._auto_close_enabled() is expected


def test_health_check_reports_profile_and_lock(monkeypatch, tmp_path: Path) -> None:
    import asyncio

    monkeypatch.setattr(config, "EDGE_SESSION_MODE", "managed")
    monkeypatch.setattr(config, "EDGE_USER_DATA_DIR", str(tmp_path / "edge"))
    monkeypatch.setattr(config, "EDGE_PROFILE_LOCK_TIMEOUT", 1)
    manager = EdgeBrowserManager(profile_name="web_topic")
    manager.debug_port = 9333
    manager._acquire_profile_lock()
    payload = asyncio.run(manager.health_check())
    manager._release_profile_lock()

    assert payload["profile_id"] == "edge-managed"
    assert payload["debug_host"] == "127.0.0.1"
    assert payload["profile_lock"]["held"] is True
    assert payload["connected"] is False
