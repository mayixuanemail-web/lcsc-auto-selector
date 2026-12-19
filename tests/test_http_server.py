"""在线 HTTP/SSE 双协议 MCP Server 与 Token 鉴权中间件测试。"""

from __future__ import annotations

import asyncio
import socket
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
import pytest
import uvicorn
from mcp import ClientSession
from mcp.client.sse import sse_client
from mcp.client.streamable_http import streamablehttp_client

from lcsc_mcp.server import create_http_app, main


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@asynccontextmanager
async def _run_test_http_server(auth_token: str) -> AsyncIterator[str]:
    port = _pick_free_port()
    app = create_http_app(auth_token=auth_token, enable_streamable_http=True, enable_sse=True)
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    base_url = f"http://127.0.0.1:{port}"

    try:
        async with httpx.AsyncClient() as http:
            for _ in range(40):
                try:
                    r = await http.get(f"{base_url}/health", timeout=0.5)
                    if r.status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(0.05)
        yield base_url
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, timeout=5.0)


@pytest.mark.asyncio
async def test_http_server_auth_health_streamable_http_and_sse() -> None:
    """验证 /health 探活、无令牌/错令牌返回 401、Bearer Streamable HTTP (/mcp) 与 ?token= SSE (/sse) 双协议握手及工具调用。"""
    token = "test_secret_token_lcsc_987654"
    async with _run_test_http_server(token) as base_url:
        async with httpx.AsyncClient(timeout=5.0) as http:
            # 1. /health 无需鉴权即可探活
            h = await http.get(f"{base_url}/health")
            assert h.status_code == 200
            h_json = h.json()
            assert h_json["status"] == "ok"
            assert h_json["auth_required"] is True
            assert h_json["endpoints"] == {"streamable_http": "/mcp", "sse": "/sse"}

            # 2. 缺少 Token 或错误 Token 必须拦截返回 401
            r_no_auth = await http.post(f"{base_url}/mcp", json={})
            assert r_no_auth.status_code == 401
            r_bad_auth = await http.get(
                f"{base_url}/sse",
                headers={"Authorization": "Bearer wrong_token"},
            )
            assert r_bad_auth.status_code == 401

        # 3. Streamable HTTP (/mcp) 使用 Bearer Token 完成真实 MCP 握手与纯精算工具调用
        async with (
            streamablehttp_client(
                f"{base_url}/mcp",
                headers={"Authorization": f"Bearer {token}"},
            ) as (read_s, write_s, _),
            ClientSession(read_s, write_s) as session,
        ):
            await session.initialize()
            tools = await session.list_tools()
            names = {t.name for t in tools.tools}
            assert "search_components" in names
            assert "find_coupon_filler_bundle" in names

            res = await session.call_tool(
                "calculate_coupon_plan",
                {
                    "candidates": [
                        {
                            "product_code": "C53198518",
                            "brand_name": "FAUKU(高芯电子)",
                            "model": "GXTC252010-4R7-MT",
                            "package": "1008",
                            "stock": 5000,
                            "min_order_qty": 20,
                            "step_qty": 20,
                            "price_tiers": [{"min_qty": 20, "unit_price": 0.2165}],
                            "available_coupons": [
                                {
                                    "coupon_id": "67600",
                                    "brand_name": "FAUKU(高芯电子)",
                                    "threshold": 21.0,
                                    "discount": 20.0,
                                }
                            ],
                        }
                    ],
                    "desired_qty": 20,
                },
            )
            assert not res.isError
            assert "1.65" in str(res.content)

        # 4. SSE (/sse?token=...) 即使客户端未在 /messages 重复带 Header，也能依靠会话鉴权完成握手与调用
        async with (
            sse_client(f"{base_url}/sse?token={token}") as (read_sse, write_sse),
            ClientSession(read_sse, write_sse) as sse_session,
        ):
            await sse_session.initialize()
            sse_tools = await sse_session.list_tools()
            assert "plan_multi_brand_order" in {t.name for t in sse_tools.tools}


def test_http_server_refuses_non_loopback_without_token() -> None:
    """验证绑定 0.0.0.0 且未提供 Token 时默认拒绝启动（fail-closed 安全保护）。"""
    with pytest.raises(SystemExit) as exc_info:
        main(["--transport", "http", "--host", "0.0.0.0", "--port", "8765", "--token", ""])
    assert "安全拦截" in str(exc_info.value)
