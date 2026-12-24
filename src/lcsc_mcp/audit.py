"""MCP 服务结构化审计日志与外部 Agent 调用监测模块。

职责：
1. 以 JSONL 格式持久化记录所有 HTTP/OAuth 接入事件与 MCP Tool 调用轨迹（含耗时、入参、结果摘要与异常）；
2. 同步输出精简可读日志到 stderr/journald，便于 `journalctl --user -u lcsc-mcp -f` 实时观察；
3. 严格脱敏 Cookie、Token、密钥与 OAuth 凭证，并压缩大型候选数组避免日志膨胀。
"""

from __future__ import annotations

import contextvars
import functools
import inspect
import json
import logging
import os
import threading
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

_logger = logging.getLogger("lcsc_mcp.audit")
if not _logger.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("%(levelname)s [audit] %(message)s"))
    _logger.addHandler(_handler)
    _logger.setLevel(logging.INFO)
    _logger.propagate = False

_WRITE_LOCK = threading.Lock()
_AUDIT_LOG_PATH: Path | None = None

# 用于把 HTTP/SSE 层的 client_ip / session_id / user_agent 关联到同请求内触发的 MCP Tool 调用
_REQUEST_CTX: contextvars.ContextVar[dict[str, str] | None] = contextvars.ContextVar(
    "lcsc_mcp_audit_request_ctx",
    default=None,
)

_SENSITIVE_KEY_FRAGMENTS: tuple[str, ...] = (
    "cookie",
    "token",
    "secret",
    "password",
    "passwd",
    "authorization",
    "api_key",
    "apikey",
    "code_verifier",
)


def _now_local_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def configure_audit_log_path(path: str | Path | None) -> Path | None:
    """设置审计 JSONL 文件路径；传入空字符串或 None 表示禁用落盘（仍输出 stderr 日志）。"""
    global _AUDIT_LOG_PATH
    if path is None or str(path).strip() == "":
        _AUDIT_LOG_PATH = None
        return None
    resolved = Path(path).expanduser()
    _AUDIT_LOG_PATH = resolved
    return resolved


def get_audit_log_path() -> Path | None:
    return _AUDIT_LOG_PATH


def set_request_context(ctx: dict[str, str]) -> contextvars.Token[dict[str, str] | None]:
    return _REQUEST_CTX.set(ctx)


def reset_request_context(token: contextvars.Token[dict[str, str] | None]) -> None:
    _REQUEST_CTX.reset(token)


def get_request_context() -> dict[str, str]:
    return dict(_REQUEST_CTX.get() or {})


def _is_sensitive_key(key: str) -> bool:
    low = (key or "").strip().lower().replace("-", "_")
    return any(frag in low for frag in _SENSITIVE_KEY_FRAGMENTS)


def _redact_and_compact(value: Any, *, key_name: str = "", depth: int = 0) -> Any:
    """递归脱敏敏感字段并压缩超长候选列表/字符串，保持审计日志安全可读。"""
    if key_name and _is_sensitive_key(key_name):
        if value in (None, "", [], {}):
            return ""
        size = len(value) if isinstance(value, (str, bytes, list, dict)) else 1
        return f"<redacted:len={size}>"

    if value is None or isinstance(value, (bool, int, float)):
        return value

    if isinstance(value, str):
        if len(value) > 400:
            return f"{value[:380]}...<truncated:len={len(value)}>"
        return value

    if isinstance(value, list):
        # 精算工具传入的大候选集仅保留商品编号与品牌摘要，避免单条日志数十 KB
        if key_name in ("candidates", "filler_candidates") and value and isinstance(value[0], dict):
            codes = [str(item.get("product_code") or "") for item in value[:20] if isinstance(item, dict)]
            brands = sorted(
                {str(item.get("brand_name") or "") for item in value if isinstance(item, dict) and item.get("brand_name")}
            )
            return {
                "_summary": f"list[{len(value)}]",
                "product_codes": [c for c in codes if c],
                "brands": brands[:12],
            }
        if depth >= 3:
            return f"<list:len={len(value)}>"
        compact_items = [
            _redact_and_compact(item, depth=depth + 1) for item in value[:20]
        ]
        if len(value) > 20:
            compact_items.append(f"...<{len(value) - 20} more>")
        return compact_items

    if isinstance(value, dict):
        if depth >= 3:
            return f"<dict:keys={len(value)}>"
        out: dict[str, Any] = {}
        for idx, (k, v) in enumerate(value.items()):
            if idx >= 30:
                out["_truncated_keys"] = len(value) - 30
                break
            ks = str(k)
            out[ks] = _redact_and_compact(v, key_name=ks, depth=depth + 1)
        return out

    return str(value)[:200]


