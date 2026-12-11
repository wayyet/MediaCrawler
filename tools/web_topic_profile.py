from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

from tools.cdp_browser import _resolve_browser_data_root

PROFILE_NAME = "web_topic"
PROFILE_DIR_NAME = f"cdp_{PROFILE_NAME}_user_data_dir"
MIGRATION_VERSION = 1
MIGRATION_MARKER = ".web_topic_profile_migration_v1.json"
PLATFORMS = ("xhs", "dy", "ks", "bili")

PLATFORM_URLS: dict[str, tuple[str, ...]] = {
    "xhs": ("https://www.xiaohongshu.com", "https://www.rednote.com"),
    "dy": (
        "https://www.douyin.com",
        "https://douyin.com",
        "https://creator.douyin.com",
        "https://douhot.douyin.com",
        "https://live.douyin.com",
    ),
    "ks": ("https://www.kuaishou.com",),
    "bili": ("https://www.bilibili.com",),
}


@dataclass
class PlatformSnapshot:
    platform: str
    cookies: list[dict[str, Any]] = field(default_factory=list)
    local_storage: dict[str, dict[str, str]] = field(default_factory=dict)


@dataclass
class MigrationPlan:
    snapshots: dict[str, PlatformSnapshot] = field(default_factory=dict)
    results: dict[str, Any] = field(default_factory=dict)
    source_found: bool = False
    reason: str = "no_source_profiles"


def shared_profile_path(project_root: str) -> Path:
    return Path(_resolve_browser_data_root()) / PROFILE_DIR_NAME


def _legacy_profile_root(project_root: str) -> Path:
    return Path(project_root).expanduser().resolve() / "browser_data"


def _source_profile_paths(platform: str, project_root: str) -> list[Path]:
    name = f"cdp_{platform}_user_data_dir"
    roots = [Path(_resolve_browser_data_root()), _legacy_profile_root(project_root)]
    paths: list[Path] = []
    for root in roots:
        path = root / name
        if path not in paths:
            paths.append(path)
    return paths


def _marker_path(profile_dir: Path) -> Path:
    return profile_dir / MIGRATION_MARKER


def load_migration_marker(profile_dir: Path) -> Optional[dict[str, Any]]:
    try:
        payload = json.loads(_marker_path(profile_dir).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict) or payload.get("version") != MIGRATION_VERSION:
        return None
    if not isinstance(payload.get("platforms"), dict):
        return None
    return payload


def _write_migration_marker(profile_dir: Path, platforms: dict[str, Any]) -> None:
    profile_dir.mkdir(parents=True, exist_ok=True)
    payload = {"version": MIGRATION_VERSION, "platforms": platforms}
    marker = _marker_path(profile_dir)
    temporary = marker.with_suffix(".tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, sort_keys=True), encoding="utf-8"
    )
    temporary.replace(marker)


def _origin(url: str) -> str:
    parsed = urlsplit(url)
    return f"{parsed.scheme}://{parsed.netloc}"


async def _fulfill_blank(route: Any) -> None:
    await route.fulfill(
        status=200,
        content_type="text/html; charset=utf-8",
        body="<!doctype html><html><body></body></html>",
    )


async def _read_local_storage(
    page: Any, origin: str, timeout_ms: int
) -> dict[str, str]:
    try:
        await page.route("**/*", _fulfill_blank)
        await page.goto(origin, wait_until="domcontentloaded", timeout=timeout_ms)
        value = await page.evaluate(
            "() => Object.fromEntries(Object.entries(window.localStorage))"
        )
    except Exception:
        return {}
    if not isinstance(value, dict):
        return {}
    return {
        str(key): str(item)
        for key, item in value.items()
        if isinstance(key, str) and isinstance(item, str)
    }


