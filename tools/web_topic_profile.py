from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Optional
from urllib.parse import urlsplit

from tools.cdp_browser import _resolve_browser_data_root
from tools.edge_profile import SESSION_MODE_ISOLATED, resolve_profile_spec, session_mode

PROFILE_NAME = "web_topic"
PROFILE_DIR_NAME = f"cdp_{PROFILE_NAME}_user_data_dir"

# ---- marker 版本(§5.6) -----------------------------------------------------
# v1 只记录 "文件存在 = 迁移过",0 Cookie 也会被永久当作成功 → 已废弃。
# v2 逐平台拆分 snapshot_status / auth_status,并记录源指纹,支持补迁移。
MIGRATION_VERSION = 2
MIGRATION_MARKER = ".web_topic_profile_migration_v2.json"
LEGACY_MIGRATION_MARKER = ".web_topic_profile_migration_v1.json"

# snapshot_status:仅描述"快照是否导入",不代表登录成功
SNAPSHOT_NOT_STARTED = "not_started"
SNAPSHOT_IMPORTED = "snapshot_imported"
SNAPSHOT_MISSING = "missing"
SNAPSHOT_FAILED = "migration_failed"
SNAPSHOT_SKIPPED = "skipped"

# auth_status:仅由平台 client 探针写(§3.3 A / §5.8)
AUTH_UNKNOWN = "unknown"
AUTH_VERIFIED = "auth_verified"
AUTH_REQUIRED = "auth_required"
AUTH_CHECK_ERROR = "check_error"

_PROBE_STATE_TO_AUTH = {
    "LOGGED_IN": AUTH_VERIFIED,
    "NOT_LOGGED_IN": AUTH_REQUIRED,
    "CHECK_ERROR": AUTH_CHECK_ERROR,
}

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

# 源 Profile 指纹只取稳定元数据(文件大小 + mtime),不读 Cookie 内容(§10)
_FINGERPRINT_TARGETS = (
    "Network/Cookies",
    "Network/Cookies-journal",
    "Preferences",
    "Local State",
    "Local Storage",
    "IndexedDB",
)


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
    fingerprints: dict[str, Optional[str]] = field(default_factory=dict)
    skipped: dict[str, str] = field(default_factory=dict)
    marker: dict[str, Any] = field(default_factory=dict)
    profile_id: str = ""


def shared_profile_path(project_root: str) -> Path:
    """迁移/复用的目标 Profile = 统一解析层的当前会话 Profile(§Phase 1)。

    managed 模式下它就是专用 Edge User Data 根;isolated 模式回退到
    `cdp_web_topic_user_data_dir`。两个入口共用同一函数,避免路径分裂。
    """
    return resolve_profile_spec(PROFILE_NAME).user_data_dir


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


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _marker_path(profile_dir: Path) -> Path:
    return profile_dir / MIGRATION_MARKER


def _entry(platform: str) -> dict[str, Any]:
    return {
        "platform": platform,
        "snapshot_status": SNAPSHOT_NOT_STARTED,
        "auth_status": AUTH_UNKNOWN,
        "cookie_count": 0,
        "local_storage_origin_count": 0,
        "source_fingerprint": None,
        "source_profile_label": None,
        "verified_at": None,
        "attempts": 0,
        "error_types": [],
        "updated_at": None,
        "stale_reason": None,
    }


def _normalise_entry(platform: str, raw: Any) -> dict[str, Any]:
    entry = _entry(platform)
    if isinstance(raw, dict):
        for key in entry:
            if key in raw:
                entry[key] = raw[key]
    entry["platform"] = platform
    if entry["auth_status"] not in (AUTH_UNKNOWN, AUTH_VERIFIED, AUTH_REQUIRED, AUTH_CHECK_ERROR):
        entry["auth_status"] = AUTH_UNKNOWN
    return entry


def _coerce_platforms(raw: Any) -> dict[str, Any]:
    result: dict[str, Any] = {}
    if not isinstance(raw, dict):
        return result
    for platform, entry in raw.items():
        if platform in PLATFORMS:
            result[platform] = _normalise_entry(platform, entry)
    return result


