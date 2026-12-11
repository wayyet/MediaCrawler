# -*- coding: utf-8 -*-
"""统一浏览器/Edge Profile 解析与校验(MC-EDGE-AUTH-20261211-01 §4.2/§5.1/§5.2)。

设计约束(逐条对应文档):
1. 浏览器类型由显式配置决定(`BROWSER_TYPE`),不再靠 Chrome/Edge 检测顺序偶然决定;
2. 预检、人工登录、生产搜索共用同一 Profile 解析函数 —— 禁止按调用方各自拼路径;
3. 默认 managed:MediaCrawler 自启专用 Edge User Data 根,不碰用户日常默认 Profile;
4. CDP 一律回环,配置里写 `0.0.0.0` 也被强制收敛到 `127.0.0.1`;
5. 路径属于敏感数据:对外输出只给脱敏标签,不打印 Cookie/Token/完整凭据路径。
"""
from __future__ import annotations

import os
import platform
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import config

# ---- 会话模式(§5.1) -------------------------------------------------------
SESSION_MODE_MANAGED = "managed"      # MediaCrawler 自启专用 Edge Profile(默认)
SESSION_MODE_ATTACH = "attach"        # 连接用户显式启动并授权的 Edge CDP
SESSION_MODE_ISOLATED = "isolated"    # 回退:原有 per-platform 独立 Profile
SESSION_MODES = (SESSION_MODE_MANAGED, SESSION_MODE_ATTACH, SESSION_MODE_ISOLATED)

# ---- 浏览器类型(§5.2) -----------------------------------------------------
BROWSER_TYPE_EDGE = "edge"
BROWSER_TYPE_CHROME = "chrome"
BROWSER_TYPE_AUTO = "auto"
BROWSER_TYPES = (BROWSER_TYPE_EDGE, BROWSER_TYPE_CHROME, BROWSER_TYPE_AUTO)

LOOPBACK_ADDRESS = "127.0.0.1"
_MANAGED_PROFILE_ID = "edge-managed"
_ATTACH_PROFILE_ID = "edge-attach"

_WINDOWS_EDGE_RELATIVE_PATHS = (
    r"%PROGRAMFILES%\Microsoft\Edge\Application\msedge.exe",
    r"%PROGRAMFILES(X86)%\Microsoft\Edge\Application\msedge.exe",
    r"%LOCALAPPDATA%\Microsoft\Edge\Application\msedge.exe",
)
_WINDOWS_DAILY_EDGE_USER_DATA = r"%LOCALAPPDATA%\Microsoft\Edge\User Data"


class EdgeProfileConfigError(RuntimeError):
    """配置非法 / 未授权访问日常默认 Profile / 目标路径不可用。"""


class EdgeProfileLockedError(RuntimeError):
    """同一 Profile 已被另一个 MediaCrawler 会话写占用。"""


class EdgeNotInstalledError(RuntimeError):
    """BROWSER_TYPE=edge 但本机找不到 Microsoft Edge(browser_launcher 抛出)。"""


@dataclass(frozen=True)
class ProfileSpec:
    """一次会话应当使用的 Profile(唯一真相)。"""

    profile_id: str
    mode: str
    user_data_dir: Path
    profile_directory: str
    owned: bool  # 浏览器进程是否由 MediaCrawler 拥有(manage 模式 True,attach False)

    def as_log_fields(self) -> dict[str, str]:
        """允许写日志的字段(§10):不含 Cookie/Token/完整凭据路径。"""
        return {
            "session_mode": self.mode,
            "profile_id": self.profile_id,
            "profile_path": profile_label(self.user_data_dir),
            "profile_directory": self.profile_directory,
        }


def browser_type() -> str:
    value = str(getattr(config, "BROWSER_TYPE", BROWSER_TYPE_EDGE) or "").strip().lower()
    return value or BROWSER_TYPE_EDGE


def session_mode() -> str:
    value = str(getattr(config, "EDGE_SESSION_MODE", SESSION_MODE_MANAGED) or "").strip().lower()
    value = value or SESSION_MODE_MANAGED
    if value not in SESSION_MODES:
        raise EdgeProfileConfigError(
            f"EDGE_SESSION_MODE={value!r} 非法,可选 {SESSION_MODES}"
        )
    # 兼容映射(§5.1):旧配置只设了 CDP_CONNECT_EXISTING=True 的语义就是"连已有
    # 调试浏览器";在 managed 默认值下按 attach 处理,不静默改变旧行为。
    if value == SESSION_MODE_MANAGED and bool(getattr(config, "CDP_CONNECT_EXISTING", False)):
        return SESSION_MODE_ATTACH
    return value