def summarize_tool_result(tool_name: str, result: Any) -> dict[str, Any]:
    """针对不同 MCP Tool 提取高价值诊断摘要，用于快速定位选型/领券/加购问题。"""
    if tool_name == "get_catalog_parameters" and isinstance(result, dict):
        return {
            "catalog_id": result.get("catalog_id"),
            "catalog_name": result.get("catalog_name"),
            "total_in_stock_skus": result.get("total_in_stock_skus"),
            "candidate_catalogs": [
                {
                    "id": c.get("catalog_id"),
                    "name": c.get("catalog_name"),
                    "count": c.get("in_stock_count"),
                }
                for c in (result.get("candidate_catalogs") or [])[:5]
            ],
            "smallest_packages_top5": [
                p.get("package") for p in (result.get("smallest_packages") or [])[:5]
            ],
            "sample_coupon_brand_count": len(result.get("sample_coupon_brands") or []),
            "sample_coupon_brands": [
                b.get("brand_name") for b in (result.get("sample_coupon_brands") or [])[:8]
            ],
        }

    if tool_name == "search_components" and isinstance(result, list):
        brands = sorted({str(c.get("brand_name") or "") for c in result if isinstance(c, dict) and c.get("brand_name")})
        catalogs = sorted(
            {
                f"{c.get('catalog_id')}:{c.get('catalog_name')}"
                for c in result
                if isinstance(c, dict) and c.get("catalog_id") is not None
            }
        )
        sample_items = []
        for c in result[:8]:
            if not isinstance(c, dict):
                continue
            tiers = c.get("price_tiers") or []
            p0 = tiers[0].get("unit_price") if tiers and isinstance(tiers[0], dict) else None
            sample_items.append(
                {
                    "code": c.get("product_code"),
                    "brand": c.get("brand_name"),
                    "model": c.get("model"),
                    "pkg": c.get("package"),
                    "p0": p0,
                    "coupons": len(c.get("available_coupons") or []),
                }
            )
        return {
            "count": len(result),
            "zero_results": len(result) == 0,
            "catalogs": catalogs[:5],
            "brand_count": len(brands),
            "brands": brands[:10],
            "sample_items": sample_items,
        }

    if tool_name == "list_sample_coupons" and isinstance(result, list):
        top_brands = list(
            dict.fromkeys(
                str(c.get("brand_name") or "") for c in result[:20] if isinstance(c, dict) and c.get("brand_name")
            )
        )[:10]
        return {"count": len(result), "top_brands": top_brands}

    if tool_name == "calculate_coupon_plan" and isinstance(result, list):
        top5 = []
        for p in result[:5]:
            if not isinstance(p, dict):
                continue
            cpn = p.get("applied_coupon") or {}
            top5.append(
                {
                    "code": p.get("product_code"),
                    "brand": p.get("brand_name"),
                    "pkg": p.get("package"),
                    "qty": p.get("recommended_qty"),
                    "pay": p.get("final_total"),
                    "eff_unit": p.get("effective_unit_price"),
                    "coupon": f"{cpn.get('threshold')}-{cpn.get('discount')}" if cpn else None,
                }
            )
        return {"count": len(result), "top5": top5}

    if tool_name == "plan_multi_brand_order" and isinstance(result, dict):
        return {
            "total_qty": result.get("total_qty"),
            "total_before_coupon": result.get("total_before_coupon"),
            "total_discount": result.get("total_discount"),
            "total_final_pay": result.get("total_final_pay"),
            "blended_unit_price": result.get("blended_unit_price"),
            "selected_count": len(result.get("selected_plans") or []),
            "coupon_ids_to_claim": result.get("coupon_ids_to_claim") or [],
            "cart_items": result.get("cart_items") or [],
            "summary_note": result.get("summary_note"),
        }

    if tool_name == "find_coupon_filler_bundle" and isinstance(result, dict):
        return {
            "found": result.get("found"),
            "product_code": result.get("product_code"),
            "saved_vs_single_sku": result.get("saved_vs_single_sku"),
            "cart_items": result.get("cart_items") or [],
            "summary_note": result.get("summary_note"),
        }

    if tool_name in ("claim_coupons", "add_to_cart") and isinstance(result, list):
        statuses: dict[str, int] = {}
        for item in result:
            if isinstance(item, dict):
                st = str(item.get("status") or "unknown")
                statuses[st] = statuses.get(st, 0) + 1
        return {
            "count": len(result),
            "statuses": statuses,
            "items": _redact_and_compact(result[:10]),
        }

    if isinstance(result, dict):
        return _redact_and_compact(result)
    if isinstance(result, list):
        return {"count": len(result)}
    return {"type": type(result).__name__}