def load_migration_marker(profile_dir: Path) -> Optional[dict[str, Any]]:
    """读 v2 marker;存在 v1 时转换为"快照已迁移、认证未知"的安全视图。"""
    raw_v2 = _read_json(_marker_path(profile_dir))
    if raw_v2 is not None and raw_v2.get("version") == MIGRATION_VERSION:
        platforms = _coerce_platforms(raw_v2.get("platforms"))
        return {
            "version": MIGRATION_VERSION,
            "profile_id": raw_v2.get("profile_id"),
            "profile_path": raw_v2.get("profile_path"),
            "updated_at": raw_v2.get("updated_at"),
            "platforms": platforms,
        }
    raw_v1 = _read_json(profile_dir / LEGACY_MIGRATION_MARKER)
    if raw_v1 is not None:
        platforms: dict[str, Any] = {}
        for platform, legacy in (raw_v1.get("platforms") or {}).items():
            if platform not in PLATFORMS:
                continue
            entry = _entry(platform)
            status = (legacy or {}).get("status") if isinstance(legacy, dict) else None
            entry["snapshot_status"] = (
                SNAPSHOT_IMPORTED if status in ("migrated", "imported") else SNAPSHOT_NOT_STARTED
            )
            entry["cookie_count"] = int((legacy or {}).get("cookies") or 0) if isinstance(legacy, dict) else 0
            entry["local_storage_origin_count"] = (
                int((legacy or {}).get("local_storage_origins") or 0) if isinstance(legacy, dict) else 0
            )
            # v1 的关键缺陷:0 Cookie 也被当作迁移成功。这里一律 auth_status=unknown,
            # 强制下一轮重新探测/补迁移(§3.3 A、§5.6 规则 1)。
            entry["auth_status"] = AUTH_UNKNOWN
            entry["source_fingerprint"] = None
            platforms[platform] = entry
        return {
            "version": MIGRATION_VERSION,
            "profile_id": raw_v1.get("profile_id"),
            "profile_path": None,
            "updated_at": None,
            "platforms": platforms,
            "migrated_from_v1": True,
        }
    return None


def _read_json(path: Path) -> Optional[dict[str, Any]]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _write_migration_marker(
    profile_dir: Path,
    platforms: dict[str, Any],
    *,
    profile_id: str = "",
    profile_path: Optional[str] = None,
) -> None:
    """原子写入 + 只落脱敏元数据(禁止 Cookie/Token/LocalStorage 明文)。"""
    profile_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": MIGRATION_VERSION,
        "profile_id": profile_id or None,
        "profile_path": profile_path,
        "updated_at": _now(),
        "platforms": {
            platform: _normalise_entry(platform, entry)
            for platform, entry in platforms.items()
        },
    }
    marker = _marker_path(profile_dir)
    temporary = marker.with_suffix(".tmp")
    data = json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2)
    with open(temporary, "w", encoding="utf-8") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    temporary.replace(marker)


def _origin(url: str) -> str:
    parsed = urlsplit(url)
    return f"{parsed.scheme}://{parsed.netloc}"


def source_fingerprint(profile_path: Path) -> Optional[str]:
    """源 Profile 指纹:文件大小 + mtime(不读内容),用于判断"源是否新增登录数据"。"""
    if not profile_path.is_dir():
        return None
    parts: list[str] = []
    for relative in _FINGERPRINT_TARGETS:
        target = profile_path / relative
        try:
            stat = target.stat()
        except OSError:
            continue
        parts.append(f"{relative}:{stat.st_size}:{int(stat.st_mtime)}")
    if not parts:
        return None
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:16]


def _source_label(profile_path: Path) -> str:
    from tools.edge_profile import profile_label

    return profile_label(profile_path)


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