def normalize_debug_address(address: Optional[str]) -> str:
    """自动化浏览器的调试地址只能是回环(§5.1/§3.2 P1)。"""
    value = str(address or "").strip()
    if not value or value in ("0.0.0.0", "::", "[::]"):
        return LOOPBACK_ADDRESS
    if value in ("localhost", LOOPBACK_ADDRESS):
        return LOOPBACK_ADDRESS
    raise EdgeProfileConfigError(
        f"CDP 调试地址 {value!r} 不在本机回环,已拒绝(只允许 127.0.0.1)"
    )


def cdp_port(default: int = 9222) -> int:
    raw = getattr(config, "EDGE_CDP_PORT", None)
    try:
        port = int(raw if raw not in (None, "") else default)
    except (TypeError, ValueError):
        port = default
    if not 1 <= port <= 65535:
        port = default
    return port


def default_edge_user_data_root() -> Path:
    """专用 Edge User Data 根(§4.2):%LOCALAPPDATA%\\MediaCrawler\\Edge\\User Data。"""
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app_data:
        return Path(local_app_data) / "MediaCrawler" / "Edge" / "User Data"
    return Path.cwd() / "browser_data" / "edge_managed_user_data"


def daily_edge_user_data_dir() -> Optional[Path]:
    """用户日常 Edge 默认 User Data 目录(只用于比对,不读写)。"""
    if platform.system() != "Windows":
        return None
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if not local_app_data:
        return None
    return Path(os.path.expandvars(_WINDOWS_DAILY_EDGE_USER_DATA))


def edge_user_data_root() -> Path:
    explicit = str(getattr(config, "EDGE_USER_DATA_DIR", "") or "").strip()
    if explicit:
        return Path(explicit).expanduser()
    return default_edge_user_data_root()


def profile_directory() -> str:
    value = str(getattr(config, "EDGE_PROFILE_DIRECTORY", "Default") or "").strip()
    return value or "Default"


def _same_path(left: Path, right: Path) -> bool:
    try:
        return os.path.normcase(str(left.resolve())) == os.path.normcase(str(right.resolve()))
    except OSError:
        return os.path.normcase(str(left)) == os.path.normcase(str(right))


def _legacy_profile_dir(profile_name: Optional[str], data_root: Optional[Path] = None) -> Path:
    if data_root is not None:
        root = Path(data_root)
    else:
        # 延迟导入:cdp_browser 在模块级导入本模块,反向导入必须留在函数内
        from tools.cdp_browser import _resolve_browser_data_root

        root = Path(_resolve_browser_data_root())
    if profile_name:
        name = f"cdp_{profile_name}_user_data_dir"
    else:
        name = f"cdp_{config.USER_DATA_DIR % config.PLATFORM}"
    return root / name


def resolve_profile_spec(
    profile_name: Optional[str] = None,
    *,
    data_root: Optional[Path] = None,
    mode: Optional[str] = None,
) -> ProfileSpec:
    """预检/生产/单平台共用的 Profile 解析(§5.1 Phase 1)。

    managed / attach:两者都指向同一个专用 Edge User Data 根 —— `profile_name`
    不再参与路径拼接,从而消除「预检用 cdp_xhs、生产用 cdp_web_topic」的分裂。
    isolated:保留原有 per-platform 独立 Profile 回退能力。
    """
    resolved_mode = mode or session_mode()
    if resolved_mode == SESSION_MODE_ISOLATED:
        legacy = _legacy_profile_dir(profile_name, data_root)
        suffix = profile_name or config.PLATFORM
        return ProfileSpec(
            profile_id=f"isolated-{suffix}",
            mode=resolved_mode,
            user_data_dir=legacy,
            profile_directory=profile_directory(),
            owned=True,
        )
    profile_id = _MANAGED_PROFILE_ID if resolved_mode == SESSION_MODE_MANAGED else _ATTACH_PROFILE_ID
    return ProfileSpec(
        profile_id=profile_id,
        mode=resolved_mode,
        user_data_dir=edge_user_data_root(),
        profile_directory=profile_directory(),
        owned=resolved_mode == SESSION_MODE_MANAGED,
    )


def validate_profile_spec(spec: ProfileSpec) -> None:
    """启动前校验(§5.1/§5.7):拒绝日常默认 Profile、文件、非法目录名。"""
    daily = daily_edge_user_data_dir()
    if spec.mode in (SESSION_MODE_MANAGED, SESSION_MODE_ATTACH) and daily is not None:
        if _same_path(spec.user_data_dir, daily):
            raise EdgeProfileConfigError(
                "EDGE_USER_DATA_DIR 指向用户日常 Edge 默认 Profile;"
                "请使用专用 Profile(%LOCALAPPDATA%\\MediaCrawler\\Edge\\User Data)"
            )
    if spec.user_data_dir.exists() and not spec.user_data_dir.is_dir():
        raise EdgeProfileConfigError(
            f"EDGE_USER_DATA_DIR 不是目录:{profile_label(spec.user_data_dir)}"
        )
    name = spec.profile_directory
    if not name or "/" in name or "\\" in name or name in (".", ".."):
        raise EdgeProfileConfigError(f"EDGE_PROFILE_DIRECTORY={name!r} 非法")