def record_audit_event(record: dict[str, Any]) -> None:
    """将单条结构化审计记录写入 JSONL 文件并同步输出一行精简日志。"""
    entry = {"ts": _now_local_iso(), **record}
    line = json.dumps(entry, ensure_ascii=False, default=str)

    path = _AUDIT_LOG_PATH
    if path is not None:
        try:
            with _WRITE_LOCK:
                path.parent.mkdir(parents=True, exist_ok=True)
                flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
                fd = os.open(str(path), flags, 0o600)
                try:
                    os.write(fd, (line + "\n").encode("utf-8"))
                finally:
                    os.close(fd)
        except OSError as exc:
            _logger.warning("写入审计日志文件 %s 失败: %s", path, exc)

    event = entry.get("event")
    if event == "tool_call":
        tool = entry.get("tool")
        status = entry.get("status")
        ms = entry.get("duration_ms")
        ip = entry.get("client_ip") or "-"
        sid = (entry.get("mcp_session_id") or "-")[:12]
        args_s = json.dumps(entry.get("args") or {}, ensure_ascii=False)
        if len(args_s) > 220:
            args_s = args_s[:217] + "..."
        if status == "ok":
            res_s = json.dumps(entry.get("result_summary") or {}, ensure_ascii=False)
            if len(res_s) > 260:
                res_s = res_s[:257] + "..."
            _logger.info(
                "TOOL %s [%s %sms] ip=%s sid=%s args=%s -> %s",
                tool,
                status,
                ms,
                ip,
                sid,
                args_s,
                res_s,
            )
        else:
            _logger.error(
                "TOOL %s [ERROR %sms] ip=%s sid=%s args=%s err=%s: %s",
                tool,
                ms,
                ip,
                sid,
                args_s,
                entry.get("error_type"),
                entry.get("error_message"),
            )
    elif event == "http_request":
        path_s = entry.get("path")
        # /health 心跳不刷 stderr，仅落盘 JSONL（异常状态除外）
        status_code = int(entry.get("status_code") or 0)
        if path_s != "/health" or status_code >= 400:
            _logger.info(
                "HTTP %s %s -> %s (%sms) ip=%s auth=%s sid=%s ua=%s",
                entry.get("method"),
                path_s,
                status_code,
                entry.get("duration_ms"),
                entry.get("client_ip") or "-",
                entry.get("auth_scheme") or "none",
                (entry.get("mcp_session_id") or "-")[:12],
                (entry.get("user_agent") or "-")[:60],
            )


def audit_tool(fn: Callable[..., Any]) -> Callable[..., Any]:
    """装饰 MCP Tool 函数，无侵入记录调用参数、耗时、结果摘要与异常（完整保留 FastMCP Schema 签名）。"""
    tool_name = fn.__name__
    sig = inspect.signature(fn)

    def _capture_args(args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
        try:
            bound = sig.bind_partial(*args, **kwargs)
            raw_args = dict(bound.arguments)
        except TypeError:
            raw_args = {**{f"arg_{i}": v for i, v in enumerate(args)}, **kwargs}
        return {k: _redact_and_compact(v, key_name=k) for k, v in raw_args.items()}

    if inspect.iscoroutinefunction(fn):

        @functools.wraps(fn)
        async def _async_wrapper(*args: Any, **kwargs: Any) -> Any:
            started = time.perf_counter()
            req_ctx = get_request_context()
            clean_args = _capture_args(args, kwargs)
            try:
                result = await fn(*args, **kwargs)
            except Exception as exc:
                record_audit_event(
                    {
                        "event": "tool_call",
                        "tool": tool_name,
                        "status": "error",
                        "duration_ms": round((time.perf_counter() - started) * 1000, 1),
                        "client_ip": req_ctx.get("client_ip", ""),
                        "mcp_session_id": req_ctx.get("mcp_session_id", ""),
                        "user_agent": req_ctx.get("user_agent", ""),
                        "args": clean_args,
                        "error_type": type(exc).__name__,
                        "error_message": str(exc)[:500],
                    }
                )
                raise
            record_audit_event(
                {
                    "event": "tool_call",
                    "tool": tool_name,
                    "status": "ok",
                    "duration_ms": round((time.perf_counter() - started) * 1000, 1),
                    "client_ip": req_ctx.get("client_ip", ""),
                    "mcp_session_id": req_ctx.get("mcp_session_id", ""),
                    "user_agent": req_ctx.get("user_agent", ""),
                    "args": clean_args,
                    "result_summary": summarize_tool_result(tool_name, result),
                }
            )
            return result

        return _async_wrapper

    @functools.wraps(fn)
    def _sync_wrapper(*args: Any, **kwargs: Any) -> Any:
        started = time.perf_counter()
        req_ctx = get_request_context()
        clean_args = _capture_args(args, kwargs)
        try:
            result = fn(*args, **kwargs)
        except Exception as exc:
            record_audit_event(
                {
                    "event": "tool_call",
                    "tool": tool_name,
                    "status": "error",
                    "duration_ms": round((time.perf_counter() - started) * 1000, 1),
                    "client_ip": req_ctx.get("client_ip", ""),
                    "mcp_session_id": req_ctx.get("mcp_session_id", ""),
                    "user_agent": req_ctx.get("user_agent", ""),
                    "args": clean_args,
                    "error_type": type(exc).__name__,
                    "error_message": str(exc)[:500],
                }
            )
            raise
        record_audit_event(
            {
                "event": "tool_call",
                "tool": tool_name,
                "status": "ok",
                "duration_ms": round((time.perf_counter() - started) * 1000, 1),
                "client_ip": req_ctx.get("client_ip", ""),
                "mcp_session_id": req_ctx.get("mcp_session_id", ""),
                "user_agent": req_ctx.get("user_agent", ""),
                "args": clean_args,
                "result_summary": summarize_tool_result(tool_name, result),
            }
        )
        return result

    return _sync_wrapper