def _target_profile_cookie_count(profile_dir: Path, platform: str) -> Optional[int]:
    """只读统计目标 Profile 内某平台的 Cookie 条数(不打印/不返回任何 Cookie 值)。

    用于修正 v2 marker 的盲点:`_should_skip` 只看 marker 的 auth_verified 与
    **源**指纹,无法发现"目标 Profile 被外部清空/强杀丢会话 Cookie"。marker 说
    已验证、但目标里该平台明确 0 Cookie 时,必须失效并从源补迁。

    返回值语义(关键,勿混同):
    - ``int >= 0``:Cookie 库可读,明确查到该平台 N 条(0 表示已被清空);
    - ``None``:无法判断(库不存在 / 平台不支持 / 表结构异常 / 加密不可读)。
      此时调用方不做目标维度校验,沿用 v2 原有 marker+源指纹判定 —— 绝不
      把"读不到"误判成"被清空",否则会破坏 auth_verified 的稳定性契约。
    - Cookie 库采用临时副本查询,避免 SQLite 独占锁/占用;只按 host_key LIKE
      平台域名统计,不读取 Cookie value。
    """
    if platform not in PLATFORMS:
        return None
    # host_key 在 Chromium 里常以 ".xiaohongshu.com" 存储,而 URL netloc 是
    # "www.xiaohongshu.com"。去掉 www. 前缀取可注册域,两种形式都能 LIKE 命中。
    domains_list: list[str] = []
    for url in PLATFORM_URLS.get(platform, ()):
        host = urlsplit(url).netloc.lower().lstrip(".")
        if host.startswith("www."):
            host = host[4:]
        if host and host not in domains_list:
            domains_list.append(host)
    domains = tuple(domains_list)
    if not domains:
        return None
    # managed/attach 共用 Edge User Data 根,profile_directory 为 Default;
    # isolated 回退沿用 cdp_<profile> 根,同样在 Default 子目录下。
    db_path = profile_dir / "Default" / "Network" / "Cookies"
    if not db_path.is_file():
        return None
    tmp_path: Optional[Path] = None
    try:
        fd, tmp_name = tempfile.mkstemp(prefix="mc-marker-cookies-", suffix=".db")
        os.close(fd)
        tmp_path = Path(tmp_name)
        shutil.copy2(db_path, tmp_path)
        con = sqlite3.connect(f"file:{tmp_path}?mode=ro", uri=True)
        try:
            row = con.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='cookies'"
            ).fetchone()
            if not row:
                return None
            clauses = " OR ".join("host_key LIKE ?" for _ in domains)
            params = tuple(f"%{domain}%" for domain in domains)
            count = con.execute(
                f"SELECT COUNT(*) FROM cookies WHERE {clauses}", params
            ).fetchone()[0]
            return int(count or 0)
        finally:
            con.close()
    except (OSError, sqlite3.Error):
        return None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _should_skip(
    entry: dict[str, Any],
    fingerprint: Optional[str],
    *,
    target_cookie_count: Optional[int] = None,
) -> bool:
    """只有"认证已由探针确认 + 源指纹未变"才允许跳过(§5.6 规则 1/4)。

    `target_cookie_count` 为本平台在目标 Profile 中的实际 Cookie 数:显式传入
    且为 0 时,即便 marker/auth/源指纹都满足也拒绝跳过 —— 修正"marker 说已
    验证、目标 Cookie 却被清空(强杀丢会话 Cookie)"的失效场景。传 None 表示
    调用方不做该维度校验(兼容旧调用与无 Cookie 库的测试环境)。
    """
    if entry.get("auth_status") != AUTH_VERIFIED:
        return False
    if not entry.get("source_fingerprint"):
        return False
    if entry.get("source_fingerprint") != fingerprint:
        return False
    if target_cookie_count is not None and target_cookie_count <= 0:
        return False
    return True


