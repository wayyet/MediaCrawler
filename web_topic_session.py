from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Optional

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

import config
from check_login import (
    STATE_CHECK_ERROR,
    STATE_LOGGED_IN,
    STATE_NOT_LOGGED_IN,
    _PlatformProbe,
    inspect_login,
)
from tools import utils
from tools.browser_launcher import BrowserLauncher
from tools.cdp_browser import CDPBrowserManager
from tools.web_topic_profile import (
    PLATFORMS,
    PROFILE_NAME,
    apply_migration_plan,
    collect_migration_plan,
    shared_profile_path,
)
from var import crawler_type_var

PROTOCOL_VERSION = 2
_CLIENT_ATTRIBUTE = {
    "xhs": "xhs_client",
    "dy": "dy_client",
    "ks": "ks_client",
    "bili": "bili_client",
}


class ParentDied(Exception):
    pass


def _emit(payload: dict[str, Any]) -> None:
    message = {"protocol_version": PROTOCOL_VERSION, **payload}
    try:
        sys.stdout.write(json.dumps(message, ensure_ascii=False, default=str) + "\n")
        sys.stdout.flush()
    except OSError:
        pass


def _progress(event: str, platform: Optional[str] = None, **extra: Any) -> None:
    payload: dict[str, Any] = {"type": "progress", "event": event, **extra}
    if platform is not None:
        payload["platform"] = platform
    _emit(payload)


def _error_detail(exc: BaseException) -> str:
    return type(exc).__name__


def _websocket_id(ws_url: Optional[str]) -> Optional[str]:
    if not ws_url:
        return None
    return hashlib.sha256(ws_url.encode("utf-8")).hexdigest()[:16]


def _find_browser_pid(profile_dir: Path) -> Optional[int]:
    marker = str(profile_dir)
    try:
        if os.name == "nt":
            script = (
                "Get-CimInstance Win32_Process | "
                "Where-Object { $_.CommandLine -like ('*' + $env:MC_PROFILE_UD_MARKER + '*') "
                "-and $_.CommandLine -notlike '*--type=*' } | "
                "Select-Object -First 1 -ExpandProperty ProcessId"
            )
            completed = subprocess.run(
                ["powershell", "-NoProfile", "-Command", script],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                check=False,
                env={**os.environ, "MC_PROFILE_UD_MARKER": marker},
            )
            value = completed.stdout.strip()
            return int(value) if value.isdigit() else None
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            try:
                command = (entry / "cmdline").read_bytes()
            except OSError:
                continue
            if marker.encode("utf-8") in command and b"--type=" not in command:
                return int(entry.name)
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return None


def _cleanup_profile_browsers() -> None:
    profile_dir = shared_profile_path(os.getcwd())
    if os.name == "nt":
        BrowserLauncher().kill_stale_profile_browsers(str(profile_dir))
        return
    pid = _find_browser_pid(profile_dir)
    if pid is None:
        return
    with contextlib.suppress(ProcessLookupError):
        os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and _find_browser_pid(profile_dir) == pid:
        time.sleep(0.1)
    if _find_browser_pid(profile_dir) == pid:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)


class ParentWatch:
    def __init__(self, parent_pid: int, on_dead: Any):
        self.parent_pid = int(parent_pid)
        self.on_dead = on_dead
        self.task: Optional[asyncio.Task] = None

    def _alive_sync(self) -> bool:
        if os.name != "nt":
            return os.getppid() == self.parent_pid
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(0x1000, False, self.parent_pid)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == 259
        finally:
            kernel32.CloseHandle(handle)

    async def _watch(self) -> None:
        while True:
            alive = await asyncio.to_thread(self._alive_sync)
            if not alive:
                self.on_dead()
                return
            await asyncio.sleep(1.0)

    def start(self) -> None:
        self.task = asyncio.create_task(self._watch(), name="mc-parent-watch")

    async def stop(self) -> None:
        if self.task is not None:
            self.task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self.task
            self.task = None


