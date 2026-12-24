"""MCP 结构化审计日志、脱敏压缩与在线 HTTP/Tool 调用追踪测试。"""

from __future__ import annotations

import asyncio
import json
import socket
from pathlib import Path

import httpx
import pytest
import uvicorn
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

from lcsc_mcp import server
from lcsc_mcp.audit import (
    _redact_and_compact,
    configure_audit_log_path,
    summarize_tool_result,
)


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_audit_redacts_secrets_and_compacts_candidates() -> None:
    """验证 Cookie、Token 等敏感字段严格脱敏，大候选集压缩为精简摘要。"""
    redacted = _redact_and_compact(
        {
            "cookies_json": '[{"name":"tgc","value":"SUPER_SECRET_TGC"}]',
            "cookie_header": "tgc=SECRET; sid=123",
            "auth_token": "tok-secret-999",
            "keyword": "内置IC RGB灯珠",
            "candidates": [
                {"product_code": "C41413180", "brand_name": "XINGLIGHT(成兴光)", "specs": {"a": "b"}},
                {"product_code": "C41347988", "brand_name": "TUOZHAN(拓展光电)", "specs": {"a": "b"}},
            ],
        }
    )
    assert "SUPER_SECRET_TGC" not in json.dumps(redacted)
    assert "tok-secret-999" not in json.dumps(redacted)
    assert str(redacted["cookies_json"]).startswith("<redacted:")
    assert str(redacted["cookie_header"]).startswith("<redacted:")
    assert str(redacted["auth_token"]).startswith("<redacted:")
    assert redacted["keyword"] == "内置IC RGB灯珠"
    assert redacted["candidates"]["_summary"] == "list[2]"
    assert redacted["candidates"]["product_codes"] == ["C41413180", "C41347988"]

    summary = summarize_tool_result(
        "search_components",
        [
            {
                "product_code": "C41413180",
                "catalog_id": 13484,
                "catalog_name": "RGB LED(内置IC)",
                "brand_name": "XINGLIGHT(成兴光)",
                "model": "XL-1615RGBC-2812B-S",
                "package": "SMD-4P,1.6x1.5mm",
                "price_tiers": [{"min_qty": 20, "unit_price": 0.2}],
                "available_coupons": [{"coupon_id": "1"}],
            }
        ],
    )
    assert summary["count"] == 1
    assert summary["zero_results"] is False
    assert summary["brands"] == ["XINGLIGHT(成兴光)"]


@pytest.mark.asyncio
async def test_http_audit_middleware_and_tool_recording(tmp_path: Path) -> None:
    """验证在线 HTTP 服务同时记录 HTTP 接入日志与 MCP Tool 调用参数/结果摘要，且关联 IP 与会话 ID。"""
    audit_file = tmp_path / "mcp_audit.jsonl"
    token = "audit-test-secret-token"
    port = _find_free_port()
    app = server.create_http_app(
        auth_token=token,
        audit_log_file=audit_file,
        enable_streamable_http=True,
        enable_sse=False,
    )
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    uv_server = uvicorn.Server(config)
    serve_task = asyncio.create_task(uv_server.serve())

    try:
        for _ in range(50):
            if uv_server.started:
                break
            await asyncio.sleep(0.05)
        assert uv_server.started

        async with httpx.AsyncClient() as hc:
            h_resp = await hc.get(f"http://127.0.0.1:{port}/health")
            assert h_resp.status_code == 200
            assert h_resp.json()["audit_logging"] is True

        async with (
            streamablehttp_client(
                f"http://127.0.0.1:{port}/mcp",
                headers={
                    "Authorization": f"Bearer {token}",
                    "CF-Connecting-IP": "203.0.113.42",
                    "User-Agent": "ExternalTestAgent/1.0",
                },
            ) as (read_s, write_s, _),
            ClientSession(read_s, write_s) as session,
        ):
            await session.initialize()
            tools_resp = await session.list_tools()
            sc = next(t for t in tools_resp.tools if t.name == "search_components")
            assert "exclude_packages" in sc.inputSchema["properties"]

            calc_resp = await session.call_tool(
                "calculate_coupon_plan",
                {
                    "candidates": [
                        {
                            "product_code": "C41413180",
                            "brand_name": "XINGLIGHT(成兴光)",
                            "model": "XL-1615RGBC-2812B-S",
                            "package": "SMD-4P,1.6x1.5mm",
                            "stock": 10000,
                            "min_order_qty": 20,
                            "step_qty": 20,
                            "price_tiers": [{"min_qty": 20, "unit_price": 0.2}],
                            "available_coupons": [
                                {
                                    "coupon_id": "1001",
                                    "brand_name": "XINGLIGHT(成兴光)",
                                    "threshold": 16.0,
                                    "discount": 15.0,
                                }
                            ],
                        }
                    ],
                    "desired_qty": 1,
                },
            )
            assert not calc_resp.isError

        assert audit_file.is_file()
        records = [json.loads(line) for line in audit_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        raw_text = audit_file.read_text(encoding="utf-8")
        # 访问令牌绝不能明文落盘
        assert token not in raw_text

        http_records = [r for r in records if r["event"] == "http_request"]
        tool_records = [r for r in records if r["event"] == "tool_call"]
        assert any(r["path"] == "/mcp" and r["client_ip"] == "203.0.113.42" for r in http_records)
        assert len(tool_records) == 1
        tr = tool_records[0]
        assert tr["tool"] == "calculate_coupon_plan"
        assert tr["status"] == "ok"
        assert tr["client_ip"] == "203.0.113.42"
        assert tr["mcp_session_id"] != ""
        assert tr["args"]["candidates"]["product_codes"] == ["C41413180"]
        assert tr["result_summary"]["top5"][0]["pay"] == 1.0
    finally:
        uv_server.should_exit = True
        await serve_task
        configure_audit_log_path(None)
