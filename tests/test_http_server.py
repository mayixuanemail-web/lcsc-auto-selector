"""在线 HTTP/SSE 双协议 MCP Server 与 Token 鉴权中间件测试。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import re
import secrets
import socket
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlparse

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
            assert h_json["multi_account_enabled"] is True
            assert h_json["account_count"] >= 1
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
            assert {
                "list_accounts",
                "add_account",
                "switch_account",
                "update_account",
                "remove_account",
                "import_account_cookies",
            }.issubset(names)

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


@pytest.mark.asyncio
async def test_oauth21_discovery_dcr_pkce_consent_refresh_and_mcp_call(tmp_path: Path) -> None:
    """完整端到端测试 Gemini 所需的标准 MCP OAuth 2.1 + PKCE + DCR + 交互授权 + 令牌刷新流程。"""
    port = _pick_free_port()
    base_url = f"http://127.0.0.1:{port}"
    admin_secret = "owner_secret_oauth_test_12345"
    state_file = tmp_path / "oauth_state.json"

    app = create_http_app(
        auth_token=admin_secret,
        public_url=base_url,
        oauth_state_file=state_file,
        enable_streamable_http=True,
        enable_sse=True,
    )
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())

    try:
        async with httpx.AsyncClient(timeout=5.0, follow_redirects=False) as http:
            for _ in range(40):
                try:
                    if (await http.get(f"{base_url}/health")).status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(0.05)

            # 1. 未认证请求 /mcp 必须返回 401 并带标准 WWW-Authenticate resource_metadata
            unauth = await http.post(f"{base_url}/mcp", json={})
            assert unauth.status_code == 401
            www_auth = unauth.headers.get("www-authenticate", "")
            assert "resource_metadata=" in www_auth
            assert "/.well-known/oauth-protected-resource/mcp" in www_auth

            # 2. RFC 9728 受保护资源元数据（带 /mcp 路径与根路径回退均需可用）
            prm = (await http.get(f"{base_url}/.well-known/oauth-protected-resource/mcp")).json()
            assert prm["resource"] == f"{base_url}/mcp"
            assert prm["authorization_servers"] == [f"{base_url}/"] or prm["authorization_servers"] == [base_url]
            prm_root = (await http.get(f"{base_url}/.well-known/oauth-protected-resource")).json()
            assert prm_root["resource"] == f"{base_url}/mcp"

            # 3. RFC 8414 授权服务器元数据
            asm = (await http.get(f"{base_url}/.well-known/oauth-authorization-server")).json()
            assert asm["registration_endpoint"].endswith("/register")
            assert asm["authorization_endpoint"].endswith("/authorize")
            assert asm["token_endpoint"].endswith("/token")
            assert "S256" in asm["code_challenge_methods_supported"]

            # 4. RFC 7591 动态客户端注册（模拟 Gemini 注册）
            reg_resp = await http.post(
                f"{base_url}/register",
                json={
                    "client_name": "Gemini Test Client",
                    "redirect_uris": ["https://gemini.google.com/oauth/callback"],
                    "grant_types": ["authorization_code", "refresh_token"],
                    "response_types": ["code"],
                    "token_endpoint_auth_method": "client_secret_post",
                },
            )
            assert reg_resp.status_code == 201
            reg_data = reg_resp.json()
            client_id = reg_data["client_id"]
            client_secret = reg_data["client_secret"]
            assert state_file.is_file()

            # 5. 生成 S256 PKCE 参数并请求 /authorize -> 重定向至 /oauth/consent
            code_verifier = secrets.token_urlsafe(48)
            digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
            code_challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")

            auth_resp = await http.get(
                f"{base_url}/authorize",
                params={
                    "response_type": "code",
                    "client_id": client_id,
                    "redirect_uri": "https://gemini.google.com/oauth/callback",
                    "code_challenge": code_challenge,
                    "code_challenge_method": "S256",
                    "state": "xyz_state_123",
                    "resource": f"{base_url}/mcp",
                },
            )
            assert auth_resp.status_code == 302
            consent_url = auth_resp.headers["location"]
            assert "/oauth/consent?request_id=" in consent_url

            # 6. 打开授权确认页，提取 CSRF Token；先试错误密码（返回 403），再用正确密码批准（返回 302 带 code）
            consent_page = await http.get(consent_url)
            assert consent_page.status_code == 200
            assert "Gemini Test Client" in consent_page.text
            req_id = parse_qs(urlparse(consent_url).query)["request_id"][0]
            csrf_m = re.search(r'name="csrf_token"\s+value="([^"]+)"', consent_page.text)
            assert csrf_m is not None
            csrf_token = csrf_m.group(1)

            bad_approve = await http.post(
                f"{base_url}/oauth/consent",
                data={
                    "request_id": req_id,
                    "csrf_token": csrf_token,
                    "action": "approve",
                    "secret": "wrong_password",
                },
            )
            assert bad_approve.status_code == 403

            ok_approve = await http.post(
                f"{base_url}/oauth/consent",
                data={
                    "request_id": req_id,
                    "csrf_token": csrf_token,
                    "action": "approve",
                    "secret": admin_secret,
                },
            )
            assert ok_approve.status_code == 302
            cb_url = ok_approve.headers["location"]
            cb_qs = parse_qs(urlparse(cb_url).query)
            assert cb_qs["state"] == ["xyz_state_123"]
            auth_code = cb_qs["code"][0]

            # 7. 用授权码 + PKCE code_verifier 换取 OAuth Access Token 与 Refresh Token
            tok_resp = await http.post(
                f"{base_url}/token",
                data={
                    "grant_type": "authorization_code",
                    "code": auth_code,
                    "redirect_uri": "https://gemini.google.com/oauth/callback",
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "code_verifier": code_verifier,
                    "resource": f"{base_url}/mcp",
                },
            )
            assert tok_resp.status_code == 200
            tok_data = tok_resp.json()
            access_token = tok_data["access_token"]
            refresh_token = tok_data["refresh_token"]
            assert access_token.startswith("lcsc_at_")
            assert refresh_token.startswith("lcsc_rt_")

            # 8. 使用 OAuth Access Token 连接 Streamable HTTP /mcp 并列出工具
            async with (
                streamablehttp_client(
                    f"{base_url}/mcp",
                    headers={"Authorization": f"Bearer {access_token}"},
                ) as (read_s, write_s, _),
                ClientSession(read_s, write_s) as session,
            ):
                await session.initialize()
                tools = await session.list_tools()
                assert "search_components" in {t.name for t in tools.tools}

            # 9. 使用 Refresh Token 刷新换取新令牌
            ref_resp = await http.post(
                f"{base_url}/token",
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                    "client_id": client_id,
                    "client_secret": client_secret,
                },
            )
            assert ref_resp.status_code == 200
            new_access = ref_resp.json()["access_token"]
            assert new_access != access_token

            # 10. 向后兼容：静态 LCSC_MCP_AUTH_TOKEN 依然可直接作为 Bearer Token 访问 /mcp
            async with (
                streamablehttp_client(
                    f"{base_url}/mcp",
                    headers={"Authorization": f"Bearer {admin_secret}"},
                ) as (read_s2, write_s2, _),
                ClientSession(read_s2, write_s2) as session2,
            ):
                await session2.initialize()
                tools2 = await session2.list_tools()
                assert len(tools2.tools) >= 15
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, timeout=5.0)


@pytest.mark.asyncio
async def test_http_mcp_multi_account_tools_end_to_end(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证在线 HTTP MCP (/mcp) 端到端调用多账号管理工具（隔离 tmp_path，不污染本地 .browser_data）。"""
    import json

    from lcsc_mcp import server as mcp_server
    from lcsc_mcp.accounts import AccountManager

    isolated_mgr = AccountManager(browser_data_dir=tmp_path)
    monkeypatch.setattr(mcp_server.client, "account_manager", isolated_mgr)

    token = "multi_account_http_test_token"
    async with (
        _run_test_http_server(token) as base_url,
        streamablehttp_client(
            f"{base_url}/mcp",
            headers={"Authorization": f"Bearer {token}"},
        ) as (read_s, write_s, _),
        ClientSession(read_s, write_s) as session,
    ):
        await session.initialize()

        # 1. list_accounts 初始仅含 default
        r_list = await session.call_tool("list_accounts", {})
        assert not r_list.isError
        data_list = json.loads(r_list.content[0].text)  # type: ignore[union-attr]
        assert data_list["active_account"] == "default"
        assert data_list["total"] == 1

        # 2. add_account 新增 work 并切换激活
        r_add = await session.call_tool(
            "add_account",
            {"account_id": "work", "label": "公司号", "notes": "团队备料", "set_active": True},
        )
        assert not r_add.isError
        data_add = json.loads(r_add.content[0].text)  # type: ignore[union-attr]
        assert data_add["active_account"] == "work"
        assert (tmp_path / "accounts" / "work").is_dir()

        # 3. update_account 更新备注
        r_upd = await session.call_tool(
            "update_account",
            {"account_id": "work", "label": "公司主力采购号"},
        )
        assert not r_upd.isError
        data_upd = json.loads(r_upd.content[0].text)  # type: ignore[union-attr]
        assert data_upd["account"]["label"] == "公司主力采购号"

        # 4. switch_account 切回 default
        r_sw = await session.call_tool("switch_account", {"account_id": "default"})
        assert not r_sw.isError
        assert json.loads(r_sw.content[0].text)["active_account"] == "default"  # type: ignore[union-attr]

        # 5. remove_account 删除 work 及独立目录
        r_rm = await session.call_tool(
            "remove_account",
            {"account_id": "work", "delete_browser_data": True},
        )
        assert not r_rm.isError
        data_rm = json.loads(r_rm.content[0].text)  # type: ignore[union-attr]
        assert data_rm["removed_account"] == "work"
        assert data_rm["deleted_browser_data"] is True
        assert not (tmp_path / "accounts" / "work").exists()