class WebTopicSession:
    def __init__(
        self,
        *,
        session_id: str,
        platform_chain: tuple[str, ...],
        cdp_port: int,
        headless: bool,
        save_root: str,
        parent_pid: int,
        remigrate_profile: bool = False,
    ):
        self.session_id = str(session_id)
        self.platform_chain = tuple(platform_chain)
        self.cdp_port = int(cdp_port)
        self.headless = bool(headless)
        self.save_root = str(save_root)
        self.parent_pid = int(parent_pid)
        self.remigrate_profile = bool(remigrate_profile)
        self.playwright: Any = None
        self.manager: Optional[CDPBrowserManager] = None
        self.context: Any = None
        self.anchor_page: Any = None
        self.parent_watch: Optional[ParentWatch] = None
        self.current_task: Optional[asyncio.Task] = None
        self.parent_dead = False
        self.ready = False
        self.lost = False
        self.closed = False
        self.seen_requests: set[Any] = set()
        self.original_show_qrcode: Any = None
        self.summary: dict[str, Any] = {
            "mode": "single",
            "session_id": self.session_id,
            "supervisor_pid": os.getpid(),
            "launch_count": 0,
            "profile_id": PROFILE_NAME,
            "closed": False,
        }

    def _on_parent_dead(self) -> None:
        self.parent_dead = True
        if self.current_task is not None and not self.current_task.done():
            self.current_task.cancel()

    def _browser_path(self) -> Optional[str]:
        custom = str(config.CUSTOM_BROWSER_PATH or "").strip()
        if custom and os.path.isfile(custom):
            return custom
        paths = BrowserLauncher().detect_browser_paths()
        return paths[0] if paths else None

    def _healthy(self) -> bool:
        return (
            not self.lost
            and self.ready
            and self.context is not None
            and self.manager is not None
            and self.manager.is_connected()
        )

    def _mark_lost_if_unhealthy(self) -> None:
        if self.ready and not self._healthy():
            self.lost = True

    async def start(self) -> None:
        self.current_task = asyncio.current_task()
        self.parent_watch = ParentWatch(self.parent_pid, self._on_parent_dead)
        self.parent_watch.start()
        self.original_show_qrcode = utils.show_qrcode
        utils.show_qrcode = lambda *args, **kwargs: None

        from playwright.async_api import async_playwright

        self.playwright = await async_playwright().start()
        browser_path = self._browser_path()
        migration_plan = await collect_migration_plan(
            self.playwright,
            project_root=os.getcwd(),
            platforms=self.platform_chain,
            browser_path=browser_path,
            force=self.remigrate_profile,
        )
        if self.parent_dead:
            raise ParentDied()

        config.SAVE_LOGIN_STATE = True
        self.manager = CDPBrowserManager(
            launch_attempts=1,
            connect_existing=False,
            profile_name=PROFILE_NAME,
            debug_address="127.0.0.1",
            extra_browser_args=("--no-restore-last-session", "about:blank"),
        )
        self.context = await self.manager.launch_and_connect(
            self.playwright,
            headless=self.headless,
        )
        self.summary["launch_count"] = 1
        self.summary["cdp_port"] = self.manager.debug_port
        self.summary["browser_ws_id"] = _websocket_id(self.manager.browser_ws_url)
        self.summary["browser_pid"] = _find_browser_pid(
            shared_profile_path(os.getcwd())
        )

        pages = list(self.context.pages)
        self.anchor_page = pages[0] if pages else await self.context.new_page()
        for page in pages[1:]:
            await page.close()
        await self.anchor_page.goto("about:blank")
        await self.anchor_page.bring_to_front()
        self.summary["migration"] = await apply_migration_plan(
            self.context,
            migration_plan,
            project_root=os.getcwd(),
        )
        self.ready = True
        self.current_task = None
        _emit({"type": "ready", **self.summary})

    async def _platform_probe(self, platform: str) -> _PlatformProbe:
        if platform not in self.platform_chain or platform not in PLATFORMS:
            raise ValueError(f"platform not allowed in session: {platform!r}")
        if not self._healthy():
            self.lost = True
            raise RuntimeError("browser session is not healthy")
        config.PLATFORM = platform
        config.LOGIN_TYPE = "qrcode"
        probe = _PlatformProbe(platform, interactive=True)
        page = await self.context.new_page()
        try:
            await page.bring_to_front()
            await probe.setup(
                self.playwright,
                browser_context=self.context,
                page=page,
            )
        except BaseException:
            with contextlib.suppress(Exception):
                await page.close()
            raise
        return probe

    async def _verify_login(self, message: dict[str, Any]) -> dict[str, Any]:
        platform = str(message.get("platform") or "")
        started = time.monotonic()
        state = STATE_CHECK_ERROR
        detail = "not run"
        login_attempted = False
        probe: Optional[_PlatformProbe] = None
        try:
            probe = await self._platform_probe(platform)
            _progress("probing", platform)
            state, detail, login_attempted = await inspect_login(
                probe,
                interactive=bool(message.get("interactive", True)),
                on_progress=lambda event: _progress(event, platform),
            )
        except SystemExit as exc:
            state, detail = STATE_CHECK_ERROR, f"SystemExit(code={exc.code!r})"
        except Exception as exc:
            state, detail = STATE_CHECK_ERROR, _error_detail(exc)
        finally:
            if probe is not None:
                with contextlib.suppress(Exception):
                    await probe.cleanup(close_browser=False)
        self._mark_lost_if_unhealthy()
        error_code = (
            None
            if state == STATE_LOGGED_IN
            else ("AUTH_REQUIRED" if state == STATE_NOT_LOGGED_IN else "NETWORK_ERROR")
        )
        return {
            "type": "result",
            "request_id": message.get("request_id"),
            "command": "verify_login",
            "platform": platform,
            "state": state,
            "error_code": error_code,
            "login_attempted": login_attempted,
            "elapsed_ms": int((time.monotonic() - started) * 1000),
            "detail": str(detail or "")[:500],
        }

    def _configure_search(
        self,
        crawler: Any,
        probe: _PlatformProbe,
        *,
        query: str,
        max_results: int,
        run_dir: Path,
    ) -> None:
        config.PLATFORM = probe.platform
        config.CRAWLER_TYPE = "search"
        config.KEYWORDS = query
        config.CRAWLER_MAX_NOTES_COUNT = max(int(max_results), 1)
        config.ENABLE_GET_COMMENTS = False
        config.ENABLE_GET_SUB_COMMENTS = False
        config.ENABLE_GET_MEDIA = False
        config.ENABLE_GET_WORDCLOUD = False
        config.SAVE_DATA_OPTION = "json"
        config.SAVE_DATA_PATH = str(run_dir.resolve())
        crawler_type_var.set("search")
        setattr(crawler, _CLIENT_ATTRIBUTE[probe.platform], probe.client)

    async def _search(self, message: dict[str, Any]) -> dict[str, Any]:
        platform = str(message.get("platform") or "")
        started = time.monotonic()
        run_dir = Path(str(message.get("run_dir") or "")).expanduser().resolve()
        probe: Optional[_PlatformProbe] = None
        error_code: Optional[str] = None
        detail = ""
        try:
            probe = await self._platform_probe(platform)
            run_dir.mkdir(parents=True, exist_ok=True)
            _progress("search_started", platform)
            state, login_detail, _ = await inspect_login(
                probe,
                interactive=True,
                on_progress=lambda event: _progress(event, platform),
            )
            if state != STATE_LOGGED_IN:
                error_code = (
                    "AUTH_REQUIRED" if state == STATE_NOT_LOGGED_IN else "NETWORK_ERROR"
                )
                detail = login_detail[:500]
            else:
                self._configure_search(
                    probe.crawler,
                    probe,
                    query=str(message.get("query") or ""),
                    max_results=int(message.get("max_results") or 10),
                    run_dir=run_dir,
                )
                await probe.crawler.search()
                _progress("search_finished", platform)
        except SystemExit as exc:
            error_code = "NETWORK_ERROR"
            detail = f"SystemExit(code={exc.code!r})"
        except json.JSONDecodeError:
            error_code = "PARSE_ERROR"
            detail = "JSONDecodeError"
        except Exception as exc:
            error_code = "NETWORK_ERROR"
            detail = _error_detail(exc)
        finally:
            if probe is not None:
                with contextlib.suppress(Exception):
                    await probe.cleanup(close_browser=False)
        self._mark_lost_if_unhealthy()
        if self.lost and error_code is None:
            error_code = "SESSION_LOST"
            detail = "browser session disconnected"
        return {
            "type": "result",
            "request_id": message.get("request_id"),
            "command": "search",
            "platform": platform,
            "ok": error_code is None,
            "error_code": error_code,
            "message": detail,
            "run_id": run_dir.name,
            "elapsed_ms": int((time.monotonic() - started) * 1000),
        }

    async def _execute(self, message: dict[str, Any]) -> dict[str, Any]:
        command = str(message.get("command") or "")
        timeout_seconds = max(int(message.get("timeout_seconds") or 600), 1)
        operation = (
            self._verify_login(message)
            if command == "verify_login"
            else self._search(message)
        )
        task = asyncio.create_task(operation)
        self.current_task = task
        try:
            return await asyncio.wait_for(task, timeout=timeout_seconds)
        except asyncio.TimeoutError:
            return {
                "type": "result",
                "request_id": message.get("request_id"),
                "command": command,
                "platform": str(message.get("platform") or ""),
                "state": STATE_CHECK_ERROR if command == "verify_login" else None,
                "ok": False,
                "error_code": "NETWORK_ERROR",
                "message": f"command timed out after {timeout_seconds}s",
                "timeout": True,
                "login_attempted": False,
            }
        except asyncio.CancelledError:
            if self.parent_dead:
                raise ParentDied() from None
            raise
        finally:
            self.current_task = None
            self._mark_lost_if_unhealthy()

    async def _read_message(self) -> Optional[dict[str, Any]]:
        line = await asyncio.to_thread(sys.stdin.readline)
        if not line:
            return None
        if not line.strip():
            return {}
        message = json.loads(line)
        if not isinstance(message, dict):
            raise ValueError("protocol message must be an object")
        return message

    async def command_loop(self) -> None:
        init = await self._read_message()
        if not init or init.get("type") != "init":
            raise ValueError("first protocol message must be init")
        chain = init.get("platform_chain")
        if not isinstance(chain, list) or not chain:
            raise ValueError("platform_chain must be a non-empty list")
        if any(platform not in PLATFORMS for platform in chain):
            raise ValueError("platform_chain contains unsupported platform")
        self.platform_chain = tuple(str(platform) for platform in chain)
        self.cdp_port = int(init.get("cdp_port") or 9222)
        self.headless = bool(init.get("headless", False))
        self.save_root = str(init.get("save_root") or "")
        self.session_id = str(init.get("session_id") or self.session_id)
        self.summary["session_id"] = self.session_id
        if not self.save_root:
            raise ValueError("save_root is required")
        await self.start()

        while not self.parent_dead:
            message = await self._read_message()
            if message is None:
                break
            if not message:
                continue
            if message.get("type") == "close":
                break
            if message.get("type") == "ping":
                _emit({"type": "pong", "healthy": self._healthy()})
                continue
            if message.get("type") != "command":
                _emit(
                    {
                        "type": "protocol_error",
                        "request_id": message.get("request_id"),
                        "message": "unknown message type",
                    }
                )
                continue
            request_id = message.get("request_id")
            if request_id in self.seen_requests:
                _emit(
                    {
                        "type": "protocol_error",
                        "request_id": request_id,
                        "message": "duplicate request_id",
                    }
                )
                continue
            self.seen_requests.add(request_id)
            command = message.get("command")
            if command not in ("verify_login", "search"):
                _emit(
                    {
                        "type": "result",
                        "request_id": request_id,
                        "command": command,
                        "ok": False,
                        "error_code": "NETWORK_ERROR",
                        "message": "unknown command",
                    }
                )
                continue
            result = await self._execute(message)
            _emit(result)

    async def cleanup(self) -> None:
        if self.closed:
            return
        started = time.monotonic()
        if self.parent_watch is not None:
            await self.parent_watch.stop()
        if self.current_task is not None and not self.current_task.done():
            self.current_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self.current_task
        if self.manager is not None:
            with contextlib.suppress(Exception):
                await self.manager.cleanup(force=True)
            with contextlib.suppress(Exception):
                _cleanup_profile_browsers()
        if self.playwright is not None:
            with contextlib.suppress(Exception):
                await self.playwright.stop()
        if self.original_show_qrcode is not None:
            utils.show_qrcode = self.original_show_qrcode
        self.closed = True
        self.ready = False
        self.summary["closed"] = True
        self.summary["cleanup_ms"] = int((time.monotonic() - started) * 1000)
        _emit({"type": "session_closed", **self.summary})


