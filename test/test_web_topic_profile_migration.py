from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

import config
from tools import edge_profile
from tools import web_topic_profile as profile


class _Route:
    async def fulfill(self, **kwargs: Any) -> None:
        return None


class _Page:
    def __init__(self, origin: str = "about:blank") -> None:
        self.origin = origin
        self.data: dict[str, str] = {}
        self.closed = False
        self.routes = 0
        self.gotos: list[str] = []

    async def route(self, pattern: str, handler: Any) -> None:
        self.routes += 1
        self.handler = handler

    async def goto(self, origin: str, **kwargs: Any) -> None:
        self.origin = origin
        self.gotos.append(origin)
        await self.handler(_Route())

    async def evaluate(self, script: str, arg: Any = None) -> Any:
        if script.startswith("() => Object.fromEntries"):
            return dict(self.data)
        for key, value in arg or []:
            self.data[key] = value
        return None

    async def close(self) -> None:
        self.closed = True


class _Context:
    def __init__(self, cookies: list[dict] | None = None) -> None:
        self.cookie_values = cookies or []
        self.added_cookies: list[dict] = []
        self.pages: list[_Page] = []
        self.closed = False

    async def cookies(self, urls: list[str]) -> list[dict]:
        self.requested_urls = urls
        return list(self.cookie_values)

    async def add_cookies(self, cookies: list[dict]) -> None:
        self.added_cookies.extend(cookies)

    async def new_page(self) -> _Page:
        page = _Page()
        self.pages.append(page)
        return page

    async def close(self) -> None:
        self.closed = True


class _Chromium:
    def __init__(self, context: _Context) -> None:
        self.context = context
        self.calls: list[dict] = []

    async def launch_persistent_context(self, **kwargs: Any) -> _Context:
        self.calls.append(kwargs)
        return self.context


class _Playwright:
    def __init__(self, context: _Context) -> None:
        self.chromium = _Chromium(context)


@pytest.fixture(autouse=True)
def _managed_profile(tmp_path: Path, monkeypatch):
    """所有迁移测试都落在临时专用 Profile,绝不碰真实 Edge/生产 marker。"""
    monkeypatch.setattr(config, "EDGE_SESSION_MODE", "managed")
    monkeypatch.setattr(config, "EDGE_USER_DATA_DIR", str(tmp_path / "edge_profile"))


def _marker(tmp_path: Path) -> dict:
    payload = json.loads(
        (tmp_path / "edge_profile" / profile.MIGRATION_MARKER).read_text(encoding="utf-8")
    )
    return payload


@pytest.mark.asyncio
async def test_export_snapshot_is_headless_and_reads_cookies_and_local_storage(
    tmp_path: Path,
) -> None:
    source_page = _Page("https://www.xiaohongshu.com")
    source_page.data = {"auth": "secret-local"}
    context = _Context(
        [{"name": "session", "value": "secret-cookie", "domain": ".xiaohongshu.com"}]
    )
    context.pages = [source_page]
    playwright = _Playwright(context)

    snapshot = await profile.export_platform_snapshot(
        playwright,
        platform="xhs",
        profile_path=tmp_path / "cdp_xhs_user_data_dir",
        browser_path="/fake/browser",
        timeout_seconds=5,
    )

    assert snapshot.cookies[0]["value"] == "secret-cookie"
    assert snapshot.local_storage["https://www.xiaohongshu.com"]["auth"] == "secret-local"
    assert playwright.chromium.calls[0]["headless"] is True
    assert "--no-restore-last-session" in playwright.chromium.calls[0]["args"]
    assert context.closed is True


@pytest.mark.asyncio
async def test_collect_plan_skips_missing_and_records_locked_profile(
    tmp_path: Path, monkeypatch
) -> None:
    xhs_dir = tmp_path / "xhs"
    ks_dir = tmp_path / "ks"
    xhs_dir.mkdir()
    ks_dir.mkdir()
    paths = {"xhs": [xhs_dir], "dy": [], "ks": [ks_dir], "bili": []}
    monkeypatch.setattr(
        profile, "_source_profile_paths", lambda platform, root: paths[platform]
    )

    async def fake_export(playwright: Any, *, platform: str, **kwargs: Any):
        if platform == "ks":
            raise RuntimeError("profile locked")
        return profile.PlatformSnapshot(platform="xhs", cookies=[{"name": "a"}])

    monkeypatch.setattr(profile, "export_platform_snapshot", fake_export)
    plan = await profile.collect_migration_plan(
        _Playwright(_Context()),
        project_root=str(tmp_path),
        platforms=("xhs", "dy", "ks", "bili"),
        browser_path=None,
    )

    assert plan.source_found is True
    assert set(plan.snapshots) == {"xhs"}
    assert plan.results["dy"]["snapshot_status"] == profile.SNAPSHOT_MISSING
    assert plan.results["ks"]["snapshot_status"] == profile.SNAPSHOT_FAILED
    assert plan.results["ks"]["error_types"] == ["RuntimeError"]


