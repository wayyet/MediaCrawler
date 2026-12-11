# -*- coding: utf-8 -*-
# Copyright (c) 2025 relakkes@gmail.com
#
# This file is part of MediaCrawler project.
# Repository: https://github.com/NanmiCoder/MediaCrawler/blob/main/tools/browser_launcher.py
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
import platform
import subprocess
import time
import socket
import signal
from typing import Optional, List, Tuple
import asyncio
from pathlib import Path

from tools import utils


class BrowserLauncher:
    """
    Browser launcher for detecting and launching user's Chrome/Edge browser
    Supports Windows and macOS systems
    """

    def __init__(self):
        self.system = platform.system()
        self.browser_process = None
        self.debug_port = None
        # [2026-11-21 auto-video-editor 接入固定] 记录本进程启动的专用 profile:
        # Chromium 分离启动后 launcher 进程秒退,真浏览器进程与 Popen 句柄脱钩,
        # cleanup 必须按 --user-data-dir 标记清理真浏览器(见 cleanup)。
        self.user_data_dir = None

    def detect_browser_paths(self) -> List[str]:
        """
        Detect available browser paths in system
        Returns list of browser paths sorted by priority
        """
        paths = []

        if self.system == "Windows":
            # Common Chrome/Edge installation paths on Windows
            possible_paths = [
                # Chrome paths
                os.path.expandvars(r"%PROGRAMFILES%\Google\Chrome\Application\chrome.exe"),
                os.path.expandvars(r"%PROGRAMFILES(X86)%\Google\Chrome\Application\chrome.exe"),
                os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
                # Edge paths
                os.path.expandvars(r"%PROGRAMFILES%\Microsoft\Edge\Application\msedge.exe"),
                os.path.expandvars(r"%PROGRAMFILES(X86)%\Microsoft\Edge\Application\msedge.exe"),
                # Chrome Beta/Dev/Canary
                os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome Beta\Application\chrome.exe"),
                os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome Dev\Application\chrome.exe"),
                os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome SxS\Application\chrome.exe"),
            ]
        elif self.system == "Darwin":  # macOS
            # Common Chrome/Edge installation paths on macOS
            possible_paths = [
                # Chrome paths
                "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                "/Applications/Google Chrome Beta.app/Contents/MacOS/Google Chrome Beta",
                "/Applications/Google Chrome Dev.app/Contents/MacOS/Google Chrome Dev",
                "/Applications/Google Chrome Canary.app/Contents/MacOS/Google Chrome Canary",
                # Edge paths
                "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
                "/Applications/Microsoft Edge Beta.app/Contents/MacOS/Microsoft Edge Beta",
                "/Applications/Microsoft Edge Dev.app/Contents/MacOS/Microsoft Edge Dev",
                "/Applications/Microsoft Edge Canary.app/Contents/MacOS/Microsoft Edge Canary",
            ]
        else:
            # Linux and other systems
            possible_paths = [
                "/usr/bin/google-chrome",
                "/usr/bin/google-chrome-stable",
                "/usr/bin/google-chrome-beta",
                "/usr/bin/google-chrome-unstable",
                "/usr/bin/chromium-browser",
                "/usr/bin/chromium",
                "/snap/bin/chromium",
                "/usr/bin/microsoft-edge",
                "/usr/bin/microsoft-edge-stable",
                "/usr/bin/microsoft-edge-beta",
                "/usr/bin/microsoft-edge-dev",
            ]

        # Check if path exists and is executable
        for path in possible_paths:
            if os.path.isfile(path) and os.access(path, os.X_OK):
                paths.append(path)

        return paths

    def detect_edge_path(self) -> Optional[str]:
        """[MC-EDGE-AUTH-20261211-01 §5.2] 只解析 Microsoft Edge 稳定版路径。

        与 `detect_browser_paths()` 不同,本方法不掺入 Chrome:目标是复用 Edge
        登录态时,程序绝不能被"第一个检测到的浏览器"带去 Chrome。
        """
        from tools.edge_profile import edge_candidate_paths

        for path in edge_candidate_paths():
            if os.path.isfile(path) and os.access(path, os.X_OK):
                return path
        return None

    def detect_chrome_path(self) -> Optional[str]:
        from tools.edge_profile import chrome_candidate_paths

        for path in chrome_candidate_paths():
            if os.path.isfile(path) and os.access(path, os.X_OK):
                return path
        return None

    def verify_browser_executable(self, browser_path: str) -> Tuple[str, str]:
        """启动后自证:返回 (浏览器名, 版本号),用于断言"确实启动了 Edge"(§5.2 第 5 条)。"""
        return self.get_browser_info(browser_path)

    def find_available_port(self, start_port: int = 9222) -> int:
        """
        Find available port
        """
        port = start_port
        while port < start_port + 100:  # Try up to 100 ports
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                    s.bind(('localhost', port))
                    return port
            except OSError:
                port += 1

        raise RuntimeError(f"Cannot find available port, tried {start_port} to {port-1}")

    def launch_browser(self, browser_path: str, debug_port: int, headless: bool = False,
                      user_data_dir: Optional[str] = None,
                      debug_address: str = "0.0.0.0",
                      extra_args: Optional[List[str]] = None,
                      profile_directory: Optional[str] = None) -> subprocess.Popen:
        """
        Launch browser process
        """
        # Basic launch arguments
        args = [
            browser_path,
            f"--remote-debugging-port={debug_port}",
            f"--remote-debugging-address={debug_address}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-timer-throttling",
            "--disable-backgrounding-occluded-windows",
            "--disable-renderer-backgrounding",
            "--disable-features=TranslateUI",
            "--disable-ipc-flooding-protection",
            "--disable-hang-monitor",
            "--disable-prompt-on-repost",
            "--disable-sync",
            "--disable-dev-shm-usage",  # Avoid shared memory issues
            "--no-sandbox",  # Disable sandbox in CDP mode
            # Key anti-detection arguments
            "--disable-blink-features=AutomationControlled",  # Disable automation control flag
            "--exclude-switches=enable-automation",  # Exclude automation switch
            "--disable-infobars",  # Disable info bars
        ]

        # [2026-11-21 auto-video-editor 接入固定] 屏蔽系统代理:本机系统代理
        # (127.0.0.1:3067)会劫持爬取浏览器流量,国内平台(douyin 等)经境外
        # 出口加载 30s 超时 —— dy 探活/生产 NETWORK_ERROR 的网络层根因
        # (受控实验:--no-proxy-server 后 douyin.com 200 直连成功)。
        # 如确需走系统代理,设 MC_CDP_ALLOW_SYSTEM_PROXY=1 退出本行为。
        if os.environ.get("MC_CDP_ALLOW_SYSTEM_PROXY", "").strip() not in ("1", "true", "True"):
            args.append("--no-proxy-server")

        # Headless mode
        if headless:
            args.extend([
                "--headless=new",  # Use new headless mode
                "--disable-gpu",
            ])
        else:
            # Extra arguments for non-headless mode
            args.extend([
                "--start-maximized",  # Maximize window, more like real user
            ])

        # User data directory
        if user_data_dir:
            args.append(f"--user-data-dir={user_data_dir}")
        # Edge/Chromium User Data 根内的 Profile 目录(Default / Profile 1 ...)
        if profile_directory:
            args.append(f"--profile-directory={profile_directory}")
        args.extend(extra_args or [])

        utils.logger.info(f"[BrowserLauncher] Launching browser: {browser_path}")
        utils.logger.info(f"[BrowserLauncher] Debug port: {debug_port}")
        utils.logger.info(f"[BrowserLauncher] Headless mode: {headless}")

        try:
            # On Windows, use CREATE_NEW_PROCESS_GROUP to prevent Ctrl+C from affecting subprocess
            if self.system == "Windows":
                process = subprocess.Popen(
                    args,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=subprocess.CREATE_NEW_PROCESS_GROUP
                )
            else:
                process = subprocess.Popen(
                    args,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    preexec_fn=os.setsid  # Create new process group
                )

            self.browser_process = process
            self.user_data_dir = user_data_dir
            return process

        except Exception as e:
            utils.logger.error(f"[BrowserLauncher] Failed to launch browser: {e}")
            raise

    def wait_for_browser_ready(self, debug_port: int, timeout: int = 30) -> bool:
        """
        Wait for browser to be ready
        """
        utils.logger.info(f"[BrowserLauncher] Waiting for browser to be ready on port {debug_port}...")

        start_time = time.time()
        detached_logged = False
        while time.time() - start_time < timeout:
            # [2026-11-21 auto-video-editor 接入固定] Chromium 分离启动:launcher
            # 进程拉起真浏览器后立即 exit 0,真浏览器继续存活并开调试端口。
            # 进程退出**不是**失败信号,只记一次日志,继续轮询端口 —— 把它当
            # 失败会误杀正常启动(真失败=端口在整个超时窗口内不开)。
            if (
                not detached_logged
                and self.browser_process is not None
                and self.browser_process.poll() is not None
            ):
                detached_logged = True
                utils.logger.info(
                    "[BrowserLauncher] Launcher process exited (Chromium detach "
                    "is normal); keep polling the debug port"
                )
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                    s.settimeout(1)
                    result = s.connect_ex(('localhost', debug_port))
                    if result == 0:
                        utils.logger.info(f"[BrowserLauncher] Browser is ready on port {debug_port}")
                        return True
            except Exception:
                pass

            time.sleep(0.5)

        utils.logger.error(f"[BrowserLauncher] Browser failed to be ready within {timeout} seconds")
        return False

    def get_browser_info(self, browser_path: str) -> Tuple[str, str]:
        """
        Get browser info (name and version)
        """
        try:
            if "chrome" in browser_path.lower():
                name = "Google Chrome"
            elif "edge" in browser_path.lower() or "msedge" in browser_path.lower():
                name = "Microsoft Edge"
            elif "chromium" in browser_path.lower():
                name = "Chromium"
            else:
                name = "Unknown Browser"

            # Try to get version info
            try:
                result = subprocess.run([browser_path, "--version"],
                                      capture_output=True, text=True, encoding='utf-8', errors='ignore', timeout=5)
                version = result.stdout.strip() if result.stdout else "Unknown Version"
            except:
                version = "Unknown Version"

            return name, version

        except Exception:
            return "Unknown Browser", "Unknown Version"

    def kill_stale_profile_browsers(self, user_data_dir: Optional[str]) -> None:
        """[2026-11-21 auto-video-editor 接入固定] 按命令行标记清理占用指定
        profile 的真浏览器进程(Windows)。

        背景:Chromium 分离启动让 launcher 进程秒退、真浏览器与 Popen 句柄
        脱钩,旧 cleanup() 见句柄已退就 return,真浏览器残留并独占 profile,
        下一次 CDP 启动握手给它后秒退、调试端口永远不开 —— console-1d98fe3a7bec
        两平台 60s 超时的根因。标记经环境变量传递,查询脚本自身命令行不含
        标记字面量,避免自匹配;再排除自身 PID 双保险。只影响带本 profile
        路径的进程,用户日常浏览器不受影响。注意:Edge 子进程命令行里路径是
        **带引号**的(--user-data-dir="C:\\..."),带 ``--user-data-dir=`` 前缀
        匹配会在引号处断开 —— 因此只匹配 profile 路径本身。
        """
        if not user_data_dir or self.system != "Windows":
            return
        ps_script = (
            "Get-CimInstance Win32_Process | "
            "Where-Object { $_.CommandLine -like ('*' + $env:MC_PROFILE_UD_MARKER + '*') "
            "-and $_.ProcessId -ne $PID } | "
            "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
        )
        try:
            subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_script],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
                check=False,
                env={**os.environ, "MC_PROFILE_UD_MARKER": str(user_data_dir)},
            )
            utils.logger.info(
                "[BrowserLauncher] Profile-marker cleanup done (stale browsers holding the profile killed if any)"
            )
        except Exception as exc:
            utils.logger.warning(f"[BrowserLauncher] Profile-marker cleanup failed: {exc}")

    def cleanup(self):
        """
        Cleanup resources, close browser process
        """
        if not self.browser_process:
            # [2026-11-21 auto-video-editor 接入固定] 句柄为空也可能有真浏览器
            # 残留(分离启动),按 profile 标记兜底清理。
            if self.user_data_dir:
                self.kill_stale_profile_browsers(self.user_data_dir)
            return

        process = self.browser_process

        if process.poll() is not None:
            # [2026-11-21 auto-video-editor 接入固定] launcher 进程已退是
            # Chromium 分离启动的常态,真浏览器可能仍活着占着 profile ——
            # 不能直接 return,必须按标记清理真浏览器。
            utils.logger.info("[BrowserLauncher] Launcher process already exited; killing any live browser holding the profile")
            self.browser_process = None
            if self.user_data_dir:
                self.kill_stale_profile_browsers(self.user_data_dir)
            return

        utils.logger.info("[BrowserLauncher] Closing browser process...")

        try:
            if self.system == "Windows":
                # First try normal termination
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    utils.logger.warning("[BrowserLauncher] Normal termination timeout, using taskkill to force kill")
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(process.pid)],
                        capture_output=True,
                        check=False,
                        encoding='utf-8',
                        errors='ignore'
                    )
                    process.wait(timeout=5)
                # [2026-11-21 auto-video-editor 接入固定] taskkill /T 杀不到已脱钩
                # 的真浏览器进程,按 profile 标记兜底。
                if self.user_data_dir:
                    self.kill_stale_profile_browsers(self.user_data_dir)
            else:
                pgid = os.getpgid(process.pid)
                try:
                    os.killpg(pgid, signal.SIGTERM)
                except ProcessLookupError:
                    utils.logger.info("[BrowserLauncher] Browser process group does not exist, may have exited")
                else:
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        utils.logger.warning("[BrowserLauncher] Graceful shutdown timeout, sending SIGKILL")
                        os.killpg(pgid, signal.SIGKILL)
                        process.wait(timeout=5)

            utils.logger.info("[BrowserLauncher] Browser process closed")
        except Exception as e:
            utils.logger.warning(f"[BrowserLauncher] Error closing browser process: {e}")
        finally:
            self.browser_process = None