async def run_session(init: dict[str, Any], *, parent_pid: int, remigrate_profile: bool) -> int:
    session = WebTopicSession(
        session_id=str(init.get("session_id") or "mc-web-topic"),
        platform_chain=tuple(init.get("platform_chain") or PLATFORMS),
        cdp_port=int(init.get("cdp_port") or 9222),
        headless=bool(init.get("headless", False)),
        save_root=str(init.get("save_root") or ""),
        parent_pid=parent_pid,
        remigrate_profile=remigrate_profile,
    )
    try:
        await session.command_loop()
        return 0
    except ParentDied:
        return 1
    except asyncio.CancelledError:
        return 1 if session.parent_dead else 0
    except Exception as exc:
        _emit({"type": "fatal", "message": _error_detail(exc)})
        return 1
    finally:
        await session.cleanup()


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="MediaCrawler single-browser web topic session")
    parser.add_argument("--parent-pid", required=True, type=int)
    parser.add_argument("--remigrate-profile", action="store_true")
    parser.add_argument("--cleanup-profile", action="store_true")
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    if args.cleanup_profile:
        _cleanup_profile_browsers()
        return 0
    return asyncio.run(
        run_session(
            {},
            parent_pid=args.parent_pid,
            remigrate_profile=args.remigrate_profile,
        )
    )


if __name__ == "__main__":
    raise SystemExit(main())