def profile_label(path: Path) -> str:
    """脱敏路径标签:保留最后两级 + 短哈希,便于比对同一 Profile 而不泄露全路径。"""
    import hashlib

    text = str(path)
    digest = hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:8]
    parts = [part for part in re.split(r"[\\/]+", text) if part]
    tail = "/".join(parts[-2:]) if parts else "?"
    return f"{tail}#{digest}"


def edge_candidate_paths() -> list[str]:
    system = platform.system()
    if system == "Windows":
        raw = list(_WINDOWS_EDGE_RELATIVE_PATHS)
    elif system == "Darwin":
        raw = [
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
            "/Applications/Microsoft Edge Beta.app/Contents/MacOS/Microsoft Edge Beta",
            "/Applications/Microsoft Edge Dev.app/Contents/MacOS/Microsoft Edge Dev",
        ]
    else:
        raw = [
            "/usr/bin/microsoft-edge",
            "/usr/bin/microsoft-edge-stable",
            "/usr/bin/microsoft-edge-beta",
            "/usr/bin/microsoft-edge-dev",
        ]
    return [os.path.expandvars(path) for path in raw]


def chrome_candidate_paths() -> list[str]:
    system = platform.system()
    if system == "Windows":
        raw = [
            r"%PROGRAMFILES%\Google\Chrome\Application\chrome.exe",
            r"%PROGRAMFILES(X86)%\Google\Chrome\Application\chrome.exe",
            r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe",
        ]
    elif system == "Darwin":
        raw = ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"]
    else:
        raw = ["/usr/bin/google-chrome", "/usr/bin/google-chrome-stable", "/usr/bin/chromium"]
    return [os.path.expandvars(path) for path in raw]


def _first_existing(paths: list[str]) -> Optional[str]:
    for path in paths:
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


def browser_executable_version(path: str) -> str:
    try:
        completed = subprocess.run(
            [path, "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="ignore",
            timeout=8,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    text = (completed.stdout or "").strip() or (completed.stderr or "").strip()
    match = re.search(r"(\d+\.\d+\.\d+\.\d+)", text)
    if match:
        return match.group(1)
    return text.splitlines()[0][:64] if text else "unknown"


def resolve_browser_executable(
    browser_type_value: Optional[str] = None,
    *,
    custom_path: Optional[str] = None,
    fallback_paths: Optional[list[str]] = None,
) -> str:
    """按 BROWSER_TYPE 解析可执行文件(§5.2);edge 模式缺 Edge 时明确失败。"""
    kind = (browser_type_value or browser_type()).strip().lower() or BROWSER_TYPE_EDGE
    if kind not in BROWSER_TYPES:
        raise EdgeProfileConfigError(f"BROWSER_TYPE={kind!r} 非法,可选 {BROWSER_TYPES}")

    custom = str(custom_path if custom_path is not None else getattr(config, "CUSTOM_BROWSER_PATH", ""))
    custom = custom.strip()
    if custom:
        if not os.path.isfile(custom):
            raise EdgeProfileConfigError(f"CUSTOM_BROWSER_PATH 不存在:{custom}")
        if kind == BROWSER_TYPE_EDGE and not _looks_like_edge(custom):
            raise EdgeProfileConfigError(
                "BROWSER_TYPE=edge 但 CUSTOM_BROWSER_PATH 不是 Microsoft Edge 可执行文件"
            )
        return custom

    if kind == BROWSER_TYPE_EDGE:
        found = _first_existing(edge_candidate_paths())
        if found is None:
            raise EdgeNotInstalledError(
                "BROWSER_TYPE=edge 但未检测到 Microsoft Edge;"
                "请安装 Edge 或改 BROWSER_TYPE=auto(chrome 模式不支持复用 Edge 登录态)"
            )
        return found
    if kind == BROWSER_TYPE_CHROME:
        found = _first_existing(chrome_candidate_paths())
        if found is None:
            raise EdgeNotInstalledError("BROWSER_TYPE=chrome 但未检测到 Google Chrome")
        return found

    # auto:沿用既有检测顺序(调用方传入 launcher 的探测结果),最后兜底 Edge
    if fallback_paths:
        return fallback_paths[0]
    found = _first_existing(edge_candidate_paths()) or _first_existing(chrome_candidate_paths())
    if found is None:
        raise EdgeNotInstalledError("未检测到可用的 Edge/Chrome 浏览器")
    return found


def _looks_like_edge(path: str) -> bool:
    name = os.path.basename(path).lower()
    return "msedge" in name or "microsoft edge" in path.lower()