async def collect_migration_plan(
    playwright: Any,
    *,
    project_root: str,
    platforms: Iterable[str],
    browser_path: Optional[str],
    timeout_seconds: int = 30,
    force: bool = False,
    profile_id: str = "",
) -> MigrationPlan:
    """逐平台采集迁移计划(不再"marker 存在即跳过")。"""
    target = shared_profile_path(project_root)
    marker = load_migration_marker(target) or {}
    marker_platforms = dict(marker.get("platforms") or {})

    snapshots: dict[str, PlatformSnapshot] = {}
    results: dict[str, Any] = {}
    fingerprints: dict[str, Optional[str]] = {}
    skipped: dict[str, str] = {}
    source_found = False

    for platform in platforms:
        if platform not in PLATFORMS:
            continue
        previous = _normalise_entry(platform, marker_platforms.get(platform))
        results[platform] = previous
        candidates = [path for path in _source_profile_paths(platform, project_root) if path.is_dir()]
        if not candidates:
            entry = dict(previous)
            if entry["snapshot_status"] != SNAPSHOT_IMPORTED:
                entry["snapshot_status"] = SNAPSHOT_MISSING
            entry["updated_at"] = _now()
            results[platform] = entry
            fingerprints[platform] = None
            continue

        source_found = True
        fingerprint = source_fingerprint(candidates[0])
        fingerprints[platform] = fingerprint
        target_cookie_count: Optional[int] = None
        if not force and previous.get("auth_status") == AUTH_VERIFIED:
            # marker 声称已验证时,再核对目标 Profile 的真实 Cookie:被外部清空
            # (强杀丢会话 Cookie / 手工清站点数据)必须失效重迁,不能沿用旧验证。
            target_cookie_count = _target_profile_cookie_count(target, platform)
            # 仅当 Cookie 库可读且明确 0 条时才失效;None(库缺失/不可读)沿用
            # v2 原有判定,避免把测试环境或首次启动误判为"被清空"。
            if target_cookie_count is not None and target_cookie_count <= 0:
                stale = dict(previous)
                stale["auth_status"] = AUTH_UNKNOWN
                stale["verified_at"] = None
                stale["stale_reason"] = "target_profile_cookies_cleared"
                stale["updated_at"] = _now()
                previous = stale
                results[platform] = stale
        if not force and _should_skip(previous, fingerprint, target_cookie_count=target_cookie_count):
            skipped[platform] = "auth_verified_and_source_unchanged"
            continue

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
                fingerprint = source_fingerprint(candidate)
                fingerprints[platform] = fingerprint
                break
            except Exception as exc:
                errors.append(type(exc).__name__)
        if platform not in snapshots:
            entry = dict(previous)
            entry["snapshot_status"] = SNAPSHOT_FAILED
            entry["error_types"] = errors[-3:]
            entry["attempts"] = int(entry.get("attempts") or 0) + 1
            entry["updated_at"] = _now()
            results[platform] = entry

    return MigrationPlan(
        snapshots=snapshots,
        results=results,
        source_found=source_found,
        reason="ready" if (snapshots or skipped) else ("no_source_profiles" if not source_found else "nothing_to_migrate"),
        fingerprints=fingerprints,
        skipped=skipped,
        marker=marker,
        profile_id=profile_id,
    )