@pytest.mark.asyncio
async def test_apply_plan_imports_into_existing_context_and_writes_safe_marker(
    tmp_path: Path, monkeypatch
) -> None:
    snapshot = profile.PlatformSnapshot(
        platform="xhs",
        cookies=[{"name": "session", "value": "secret-cookie"}],
        local_storage={"https://www.xiaohongshu.com": {"auth": "secret-local"}},
    )
    plan = profile.MigrationPlan(
        snapshots={"xhs": snapshot},
        results={"xhs": {"snapshot_status": profile.SNAPSHOT_NOT_STARTED}},
        source_found=True,
        reason="ready",
        fingerprints={"xhs": "fp-1"},
    )
    context = _Context()

    summary = await profile.apply_migration_plan(
        context,
        plan,
        project_root=str(tmp_path),
        timeout_seconds=5,
        profile_id="edge-managed",
    )

    assert summary["performed"] is True
    assert context.added_cookies[0]["value"] == "secret-cookie"
    assert context.pages[0].data["auth"] == "secret-local"
    marker_text = (tmp_path / "edge_profile" / profile.MIGRATION_MARKER).read_text(
        encoding="utf-8"
    )
    assert "secret-cookie" not in marker_text and "secret-local" not in marker_text
    marker = profile.load_migration_marker(tmp_path / "edge_profile")
    assert marker["version"] == 2
    assert marker["profile_id"] == "edge-managed"
    entry = marker["platforms"]["xhs"]
    assert entry["snapshot_status"] == profile.SNAPSHOT_IMPORTED
    # 快照导入 != 登录成功:认证状态必须留给探针
    assert entry["auth_status"] == profile.AUTH_UNKNOWN


@pytest.mark.asyncio
async def test_zero_cookie_snapshot_is_not_marked_authenticated(
    tmp_path: Path, monkeypatch
) -> None:
    """0 Cookie 既不判迁移失败,也绝不能判认证成功(§3.3 A / §5.6 规则 5)。"""
    monkeypatch.setattr(
        profile, "_source_profile_paths", lambda platform, root: [tmp_path / "src"]
    )
    (tmp_path / "src").mkdir()

    async def empty_export(playwright: Any, *, platform: str, **kwargs: Any):
        return profile.PlatformSnapshot(platform=platform, cookies=[], local_storage={})

    monkeypatch.setattr(profile, "export_platform_snapshot", empty_export)
    plan = await profile.collect_migration_plan(
        _Playwright(_Context()),
        project_root=str(tmp_path),
        platforms=("dy",),
        browser_path=None,
    )
    await profile.apply_migration_plan(_Context(), plan, project_root=str(tmp_path))

    entry = profile.load_migration_marker(tmp_path / "edge_profile")["platforms"]["dy"]
    assert entry["snapshot_status"] == profile.SNAPSHOT_IMPORTED
    assert entry["cookie_count"] == 0
    assert entry["auth_status"] == profile.AUTH_UNKNOWN


