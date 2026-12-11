from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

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
    assert plan.results["dy"]["status"] == "missing"
    assert plan.results["ks"]["status"] == "failed"
    assert plan.results["ks"]["error_types"] == ["RuntimeError"]


@pytest.mark.asyncio
async def test_apply_plan_imports_into_existing_context_and_writes_safe_marker(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(profile, "shared_profile_path", lambda root: tmp_path / "shared")
    snapshot = profile.PlatformSnapshot(
        platform="xhs",
        cookies=[{"name": "session", "value": "secret-cookie"}],
        local_storage={"https://www.xiaohongshu.com": {"auth": "secret-local"}},
    )
    plan = profile.MigrationPlan(
        snapshots={"xhs": snapshot}, source_found=True, reason="ready"
    )
    context = _Context()

    summary = await profile.apply_migration_plan(
        context, plan, project_root=str(tmp_path), timeout_seconds=5
    )

    assert summary["performed"] is True
    assert context.added_cookies[0]["value"] == "secret-cookie"
    assert context.pages[0].data["auth"] == "secret-local"
    marker_text = (tmp_path / "shared" / profile.MIGRATION_MARKER).read_text(
        encoding="utf-8"
    )
    assert "secret-cookie" not in marker_text and "secret-local" not in marker_text
    assert profile.load_migration_marker(tmp_path / "shared")["version"] == 1


@pytest.mark.asyncio
async def test_marker_prevents_second_migration(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(profile, "shared_profile_path", lambda root: tmp_path / "shared")
    profile._write_migration_marker(
        tmp_path / "shared", {"xhs": {"status": "migrated", "cookies": 1}}
    )
    monkeypatch.setattr(
        profile,
        "export_platform_snapshot",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("must not re-export")),
    )

    plan = await profile.collect_migration_plan(
        _Playwright(_Context()),
        project_root=str(tmp_path),
        platforms=("xhs",),
        browser_path=None,
    )

    assert plan.reason == "already_migrated"
    assert plan.source_found is False
    assert plan.snapshots == {}


@pytest.mark.asyncio
async def test_no_source_profiles_does_not_write_marker(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(profile, "shared_profile_path", lambda root: tmp_path / "shared")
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
    assert not (tmp_path / "shared" / profile.MIGRATION_MARKER).exists()
