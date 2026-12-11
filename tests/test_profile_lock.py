"""Profile 跨进程独占锁(§5.4)单测:不启动真实浏览器,只验证锁协议与陈旧回收。"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from tools.edge_profile import EdgeProfileLockedError
from tools.profile_lock import LockInfo, ProfileLock, lock_path_for, lock_is_stale


def _lock(tmp_path: Path, **kwargs) -> ProfileLock:
    return ProfileLock(tmp_path / "user_data", session_id=kwargs.pop("session_id", "s1"), **kwargs)


def test_acquire_writes_owner_metadata_without_secrets(tmp_path: Path) -> None:
    lock = _lock(tmp_path)
    info = lock.acquire()

    assert isinstance(info, LockInfo)
    assert info.pid == os.getpid()
    payload = json.loads(lock.lock_path.read_text(encoding="utf-8"))
    assert payload["session_id"] == "s1"
    assert payload["pid"] == os.getpid()
    assert set(payload) == {"pid", "session_id", "profile_path", "host", "acquired_at"}
    lock.release()
    assert not lock.lock_path.exists()


def test_lock_file_sits_next_to_profile_not_inside(tmp_path: Path) -> None:
    """锁文件不写进 Edge User Data 内部,避免被浏览器当成配置。"""
    profile_dir = tmp_path / "User Data"
    lock_path = lock_path_for(profile_dir)
    assert lock_path.parent == tmp_path
    assert lock_path.name == "User Data.mcprofile.lock"


def test_live_owner_within_same_process_does_not_block_itself(tmp_path: Path) -> None:
    first = _lock(tmp_path)
    first.acquire()
    assert first.is_held_by_other_live_process() is False  # 同 PID 不算他人
    first.release()


def test_second_session_is_rejected_when_owner_alive(tmp_path: Path) -> None:
    first = _lock(tmp_path)
    first.acquire()
    try:
        # 模拟锁由另一个**仍存活**的进程持有
        payload = json.loads(first.lock_path.read_text(encoding="utf-8"))
        payload["pid"] = 424242
        first.lock_path.write_text(json.dumps(payload), encoding="utf-8")

        second = _lock(tmp_path, session_id="s2", timeout=0.05, poll_interval=0.01)
        second._pid_check = lambda pid: pid == 424242
        with pytest.raises(EdgeProfileLockedError) as excinfo:
            second.acquire()
        assert "另一个 MediaCrawler 会话" in str(excinfo.value)
        assert "s1" in str(excinfo.value)
        assert first.lock_path.exists()
    finally:
        first.lock_path.unlink(missing_ok=True)
        first.release()


def test_stale_lock_is_reclaimed_when_owner_exited(tmp_path: Path) -> None:
    lock = _lock(tmp_path)
    lock.acquire()
    # 模拟:锁记录的进程已退出(崩溃/被 kill)
    payload = json.loads(lock.lock_path.read_text(encoding="utf-8"))
    payload["pid"] = 999999
    lock.lock_path.write_text(json.dumps(payload), encoding="utf-8")
    assert lock_is_stale(lock.lock_path) is True

    second = _lock(tmp_path, session_id="s2", timeout=1.0, poll_interval=0.01)
    second._pid_check = lambda pid: False
    info = second.acquire()
    assert info.session_id == "s2"
    second.release()


def test_corrupt_lock_is_not_deleted_immediately(tmp_path: Path) -> None:
    """损坏锁文件不能"看到就删";必须等超过轮询窗口才允许回收(§5.4)。"""
    lock = _lock(tmp_path, timeout=0.05, poll_interval=0.01)
    lock.lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock.lock_path.write_text("{not-json", encoding="utf-8")
    with pytest.raises(EdgeProfileLockedError):
        lock.acquire()
    assert lock.lock_path.exists()


def test_release_does_not_remove_other_process_lock(tmp_path: Path) -> None:
    lock = _lock(tmp_path)
    lock.lock_path.parent.mkdir(parents=True, exist_ok=True)
    foreign = {
        "pid": 424242,
        "session_id": "other",
        "profile_path": str(tmp_path / "user_data"),
        "host": "h",
        "acquired_at": "t",
    }
    lock.lock_path.write_text(json.dumps(foreign), encoding="utf-8")
    lock.release()
    assert lock.lock_path.exists()


def test_describe_reports_owner_and_liveness(tmp_path: Path) -> None:
    lock = _lock(tmp_path)
    assert lock.describe()["held"] is False
    lock.acquire()
    described = lock.describe()
    assert described["held"] is True
    assert described["owner_pid"] == os.getpid()
    assert described["owner_alive"] is True
    assert described["session_id"] == "s1"
    lock.release()