@pytest.mark.asyncio
async def test_only_auth_verified_and_unchanged_source_skips_reexport(
    tmp_path: Path, monkeypatch
) -> None:
    """旧行为"marker 存在即跳过"被删除:只有探针认证 + 源指纹一致才跳过。"""
    monkeypatch.setattr(
        profile, "_source_profile_paths", lambda platform, root: [tmp_path / "src"]
    )
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "Preferences").write_text("{}", encoding="utf-8")
    fingerprint = profile.source_fingerprint(tmp_path / "src")

    exports: list[str] = []

    async def counting_export(playwright: Any, *, platform: str, **kwargs: Any):
        exports.append(platform)
        return profile.PlatformSnapshot(platform=platform, cookies=[{"name": "a"}])

    monkeypatch.setattr(profile, "export_platform_snapshot", counting_export)

    plan = await profile.collect_migration_plan(
        _Playwright(_Context()), project_root=str(tmp_path), platforms=("xhs",), browser_path=None
    )
    await profile.apply_migration_plan(_Context(), plan, project_root=str(tmp_path))
    profile.record_auth_result(
        "xhs", "LOGGED_IN", project_root=str(tmp_path), profile_id="edge-managed"
    )

    again = await profile.collect_migration_plan(
        _Playwright(_Context()), project_root=str(tmp_path), platforms=("xhs",), browser_path=None
    )
    assert again.skipped == {"xhs": "auth_verified_and_source_unchanged"}
    assert exports == ["xhs"]  # 第二次不再导出快照

    # 源 Profile 变化(新增登录数据)后必须允许补迁移
    (tmp_path / "src" / "Preferences").write_text('{"changed": 1}', encoding="utf-8")
    changed = await profile.collect_migration_plan(
        _Playwright(_Context()), project_root=str(tmp_path), platforms=("xhs",), browser_path=None
    )
    assert changed.skipped == {}
    assert "xhs" in changed.snapshots
    assert changed.fingerprints["xhs"] != fingerprint


