"""快手 GraphQL 登录探针精确三态分类器（第14期 Phase 1 补丁真相源）。

目标 revision：NanmiCoder/MediaCrawler @ 09ed1ec62d885dab422a53de999f52ac0bd4966b
补丁目标文件：media_platform/kuaishou/client.py::KuaiShouClient.probe_login_state

根因：上游 request() 在响应含 errors 时抛 DataFetchError(errors_list)；
本地补丁的 probe_login_state() 用 `except Exception: CHECK_ERROR` 把明确的
GraphQL UNAUTHENTICATED（"No Login"）折叠成 CHECK_ERROR → 适配层映射 runtime
→ 前端只显示"检查运行环境"，用户看不到扫码引导。

分类纪律（对齐计划 §7 Phase 1，禁止放宽）：
  - 只有结构化响应里 errors[].extensions.code == "UNAUTHENTICATED"
    且该 error 的 path 首段 == visionProfileUserList（登录探针接口）
    才判 NOT_LOGGED_IN（authentication / AUTH_REQUIRED）。
  - 网络超时、连接失败、HTTP 错误、JSON 损坏、签名失败、协议字段缺失、
    未知 GraphQL error、path 不匹配的 UNAUTHENTICATED → 一律 CHECK_ERROR。
  - 严禁 `except Exception: return NOT_LOGGED_IN`。
  - 不读 Cookie/Token，detail 只含状态码与简短原因。
"""
from __future__ import annotations

import json
from typing import Any

STATE_LOGGED_IN = "LOGGED_IN"
STATE_NOT_LOGGED_IN = "NOT_LOGGED_IN"
STATE_CHECK_ERROR = "CHECK_ERROR"

# login probe 使用的 GraphQL operation；只有该接口的 UNAUTHENTICATED 才是账号未登录证据。
PROBE_OPERATION = "visionProfileUserList"
UNAUTHENTICATED = "UNAUTHENTICATED"


def _extract_errors(payload: Any) -> list[dict[str, Any]] | None:
    """从 DataFetchError.args[0] 或原始响应中提取 GraphQL errors 列表。

    接受两种形态：
      1. list[dict]（KuaiShouClient.request 抛 DataFetchError(data["errors"])）
      2. {"errors": list[dict]}（原始 GraphQL 响应，供 fixture/二次复核）
    任何元素非 dict 或结构不符 → None（视为 CHECK_ERROR，不做字符串猜测）。
    """
    errors: Any = payload
    if isinstance(payload, dict) and "errors" in payload:
        errors = payload.get("errors")
    if not isinstance(errors, (list, tuple)) or not errors:
        return None
    if not all(isinstance(item, dict) for item in errors):
        return None
    return list(errors)


def _is_probe_unauthenticated(error: dict[str, Any], operation: str) -> bool:
    """单项 error 是否构成“登录探针接口的未登录”明确证据。"""
    extensions = error.get("extensions")
    if not isinstance(extensions, dict):
        return False
    if str(extensions.get("code") or "") != UNAUTHENTICATED:
        return False
    path = error.get("path")
    if not isinstance(path, (list, tuple)) or not path:
        return False
    # path 首段必须是探针 operation；不允许全局按 message/cookie 字符串判未登录。
    return str(path[0]) == operation


def classify_response(res: Any, operation: str = PROBE_OPERATION) -> tuple[str, str]:
    """分类 probe_login_state 的**成功返回**响应体（未抛异常路径）。

    - visionProfileUserList.result == 1 → LOGGED_IN
    - result 存在但不是 1 → NOT_LOGGED_IN
    - 结构异常 / 缺失关键字段 → CHECK_ERROR（不吞错、不推断成功）
    """
    if not isinstance(res, dict):
        return (STATE_CHECK_ERROR, "unexpected graphql response shape")
    profile = res.get("visionProfileUserList")
    if not isinstance(profile, dict) or "result" not in profile:
        return (STATE_CHECK_ERROR, "unexpected graphql response shape")
    if profile.get("result") == 1:
        return (STATE_LOGGED_IN, "graphql visionProfileUserList result=1")
    return (
        STATE_NOT_LOGGED_IN,
        f"graphql result={profile.get('result')!r}",
    )


def classify_exception(exc: BaseException, operation: str = PROBE_OPERATION) -> tuple[str, str]:
    """分类 probe_login_state 中 self.post() 抛出的异常。

    只有 DataFetchError 携带的结构化 errors 命中探针 UNAUTHENTICATED 才判
    NOT_LOGGED_IN；其余（超时/连接/HTTP/JSON/签名/未知 GraphQL 错误）一律
    CHECK_ERROR。异常文本只取类型名与截断摘要，不含 Cookie/Token。
    """
    args = getattr(exc, "args", ())
    payload = args[0] if args else None

    # 优先结构化识别（不依赖字符串）：DataFetchError(errors_list)。
    errors = _extract_errors(payload)
    if errors is not None:
        for item in errors:
            if _is_probe_unauthenticated(item, operation):
                return (
                    STATE_NOT_LOGGED_IN,
                    f"graphql {UNAUTHENTICATED} on {operation} probe",
                )
        return (
            STATE_CHECK_ERROR,
            f"{type(exc).__name__}: unclassified graphql error",
        )

    # 受限兼容：仅当异常消息本身是可解析的 JSON，且结构是
    # {"errors":[{"extensions":{"code":"UNAUTHENTICATED"},"path":[...]}]}。
    # 绝不做全局子串匹配；解析失败即 CHECK_ERROR。
    text = str(payload or "")
    if text:
        try:
            parsed = json.loads(text)
        except (ValueError, TypeError):
            parsed = None
        errors = _extract_errors(parsed)
        if errors is not None:
            for item in errors:
                if _is_probe_unauthenticated(item, operation):
                    return (
                        STATE_NOT_LOGGED_IN,
                        f"graphql {UNAUTHENTICATED} on {operation} probe",
                    )

    detail = f"{type(exc).__name__}: {text}"[:500]
    return (STATE_CHECK_ERROR, detail)


def classify_probe(
    *,
    response: Any = None,
    exception: BaseException | None = None,
    operation: str = PROBE_OPERATION,
) -> tuple[str, str]:
    """统一入口：有异常走 classify_exception，否则走 classify_response。"""
    if exception is not None:
        return classify_exception(exception, operation)
    return classify_response(response, operation)
