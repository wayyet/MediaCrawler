# -*- coding: utf-8 -*-
"""Profile 跨进程独占锁(MC-EDGE-AUTH-20261211-01 §5.4)。

约束:
1. 同一 Profile 同一时刻只允许一个 MediaCrawler 会话持有写锁;
2. 必须是跨进程锁,不能只用 asyncio.Lock(PID 不同即不同进程);
3. 锁文件记录 PID / 启动时间 / Profile / 会话 ID,便于定位占用者;
4. 占用进程仍存活 → 拒绝;占用进程已退出 → 允许安全回收(不能只看文件存在);
5. 锁信息不含 Cookie/Token。
"""
from __future__ import annotations

import json
import os
import platform
import socket
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

LOCK_SUFFIX = ".mcprofile.lock"
_DEFAULT_POLL_SECONDS = 0.25


@dataclass
class LockInfo:
    pid: int
    session_id: str
    profile_path: str
    host: str
    acquired_at: str

    @property
    def profile_label(self) -> str:
        from tools.edge_profile import profile_label

        return profile_label(Path(self.profile_path))


def lock_path_for(profile_path: Path | str) -> Path:
    """锁文件放在 Profile 目录**旁边**,不写进 Edge User Data 内部。"""
    target = Path(profile_path)
    return target.parent / (target.name + LOCK_SUFFIX)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if platform.system() == "Windows":
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(0x1000, False, int(pid))  # QUERY_LIMITED_INFORMATION
        if not handle:
            # 拒绝访问说明进程存在但权限不足,仍视为存活(保守,不误删他人锁)
            return ctypes.get_last_error() == 5
        try:
            exit_code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def read_lock(lock_path: Path) -> Optional[dict[str, Any]]:
    try:
        payload = json.loads(lock_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def lock_is_stale(lock_path: Path) -> bool:
    """锁文件存在但占用进程已退出 → 陈旧(可回收)。"""
    payload = read_lock(lock_path)
    if payload is None:
        return True
    try:
        pid = int(payload.get("pid") or 0)
    except (TypeError, ValueError):
        return True
    return not _pid_alive(pid)


class ProfileLock:
    """原子创建的 Profile 独占锁(`O_CREAT | O_EXCL`)。"""

    def __init__(
        self,
        profile_path: Path | str,
        *,
        session_id: str = "",
        timeout: float = 30.0,
        poll_interval: float = _DEFAULT_POLL_SECONDS,
        pid_check: Optional[Any] = None,
    ) -> None:
        self.profile_path = Path(profile_path)
        self.lock_path = lock_path_for(self.profile_path)
        self.session_id = str(session_id or "")
        self.timeout = float(timeout)
        self.poll_interval = max(float(poll_interval), 0.01)
        self._pid_check = pid_check or _pid_alive
        self.info: Optional[LockInfo] = None

    # ---- 采集/回收 -------------------------------------------------------
    def owner(self) -> Optional[dict[str, Any]]:
        return read_lock(self.lock_path)

    def is_held_by_other_live_process(self) -> bool:
        payload = self.owner()
        if payload is None:
            return False
        try:
            pid = int(payload.get("pid") or 0)
        except (TypeError, ValueError):
            return False
        if pid == os.getpid():
            return False
        return bool(self._pid_check(pid))

    def _reclaim_if_stale(self) -> bool:
        payload = self.owner()
        if payload is None:
            # 读到损坏/半写文件:只有当 mtime 已过 poll 窗口才回收,避免抢半成品
            try:
                age = time.time() - self.lock_path.stat().st_mtime
            except OSError:
                return True
            return age > max(self.poll_interval * 4, 1.0)
        try:
            pid = int(payload.get("pid") or 0)
        except (TypeError, ValueError):
            pid = 0
        if pid and self._pid_check(pid):
            return False
        try:
            self.lock_path.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            return False
        return True

    # ---- 获取/释放 -------------------------------------------------------
    def acquire(self) -> LockInfo:
        from tools.edge_profile import EdgeProfileLockedError

        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        info = LockInfo(
            pid=os.getpid(),
            session_id=self.session_id,
            profile_path=str(self.profile_path),
            host=socket.gethostname(),
            acquired_at=datetime.now(timezone.utc).isoformat(),
        )
        deadline = time.monotonic() + max(self.timeout, 0.0)
        while True:
            try:
                fd = os.open(str(self.lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                if self._reclaim_if_stale():
                    continue
                if time.monotonic() >= deadline:
                    owner = self.owner() or {}
                    raise EdgeProfileLockedError(
                        "另一个 MediaCrawler 会话正在使用该 Profile"
                        f"(pid={owner.get('pid')}, session={owner.get('session_id')}, "
                        f"profile={self.lock_path.parent.name})"
                    )
                time.sleep(self.poll_interval)
                continue
            try:
                os.write(fd, json.dumps(asdict(info), ensure_ascii=False).encode("utf-8"))
            finally:
                os.close(fd)
            self.info = info
            return info

    def release(self) -> None:
        payload = self.owner()
        self.info = None
        if payload is not None:
            try:
                if int(payload.get("pid") or 0) != os.getpid():
                    return  # 不是我持有的锁,不动
            except (TypeError, ValueError):
                return
        try:
            self.lock_path.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass

    # ---- 诊断 -----------------------------------------------------------
    def describe(self) -> dict[str, Any]:
        payload = self.owner()
        if payload is None:
            return {"lock_path": str(self.lock_path), "held": False}
        try:
            pid = int(payload.get("pid") or 0)
        except (TypeError, ValueError):
            pid = 0
        return {
            "lock_path": str(self.lock_path),
            "held": True,
            "owner_pid": pid,
            "owner_alive": bool(pid and self._pid_check(pid)),
            "session_id": payload.get("session_id"),
        }