async def export_platform_snapshot(
    playwright: Any,
    *,
    platform: str,
    profile_path: Path,
    browser_path: Optional[str],
    timeout_seconds: int,
) -> PlatformSnapshot:
    if platform not in PLATFORMS:
        raise ValueError(f"unsupported platform: {platform!r}")
    timeout_ms = max(int(timeout_seconds), 1) * 1000
    kwargs: dict[str, Any] = {
        "user_data_dir": str(profile_path),
        "headless": True,
        "viewport": {"width": 1280, "height": 720},
        "accept_downloads": False,
        "timeout": timeout_ms,
        "args": ["--no-first-run", "--no-default-browser-check", "--no-restore-last-session"],
    }
    if browser_path:
        kwargs["executable_path"] = browser_path
    if os.environ.get("MC_CDP_ALLOW_SYSTEM_PROXY", "").strip() not in (
        "1",
        "true",
        "True",
    ):
        kwargs["args"].append("--no-proxy-server")

    context = await playwright.chromium.launch_persistent_context(**kwargs)
    try:
        urls = PLATFORM_URLS[platform]
        cookies = await context.cookies(urls=list(urls))
        local_storage: dict[str, dict[str, str]] = {}
        pages = list(context.pages)
        page = pages[0] if pages else await context.new_page()
        for extra in pages[1:]:
            await extra.close()
        for url in urls:
            origin = _origin(url)
            if origin in local_storage:
                continue
            values = await _read_local_storage(page, origin, timeout_ms)
            if values:
                local_storage[origin] = values
        return PlatformSnapshot(
            platform=platform,
            cookies=cookies if isinstance(cookies, list) else [],
            local_storage=local_storage,
        )
    finally:
        await context.close()


async def _import_local_storage(
    context: Any, snapshot: PlatformSnapshot, timeout_ms: int
) -> None:
    for origin, values in snapshot.local_storage.items():
        if not values:
            continue
        page = await context.new_page()
        try:
            await _read_local_storage(page, origin, timeout_ms)
            await page.evaluate(
                "entries => { for (const [key, value] of entries) "
                "window.localStorage.setItem(key, value); }",
                list(values.items()),
            )
        finally:
            await page.close()


async def import_platform_snapshot(
    context: Any,
    snapshot: PlatformSnapshot,
    *,
    timeout_seconds: int,
) -> None:
    if snapshot.cookies:
        await context.add_cookies(snapshot.cookies)
    await _import_local_storage(context, snapshot, max(int(timeout_seconds), 1) * 1000)


async def collect_migration_plan(
    playwright: Any,
    *,
    project_root: str,
    platforms: tuple[str, ...],
    browser_path: Optional[str],
    timeout_seconds: int = 30,
    force: bool = False,
) -> MigrationPlan:
    if not force:
        marker = load_migration_marker(shared_profile_path(project_root))
        if marker is not None:
            return MigrationPlan(
                results=marker["platforms"],
                reason="already_migrated",
            )

    snapshots: dict[str, PlatformSnapshot] = {}
    results: dict[str, Any] = {}
    source_found = False
    for platform in platforms:
        candidates = [
            path
            for path in _source_profile_paths(platform, project_root)
            if path.is_dir()
        ]
        if not candidates:
            results[platform] = {
                "status": "missing",
                "cookies": 0,
                "local_storage_origins": 0,
            }
            continue
        source_found = True
        errors: list[str] = []
        for candidate in candidates:
            try:
                snapshots[platform] = await export_platform_snapshot(
                    playwright,
                    platform=platform,
                    profile_path=candidate,
                    browser_path=browser_path,
                    timeout_seconds=timeout_seconds,
                )
                break
            except Exception as exc:
                errors.append(type(exc).__name__)
        if platform not in snapshots:
            results[platform] = {
                "status": "failed",
                "error_types": errors[-3:],
                "cookies": 0,
                "local_storage_origins": 0,
            }

    return MigrationPlan(
        snapshots=snapshots,
        results=results,
        source_found=source_found,
        reason="ready" if source_found else "no_source_profiles",
    )


async def apply_migration_plan(
    context: Any,
    plan: MigrationPlan,
    *,
    project_root: str,
    timeout_seconds: int = 30,
) -> dict[str, Any]:
    if not plan.source_found:
        return {
            "performed": False,
            "reason": plan.reason,
            "platforms": plan.results,
        }

    for platform, snapshot in plan.snapshots.items():
        try:
            await import_platform_snapshot(
                context, snapshot, timeout_seconds=timeout_seconds
            )
            plan.results[platform] = {
                "status": "migrated",
                "cookies": len(snapshot.cookies),
                "local_storage_origins": len(snapshot.local_storage),
            }
        except Exception as exc:
            plan.results[platform] = {
                "status": "failed",
                "error_types": [type(exc).__name__],
                "cookies": 0,
                "local_storage_origins": 0,
            }

    _write_migration_marker(shared_profile_path(project_root), plan.results)
    return {
        "performed": True,
        "reason": "migrated",
        "platforms": plan.results,
    }