@pytest.mark.asyncio
async def test_legacy_v1_marker_zero_cookie_is_rechecked(tmp_path: Path, monkeypatch) -> None:
    """历史 v1 marker(0 Cookie 也写 migrated)不得被当作成功。"""
    target = tmp_path / "edge_profile"
    target.mkdir(parents=True)
    (target / profile.LEGACY_MIGRATION_MARKER).write_text(
        json.dumps({"version": 1, "platforms": {"dy": {"status": "migrated", "cookies": 0}}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        profile, "_source_profile_paths", lambda platform, root: [tmp_path / "src"]
    )
    (tmp_path / "src").mkdir()

    async def counting_export(playwright: Any, *, platform: str, **kwargs: Any):
        return profile.PlatformSnapshot(platform=platform, cookies=[{"name": "a"}])

    monkeypatch.setattr(profile, "export_platform_snapshot", counting_export)
    plan = await profile.collect_migration_plan(
        _Playwright(_Context()), project_root=str(tmp_path), platforms=("dy",), browser_path=None
    )
    assert "dy" in plan.snapshots
    assert plan.skipped == {}


@pytest.mark.asyncio
async def test_partial_failure_keeps_other_platform_verified_state(
    tmp_path: Path, monkeypatch
) -> None:
    """xhs 成功、dy 失败时只重试 dy,且不得覆盖 xhs 的已验证状态(§5.6 规则 3/9)。"""
    monkeypatch.setattr(
        profile, "_source_profile_paths", lambda platform, root: [tmp_path / "src"]
    )
    (tmp_path / "src").mkdir()
    # 指纹需可计算(源无任何可统计条目时一律不跳过,保守重新校验)
    (tmp_path / "src" / "Preferences").write_text("{}", encoding="utf-8")

    async def export_ok(playwright: Any, *, platform: str, **kwargs: Any):
        if platform == "dy":
            raise RuntimeError("locked")
        return profile.PlatformSnapshot(platform=platform, cookies=[{"name": "a"}])

    monkeypatch.setattr(profile, "export_platform_snapshot", export_ok)
    plan = await profile.collect_migration_plan(
        _Playwright(_Context()),
        project_root=str(tmp_path),
        platforms=("xhs", "dy"),
        browser_path=None,
    )
    await profile.apply_migration_plan(_Context(), plan, project_root=str(tmp_path))
    profile.record_auth_result(
        "xhs", "LOGGED_IN", project_root=str(tmp_path), profile_id="edge-managed"
    )

    marker = profile.load_migration_marker(tmp_path / "edge_profile")
    assert marker["platforms"]["xhs"]["auth_status"] == profile.AUTH_VERIFIED
    assert marker["platforms"]["dy"]["snapshot_status"] == profile.SNAPSHOT_FAILED

    retry = await profile.collect_migration_plan(
        _Playwright(_Context()),
        project_root=str(tmp_path),
        platforms=("xhs", "dy"),
        browser_path=None,
    )
    assert retry.skipped == {"xhs": "auth_verified_and_source_unchanged"}
    # dy 只重试自己,且仍失败 → attempts 累加,不会把 xhs 一起重来
    assert retry.results["dy"]["snapshot_status"] == profile.SNAPSHOT_FAILED
    assert retry.results["dy"]["attempts"] == 2
    await profile.apply_migration_plan(_Context(), retry, project_root=str(tmp_path))
    marker = profile.load_migration_marker(tmp_path / "edge_profile")
    assert marker["platforms"]["xhs"]["auth_status"] == profile.AUTH_VERIFIED


@pytest.mark.asyncio
async def test_verify_failure_is_not_recorded_as_verified(tmp_path: Path, monkeypatch) -> None:
    snapshot = profile.PlatformSnapshot(platform="xhs", cookies=[{"name": "a"}])
    plan = profile.MigrationPlan(
        snapshots={"xhs": snapshot}, source_found=True, reason="ready", fingerprints={"xhs": "f"}
    )

    async def verify(platform: str) -> tuple[str, str]:
        raise RuntimeError("network down")

    summary = await profile.apply_migration_plan(
        _Context(), plan, project_root=str(tmp_path), verify=verify
    )

    assert summary["performed"] is True
    entry = profile.load_migration_marker(tmp_path / "edge_profile")["platforms"]["xhs"]
    assert entry["auth_status"] == profile.AUTH_CHECK_ERROR


def test_record_auth_result_maps_probe_states(tmp_path: Path) -> None:
    profile.record_auth_result("xhs", "LOGGED_IN", project_root=str(tmp_path))
    assert (
        profile.load_migration_marker(tmp_path / "edge_profile")["platforms"]["xhs"]["auth_status"]
        == profile.AUTH_VERIFIED
    )
    profile.record_auth_result("xhs", "NOT_LOGGED_IN", project_root=str(tmp_path))
    assert (
        profile.load_migration_marker(tmp_path / "edge_profile")["platforms"]["xhs"]["auth_status"]
        == profile.AUTH_REQUIRED
    )
    profile.record_auth_result("xhs", "CHECK_ERROR", project_root=str(tmp_path))
    entry = profile.load_migration_marker(tmp_path / "edge_profile")["platforms"]["xhs"]
    assert entry["auth_status"] == profile.AUTH_CHECK_ERROR
    assert entry["verified_at"] is None


@pytest.mark.asyncio
async def test_no_source_profiles_does_not_write_marker(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(profile, "_source_profile_paths", lambda platform, root: [])

    plan = await profile.collect_migration_plan(
        _Playwright(_Context()),
        project_root=str(tmp_path),
        platforms=("xhs",),
        browser_path=None,
    )
    summary = await profile.apply_migration_plan(
        _Context(), plan, project_root=str(tmp_path)
    )

    assert summary["reason"] == "no_source_profiles"
    assert not (tmp_path / "edge_profile" / profile.MIGRATION_MARKER).exists()


def test_shared_profile_path_follows_unified_resolution(tmp_path: Path, monkeypatch) -> None:
    """迁移目标 = 当前会话 Profile;预检与生产因此落在同一路径(§Phase 1)。"""
    monkeypatch.setattr(config, "EDGE_USER_DATA_DIR", str(tmp_path / "edge"))
    assert profile.shared_profile_path(str(tmp_path)) == edge_profile.resolve_profile_spec(
        profile.PROFILE_NAME
    ).user_data_dir

    monkeypatch.setattr(config, "EDGE_SESSION_MODE", "isolated")
    monkeypatch.setattr(
        profile, "_legacy_profile_root", lambda root: tmp_path
    )
    monkeypatch.setattr(
        "tools.cdp_browser._resolve_browser_data_root", lambda: str(tmp_path)
    )
    assert profile.shared_profile_path(str(tmp_path)).name == profile.PROFILE_DIR_NAME


@pytest.mark.parametrize(
    "platform_entry",
    [
        {"snapshot_status": profile.SNAPSHOT_IMPORTED, "auth_status": profile.AUTH_REQUIRED},
        {"snapshot_status": profile.SNAPSHOT_FAILED, "auth_status": profile.AUTH_CHECK_ERROR},
    ],
)
def test_should_skip_requires_verified_auth(platform_entry: dict) -> None:
    entry = profile._normalise_entry("xhs", {**platform_entry, "source_fingerprint": "fp"})
    assert profile._should_skip(entry, "fp") is False


def test_target_cookie_count_reads_real_sqlite_and_filters_by_host(tmp_path: Path) -> None:
    """真实 SQLite 读取:只统计目标平台域名,不读 Cookie 值;库缺失返回 None。"""
    import sqlite3

    jar = tmp_path / "Default" / "Network"
    jar.mkdir(parents=True)
    con = sqlite3.connect(jar / "Cookies")
    con.execute("CREATE TABLE cookies (host_key TEXT, name TEXT, value TEXT)")
    con.executemany(
        "INSERT INTO cookies VALUES (?, ?, ?)",
        [
            (".xiaohongshu.com", "web_session", "secret-value"),
            ("www.xiaohongshu.com", "a1", "secret-value-2"),
            (".douyin.com", "sessionid", "other-platform"),
        ],
    )
    con.commit()
    con.close()

    assert profile._target_profile_cookie_count(tmp_path, "xhs") == 2
    assert profile._target_profile_cookie_count(tmp_path, "dy") == 1
    assert profile._target_profile_cookie_count(tmp_path, "ks") == 0
    assert profile._target_profile_cookie_count(tmp_path / "missing", "xhs") is None


def test_should_skip_rejects_verified_entry_when_target_cookies_cleared() -> None:
    """残余 gap:marker=verified 但目标 Profile 该平台 0 Cookie → 必须重迁。

    典型场景:taskkill /F 强杀丢弃抖音会话 Cookie,源指纹未变,v2 旧逻辑仍跳过,
    人工关卡显示"已登录"却实际未登录。传入 target_cookie_count=0 后不得跳过。
    """
    entry = profile._normalise_entry(
        "xhs",
        {
            "snapshot_status": profile.SNAPSHOT_IMPORTED,
            "auth_status": profile.AUTH_VERIFIED,
            "source_fingerprint": "fp",
        },
    )
    assert profile._should_skip(entry, "fp", target_cookie_count=0) is False
    assert profile._should_skip(entry, "fp", target_cookie_count=3) is True
    # None 保持旧调用语义(调用方不做目标维度校验)
    assert profile._should_skip(entry, "fp") is True


@pytest.mark.asyncio
async def test_collect_invalidates_verified_when_target_cookie_jar_empty(
    tmp_path: Path, monkeypatch
) -> None:
    """端到端:目标 Cookie 被清空时重采,并把 auth_verified 降级为 unknown。"""
    monkeypatch.setattr(
        profile, "_source_profile_paths", lambda platform, root: [tmp_path / "src"]
    )
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "Preferences").write_text("{}", encoding="utf-8")

    async def counting_export(playwright: Any, *, platform: str, **kwargs: Any):
        return profile.PlatformSnapshot(platform=platform, cookies=[{"name": "a"}])

    monkeypatch.setattr(profile, "export_platform_snapshot", counting_export)

    # 先建立"已验证 + 源指纹一致"的基线 marker
    first = await profile.collect_migration_plan(
        _Playwright(_Context()), project_root=str(tmp_path), platforms=("xhs",), browser_path=None
    )
    await profile.apply_migration_plan(_Context(), first, project_root=str(tmp_path))
    profile.record_auth_result(
        "xhs", "LOGGED_IN", project_root=str(tmp_path), profile_id="edge-managed"
    )

    # 目标 Profile 的 Cookie 库存在但该平台 0 条(模拟被清空)
    monkeypatch.setattr(profile, "_target_profile_cookie_count", lambda dir, platform: 0)
    second = await profile.collect_migration_plan(
        _Playwright(_Context()), project_root=str(tmp_path), platforms=("xhs",), browser_path=None
    )

    assert "xhs" in second.snapshots  # 不再跳过,重新采集源快照
    assert second.skipped == {}
    entry = second.results["xhs"]
    assert entry["auth_status"] == profile.AUTH_UNKNOWN
    assert entry["stale_reason"] == "target_profile_cookies_cleared"

    await profile.apply_migration_plan(_Context(), second, project_root=str(tmp_path))
    persisted = profile.load_migration_marker(tmp_path / "edge_profile")["platforms"]["xhs"]
    assert persisted["auth_status"] == profile.AUTH_UNKNOWN  # 失效已落盘
    assert persisted["verified_at"] is None