async def apply_migration_plan(
    context: Any,
    plan: MigrationPlan,
    *,
    project_root: str,
    timeout_seconds: int = 30,
    profile_id: str = "",
    verify: Optional[Any] = None,
) -> dict[str, Any]:
    """按平台导入快照并合写 marker v2。

    - 某个平台失败不影响其他平台(§5.6 规则 3);
    - `cookie_count=0` 既不判失败、也绝不判认证成功(§5.6 规则 5);
    - 未提供 `verify` 时 auth_status 保持 unknown,等真实探针回填(§5.6 规则 6)。
    """
    target = shared_profile_path(project_root)
    marker = plan.marker or load_migration_marker(target) or {}
    merged: dict[str, Any] = _coerce_platforms(marker.get("platforms"))
    resolved_profile_id = profile_id or plan.profile_id or marker.get("profile_id") or ""

    if not plan.source_found and not plan.snapshots:
        return {
            "performed": False,
            "reason": plan.reason,
            "platforms": {p: merged.get(p) or plan.results.get(p) for p in plan.results},
            "skipped": dict(plan.skipped),
            "profile_id": resolved_profile_id,
        }

    for platform, snapshot in plan.snapshots.items():
        entry = _normalise_entry(platform, merged.get(platform) or plan.results.get(platform))
        entry["attempts"] = int(entry.get("attempts") or 0) + 1
        try:
            await import_platform_snapshot(
                context, snapshot, timeout_seconds=timeout_seconds
            )
        except Exception as exc:
            entry["snapshot_status"] = SNAPSHOT_FAILED
            entry["error_types"] = [type(exc).__name__]
            entry["updated_at"] = _now()
            merged[platform] = entry
            continue

        entry["snapshot_status"] = SNAPSHOT_IMPORTED
        entry["error_types"] = []
        entry["cookie_count"] = len(snapshot.cookies)
        entry["local_storage_origin_count"] = len(snapshot.local_storage)
        entry["source_fingerprint"] = plan.fingerprints.get(platform)
        entry["updated_at"] = _now()
        # 快照导入 != 登录成功:除非本轮显式 verify,否则认证状态退化为未知。
        entry["auth_status"] = AUTH_UNKNOWN
        entry["verified_at"] = None
        merged[platform] = entry

    if plan.skipped:
        for platform, reason in plan.skipped.items():
            # 跳过不等于重新认证;保留原 auth_verified,只记录原因
            entry = _normalise_entry(platform, merged.get(platform))
            entry["snapshot_status"] = SNAPSHOT_SKIPPED
            entry["updated_at"] = _now()
            merged[platform] = entry

    # 失败平台单独落盘(便于下一轮只重试它),但不得改写其他平台状态
    for platform, raw in plan.results.items():
        if platform in merged or platform in plan.snapshots or platform in plan.skipped:
            continue
        entry = _normalise_entry(platform, raw)
        if entry["snapshot_status"] == SNAPSHOT_FAILED:
            merged[platform] = entry

    _write_migration_marker(
        target,
        merged,
        profile_id=resolved_profile_id,
    )

    summary: dict[str, Any] = {
        "performed": True,
        "reason": "migrated",
        "platforms": {p: merged.get(p) or plan.results.get(p) for p in plan.results},
        "skipped": dict(plan.skipped),
        "profile_id": resolved_profile_id,
    }
    if verify is not None:
        verified: dict[str, Any] = {}
        for platform in plan.snapshots:
            try:
                state, detail = await verify(platform)
            except Exception as exc:  # 探针异常不得写成未登录
                state, detail = "CHECK_ERROR", type(exc).__name__
            entry = record_auth_result(
                platform,
                state,
                project_root=project_root,
                profile_id=resolved_profile_id,
                detail=detail,
            )
            verified[platform] = entry
            merged[platform] = entry
        summary["auth"] = verified
        summary["platforms"] = {
            p: merged.get(p) or plan.results.get(p) for p in plan.results
        }
    return summary


def record_auth_result(
    platform: str,
    probe_state: str,
    *,
    project_root: Optional[str] = None,
    profile_id: str = "",
    detail: str = "",
) -> dict[str, Any]:
    """平台探针结果 → marker.auth_status(唯一认证判据来源,§5.8)。"""
    if platform not in PLATFORMS:
        raise ValueError(f"unsupported platform: {platform!r}")
    target = shared_profile_path(project_root or os.getcwd())
    marker = load_migration_marker(target) or {}
    merged = _coerce_platforms(marker.get("platforms"))
    entry = _normalise_entry(platform, merged.get(platform))
    auth = _PROBE_STATE_TO_AUTH.get(str(probe_state), AUTH_UNKNOWN)
    entry["auth_status"] = auth
    entry["verified_at"] = _now() if auth == AUTH_VERIFIED else None
    if detail:
        entry["last_detail"] = str(detail)[:200]
    entry["updated_at"] = _now()
    merged[platform] = entry
    _write_migration_marker(
        target, merged, profile_id=profile_id or marker.get("profile_id") or ""
    )
    return entry
