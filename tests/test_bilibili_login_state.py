# -*- coding: utf-8 -*-
# Copyright (c) 2025 relakkes@gmail.com
#
# This file is part of MediaCrawler project.
# Repository: https://github.com/NanmiCoder/MediaCrawler/blob/main/tests/test_bilibili_login_state.py
# GitHub: https://github.com/NanmiCoder
# Licensed under NON-COMMERCIAL LEARNING LICENSE 1.1
#

"""B 站登录态判定的回归测试。

回归背景：``check_login_state`` 曾经只判断 SESSDATA **是否存在**。当浏览器里
残留一份过期 SESSDATA 时（B 站不会主动清掉它），流程会被判成"登录成功"：
既跳过扫码，又把这份死 cookie 灌给 API client。后果是详情和评论照常爬到
（这两个接口不要求登录），但 playurl 依据 Cookie 定清晰度，视频被静默限制在 480P。

这里只测判定逻辑本身，不启浏览器、不发网络请求。
"""

from __future__ import annotations

import asyncio

from httpx import ConnectError

from media_platform.bilibili.client import BilibiliClient
from media_platform.bilibili.exception import DataFetchError
from media_platform.bilibili.login import is_login_cookie_refreshed

STALE = "sessdata-remaining-from-expired-session"
FRESH = "sessdata-reissued-by-qrcode-scan"


def _probe_client(get_impl):
    """构造一个不依赖 __init__ 的 BilibiliClient,只替换其 nav 请求路径。"""
    client = BilibiliClient.__new__(BilibiliClient)

    async def _get(uri, params=None, enable_params_sign=True):
        return await get_impl(uri)

    client.get = _get
    return client


def test_stale_sessdata_is_not_treated_as_logged_in() -> None:
    """残留的过期 SESSDATA 不能算登录成功（本次回归的核心）"""
    assert is_login_cookie_refreshed({"SESSDATA": STALE}, STALE) is False


def test_absent_sessdata_is_not_logged_in() -> None:
    """完全没有 SESSDATA 时未登录；只有 DedeUserID 不足以证明会话有效"""
    assert is_login_cookie_refreshed({}, "") is False
    assert is_login_cookie_refreshed({"DedeUserID": "434377496"}, "") is False


def test_refreshed_sessdata_is_logged_in() -> None:
    """扫码换发成新值之后才放行"""
    assert is_login_cookie_refreshed({"SESSDATA": FRESH}, STALE) is True


def test_sessdata_appearing_from_nothing_is_logged_in() -> None:
    """本来就没有 SESSDATA（真未登录）时，扫码写进来的任意值都算成功"""
    assert is_login_cookie_refreshed({"SESSDATA": FRESH}, "") is True


# ---------------------------------------------------------------------------
# probe_login_state 三态分类(2026-12-14 第15期:明确认证拒绝 ≠ 普通故障)
# ---------------------------------------------------------------------------
def _probe(get_impl):
    return asyncio.run(_probe_client(get_impl).probe_login_state())


def test_probe_explicit_auth_rejection_is_not_logged_in() -> None:
    """nav 返回明确认证拒绝(账号未登录)→ NOT_LOGGED_IN,允许后续扫码。"""

    async def nav(uri):
        raise DataFetchError("账号未登录")

    state, _ = _probe(nav)
    assert state == "NOT_LOGGED_IN"


def test_probe_other_data_fetch_error_is_check_error() -> None:
    """其它 DataFetchError(如 HTTP 502 / 未知 message)仍 fail-closed。"""

    async def nav(uri):
        raise DataFetchError("HTTP 502")

    state, _ = _probe(nav)
    assert state == "CHECK_ERROR"


def test_probe_json_decode_error_is_check_error() -> None:
    """JSON 解析失败也是 DataFetchError,但绝不能误判成未登录。"""

    async def nav(uri):
        raise DataFetchError("Failed to decode JSON, content: <html>")

    state, _ = _probe(nav)
    assert state == "CHECK_ERROR"


def test_probe_network_error_is_check_error() -> None:
    """连接失败/超时等非 DataFetchError 保持 CHECK_ERROR。"""

    async def nav(uri):
        raise ConnectError("connection refused")

    state, _ = _probe(nav)
    assert state == "CHECK_ERROR"


def test_probe_missing_islogin_is_check_error() -> None:
    """nav 返回非 dict 或缺 isLogin 字段 → CHECK_ERROR。"""

    async def nav_missing(uri):
        return {"code": 0, "data": {}}

    state, _ = _probe(nav_missing)
    assert state == "CHECK_ERROR"
