"""LCSC Auto Selector MCP Server 入口。"""

from __future__ import annotations

import argparse
import hmac
import re
import time
from collections import deque
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import uvicorn
from mcp.server.auth.handlers.metadata import ProtectedResourceMetadataHandler
from mcp.server.auth.provider import ProviderTokenVerifier
from mcp.server.auth.routes import cors_middleware
from mcp.server.auth.settings import (
    AuthSettings,
    ClientRegistrationOptions,
    RevocationOptions,
)
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.auth import ProtectedResourceMetadata
from pydantic import AnyHttpUrl
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from lcsc_mcp.audit import (
    audit_tool,
    configure_audit_log_path,
    get_audit_log_path,
    record_audit_event,
    reset_request_context,
    set_request_context,
)
from lcsc_mcp.client import LCSCClient
from lcsc_mcp.config import LCSCSettings
from lcsc_mcp.models import ComponentCandidate
from lcsc_mcp.oauth import PersonalOAuthProvider, create_consent_routes
from lcsc_mcp.optimizer import build_multi_brand_portfolio, rank_multi_brand_plans

mcp = FastMCP(
    "lcsc-auto-selector",
    instructions=(
        "立创商城（szlcsc.com）自动元器件选型、品牌样品券匹配、凑单精算、多账号管理与购物车自动化助手。"
        "推荐选型流程：1) 可选调用 get_catalog_parameters 了解目标品类参数、封装标签及关联候选分类（candidate_catalogs）；"
        "2) 调用 search_components 检索多厂家有券候选器件与无券低价基准；"
        "3) 调用 calculate_coupon_plan 或 plan_multi_brand_order 精确计算凑单数量与券后成本；"
        "若某高价值样品单价略低于该品牌满减券门槛，可调用 find_coupon_filler_bundle 自动跨分类寻找同品牌极低价凑单品；"
        "4) 多账号管理：可调用 list_accounts / add_account / switch_account / update_account / remove_account 管理多个隔离的立创账号，"
        "在在线/无桌面环境下可调用 import_account_cookies 为指定账号导入登录 Cookie；"
        "5) 经用户确认后调用 claim_coupons 领券并调用 add_to_cart 批量加购（均支持通过可选 account 参数指定目标账号，未传时默认使用当前激活账号；最终结算由用户手动完成）。"
    ),
)
client = LCSCClient()


@mcp.tool()
@audit_tool
async def list_sample_coupons(
    brand_keyword: str | None = None,
    exclude_new_user: bool = True,
    min_discount_rate: float = 0.0,
    max_net_pay: float | None = None,
    exclude_plus_and_student: bool = True,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """查询立创商城当前可用的品牌样品券与满减优惠券。

    Args:
        brand_keyword: 可选品牌名称或 ID 过滤词（如 "微硕"、"UMW"）。
        exclude_new_user: 是否排除商城新人券与品牌首单新人券，默认 True。
        min_discount_rate: 最低理论折扣率（0.0~1.0，例如 0.85 可筛选满16减15/满21减20等高折样品券）。
        max_net_pay: 满门槛后最低实付上限（元，例如设为 15.0 仅保留小额样品券）。
        exclude_plus_and_student: 是否排除 PLUS 会员专享与学生认证专享券，默认 True。
        limit: 返回条数上限，默认 50。
    """
    coupons = await client.fetch_public_coupons(
        brand_keyword=brand_keyword,
        exclude_new_user=exclude_new_user,
        min_discount_rate=min_discount_rate,
        max_net_pay=max_net_pay,
        exclude_plus_and_student=exclude_plus_and_student,
    )
    safe_limit = max(1, min(int(limit or 50), 300))
    return [c.model_dump() for c in coupons[:safe_limit]]


@mcp.tool()
@audit_tool
async def get_catalog_parameters(
    keyword: str,
    catalog_id: int | None = None,
    param_filters: dict[str, str] | None = None,
) -> dict[str, Any]:
    """查询立创商城某元器件品类的可筛选电气参数定义、封装分布（含最小体积封装 `smallest_packages`）及可用样品券品牌。

    在进行高精度参数筛选（如按耐压、电流、导通内阻、感值、容值筛选）前调用本工具，
    可获取准确的 `catalog_id`、关联候选分类 `candidate_catalogs`、标准封装标签及 `param_filters` 参数名称与单位。
    当需求包含“体积尽可能小”等约束时，可传入 `param_filters` 直接查看满足电气条件后的最小可行封装列表。
    """
    return await client.inspect_catalog_parameters(
        keyword=keyword,
        catalog_id=catalog_id,
        param_filters=param_filters,
    )


@mcp.tool()
@audit_tool
async def search_components(
    keyword: str,
    packages: list[str] | None = None,
    exclude_packages: list[str] | None = None,
    in_stock_only: bool = True,
    prefer_coupon_brands: bool = True,
    limit: int = 20,
    catalog_id: int | None = None,
    param_filters: dict[str, str] | None = None,
    brand_keyword: str | None = None,
    diversify_brands: bool = True,
) -> list[dict[str, Any]]:
    """检索立创商城候选元器件，自动匹配品牌样品券并补全阶梯价与关键电气参数。

    Args:
        keyword: 品类关键词、型号或立创商品编号（如 "MOSFET"、"内置IC RGB灯珠"、"C369599"）。
        packages: 期望封装列表（支持自动展开别名与公制/英制尺寸，如 ["TO-252", "PDFN5x6"] 或 ["2020", "1615", "3535"]）。
        exclude_packages: 需排除的封装列表（支持别名与尺寸展开，如 ["5050", "插件"] 自动排除 SMD5050-4P/6P、5x5mm、5.4x5mm 及带 5050 的泛型 SMD 型号）。
        in_stock_only: 是否仅检索现货型号，默认 True。
        prefer_coupon_brands: 是否优先返回有可用样品券的厂家并附带无券最低价对照型号，默认 True。
        limit: 返回候选 SKU 数量上限（1~60），默认 20。
        catalog_id: 可选指定分类 ID（如场效应管为 381、内置IC RGB LED 为 13484）。
        param_filters: 可选结构化电气参数筛选字典，支持离散值、区间及单边比较（自动换算单位），
            例如 `{"类型": "N沟道", "漏源电压": ">=60V", "连续漏极电流": ">=30A", "导通电阻": "<=15mΩ"}`
            或 `{"长度": "<=4mm", "宽度": "<=4mm"}`。
        brand_keyword: 可选限定特定品牌关键词。
        diversify_brands: 开启后在多个有券厂家之间均衡采样，便于跨厂家分单凑券，默认 True。
    """
    candidates = await client.search_components(
        keyword=keyword,
        packages=packages,
        exclude_packages=exclude_packages,
        in_stock_only=in_stock_only,
        prefer_coupon_brands=prefer_coupon_brands,
        limit=limit,
        catalog_id=catalog_id,
        param_filters=param_filters,
        brand_keyword=brand_keyword,
        diversify_brands=diversify_brands,
    )
    return [c.model_dump() for c in candidates]


@mcp.tool()
@audit_tool
def calculate_coupon_plan(
    candidates: list[dict[str, Any]],
    desired_qty: int = 1,
    allow_quantity_bump: bool = True,
    max_budget_overflow_ratio: float | None = None,
    allow_cross_sku_bundle: bool = True,
    filler_candidates: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """对多个候选元器件精确计算最优凑单数量（支持同品牌跨 SKU 凑门槛）、券后总价与折合单颗成本（按单颗成本升序排列）。"""
    parsed = [ComponentCandidate.model_validate(item) for item in candidates]
    parsed_fillers = (
        [ComponentCandidate.model_validate(item) for item in filler_candidates]
        if filler_candidates
        else None
    )
    strategy = client.rules.coupon_strategy
    overflow = (
        strategy.max_budget_overflow_ratio
        if max_budget_overflow_ratio is None
        else max(0.0, max_budget_overflow_ratio)
    )
    plans = rank_multi_brand_plans(
        candidates=parsed,
        desired_qty=desired_qty,
        allow_quantity_bump=allow_quantity_bump,
        max_budget_overflow_ratio=overflow,
        max_extra_spend=strategy.max_extra_spend,
        allow_cross_sku_bundle=allow_cross_sku_bundle,
        filler_candidates=parsed_fillers,
    )
    return [p.model_dump() for p in plans]


@mcp.tool()
@audit_tool
def plan_multi_brand_order(
    candidates: list[dict[str, Any]],
    target_total_qty: int = 50,
    per_brand_desired_qty: int = 1,
    max_brands: int = 6,
    allow_quantity_bump: bool = True,
    max_budget_overflow_ratio: float | None = None,
    allow_cross_sku_bundle: bool = True,
    filler_candidates: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """生成跨厂家分单凑券全局最优组合采购方案（每个有券品牌至多选 1 款最优型号凑 1 张样品券，且绝不贵于无券直买基准）。

    直接输出组合总颗数、总抵扣额、券后总实付、综合单颗成本，以及可直接传给
    `claim_coupons` 的 `coupon_ids_to_claim` 和可直接传给 `add_to_cart` 的 `cart_items`。
    """
    parsed = [ComponentCandidate.model_validate(item) for item in candidates]
    parsed_fillers = (
        [ComponentCandidate.model_validate(item) for item in filler_candidates]
        if filler_candidates
        else None
    )
    strategy = client.rules.coupon_strategy
    overflow = (
        strategy.max_budget_overflow_ratio
        if max_budget_overflow_ratio is None
        else max(0.0, max_budget_overflow_ratio)
    )
    portfolio = build_multi_brand_portfolio(
        candidates=parsed,
        target_total_qty=target_total_qty,
        per_brand_desired_qty=per_brand_desired_qty,
        max_brands=max_brands,
        allow_quantity_bump=allow_quantity_bump,
        max_budget_overflow_ratio=overflow,
        max_extra_spend=strategy.max_extra_spend,
        allow_cross_sku_bundle=allow_cross_sku_bundle,
        filler_candidates=parsed_fillers,
    )
    return portfolio.model_dump()


@mcp.tool()
@audit_tool
async def find_coupon_filler_bundle(
    product_code: str,
    desired_qty: int = 1,
    coupon_id: str | None = None,
    max_catalogs_to_scan: int = 5,
) -> dict[str, Any]:
    """针对单价略低于品牌样品券门槛的元器件，跨分类检索同品牌最便宜的现货凑单品并精算最优跨 SKU 凑券方案。

    例如某蓝牙模块单价 ￥15.32~￥15.94，距同品牌满 16 减 15 样品券仅差几毛钱时，
    本工具可自动寻找同品牌低价连接器/天线/被动器件凑满门槛，直接输出对比结论、`coupon_ids_to_claim` 与 `cart_items`。
    """
    return await client.find_brand_filler_bundle(
        product_code=product_code,
        desired_qty=desired_qty,
        coupon_id=coupon_id,
        max_catalogs_to_scan=max_catalogs_to_scan,
    )


@mcp.tool()
@audit_tool
async def list_accounts(check_login: bool = False) -> dict[str, Any]:
    """列出所有已配置的立创商城账号、当前激活账号与登录态元数据。

    Args:
        check_login: 是否逐一打开对应独立浏览器目录实时巡检登录态（较耗时），默认 False 返回已缓存状态。
    """
    return await client.list_accounts(check_login=check_login)


@mcp.tool()
@audit_tool
def add_account(
    account_id: str,
    label: str = "",
    notes: str = "",
    set_active: bool = False,
) -> dict[str, Any]:
    """新增一个拥有独立隔离浏览器目录的立创商城账号配置（不存储明文密码）。

    Args:
        account_id: 唯一账号标识（1~32 位小写字母、数字、下划线或连字符，如 "work"、"alt1"）。
        label: 可选显示名称（如 "公司采购号"、"备用打样号"）。
        notes: 可选备注说明（如 "PLUS会员"、"仅用于团队打样"）。
        set_active: 创建后是否立即切换为当前默认激活账号，默认 False。
    """
    return client.add_account(
        account_id=account_id,
        label=label,
        notes=notes,
        set_active=set_active,
    )


@mcp.tool()
@audit_tool
def switch_account(account_id: str) -> dict[str, Any]:
    """切换当前默认激活的立创商城账号（持久化保存，后续未显式指定 account 的领券与加购均作用于该账号）。"""
    return client.switch_account(account_id=account_id)


@mcp.tool()
@audit_tool
def update_account(
    account_id: str,
    label: str | None = None,
    notes: str | None = None,
) -> dict[str, Any]:
    """修改指定立创商城账号的显示名称（label）或备注说明（notes）。"""
    return client.update_account(
        account_id=account_id,
        label=label,
        notes=notes,
    )


@mcp.tool()
@audit_tool
def remove_account(
    account_id: str,
    delete_browser_data: bool = False,
) -> dict[str, Any]:
    """移除指定的立创商城账号配置（内置 default 账号受保护不可删除；若移除的是当前激活账号将自动切回 default）。

    Args:
        account_id: 待移除的账号标识。
        delete_browser_data: 是否同时删除该账号的独立持久化浏览器目录（谨慎操作），默认 False。
    """
    return client.remove_account(
        account_id=account_id,
        delete_browser_data=delete_browser_data,
    )


@mcp.tool()
@audit_tool
async def import_account_cookies(
    cookies_json: str = "",
    cookie_header: str = "",
    account: str | None = None,
    default_domain: str = ".szlcsc.com",
    verify_login: bool = True,
) -> dict[str, Any]:
    """为指定立创商城账号导入浏览器 Cookie 并可选立即校验登录态（适用于在线/无桌面服务器远程配置多账号登录态）。

    支持两种输入方式（二选一即可，自动过滤仅保留 szlcsc.com 与 jlc.com 域名的 Cookie）：
    - `cookies_json`: 浏览器插件（如 Cookie-Editor / EditThisCookie）导出的 JSON 数组字符串，或 Playwright `storage_state` JSON。
    - `cookie_header`: 浏览器 DevTools 复制的 `Cookie:` 请求头字符串（如 `name1=val1; name2=val2`）。

    Args:
        cookies_json: Cookie JSON 数组或 storage_state JSON 字符串。
        cookie_header: 原始 HTTP Cookie 请求头字符串。
        account: 目标账号标识；省略时作用于当前默认激活账号。
        default_domain: 使用 `cookie_header` 或缺少 domain 字段时使用的默认域名，默认 `.szlcsc.com`。
        verify_login: 导入后是否立即访问立创商城页面验证登录态有效性，默认 True。
    """
    return await client.import_account_cookies(
        cookies_json=cookies_json,
        cookie_header=cookie_header,
        account=account,
        default_domain=default_domain,
        verify_login=verify_login,
    )


@mcp.tool()
@audit_tool
async def check_browser_session(
    open_login_page: bool = False,
    wait_seconds: int = 0,
    account: str | None = None,
) -> dict[str, Any]:
    """检查指定账号（默认当前激活账号）持久化浏览器目录中的立创商城登录态；桌面有头模式下可选打开登录页等待人工扫码。"""
    return await client.check_login_status(
        open_login_page=open_login_page,
        wait_seconds=wait_seconds,
        account=account,
    )


@mcp.tool()
@audit_tool
async def claim_coupons(
    coupon_ids: list[str],
    account: str | None = None,
) -> list[dict[str, Any]]:
    """复用指定账号（默认当前激活账号）的浏览器登录态，自动领取指定 ID、UUID 或品牌名称的立创商城样品券。"""
    return await client.claim_coupons(coupon_ids=coupon_ids, account=account)


@mcp.tool()
@audit_tool
async def add_to_cart(
    items: list[dict[str, Any]],
    account: str | None = None,
) -> list[dict[str, Any]]:
    """将确认后的元器件列表（每项含 `product_code` 与 `qty`）批量加入指定账号（默认当前激活账号）的立创商城购物车。

    工具权限严格止步于加入购物车，返回加购回执与购物车链接，由用户在商城核对并手动结算。
    """
    return await client.add_to_cart(items=items, account=account)


_SSE_SESSION_ID_RE = re.compile(r"session_id=([a-zA-Z0-9_-]{8,128})")
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


class _BearerOrQueryTokenMiddleware:
    """纯 ASGI Token 鉴权中间件（不缓冲流式响应，兼容 Streamable HTTP 与 SSE）。

    鉴权方式（满足其一即放行）：
    - `Authorization: Bearer <token>`
    - `X-API-Key: <token>`
    - 查询参数 `?token=<token>`
    - 对于 `/messages` POST 请求，若其 `session_id` 是此前已鉴权的 `/sse` 握手签发，则同样放行。
    """

    def __init__(self, app: Callable[..., Awaitable[Any]], token: str) -> None:
        self.app = app
        self.token = token
        self._authorized_sse_sessions: deque[str] = deque(maxlen=2048)
        self._authorized_sse_set: set[str] = set()

    def _record_sse_session(self, sid: str) -> None:
        if sid in self._authorized_sse_set:
            return
        if len(self._authorized_sse_sessions) == self._authorized_sse_sessions.maxlen:
            evicted = self._authorized_sse_sessions.popleft()
            self._authorized_sse_set.discard(evicted)
        self._authorized_sse_sessions.append(sid)
        self._authorized_sse_set.add(sid)

    def _is_valid_token(self, provided: str | None) -> bool:
        if not provided:
            return False
        return hmac.compare_digest(provided.strip(), self.token)

    def _extract_token(self, scope: dict[str, Any]) -> str | None:
        headers = {
            k.decode("latin-1").lower(): v.decode("latin-1")
            for k, v in (scope.get("headers") or [])
        }
        auth_header = headers.get("authorization", "")
        if auth_header.lower().startswith("bearer "):
            return auth_header[7:].strip()
        api_key = headers.get("x-api-key")
        if api_key:
            return api_key.strip()
        qs = parse_qs((scope.get("query_string") or b"").decode("latin-1"))
        if qs.get("token"):
            return qs["token"][0].strip()
        return None

    async def __call__(
        self,
        scope: dict[str, Any],
        receive: Callable[..., Awaitable[Any]],
        send: Callable[..., Awaitable[Any]],
    ) -> None:
        if scope.get("type") != "http" or not self.token:
            await self.app(scope, receive, send)
            return

        path = str(scope.get("path") or "")
        if path == "/health":
            await self.app(scope, receive, send)
            return

        provided = self._extract_token(scope)
        authorized = self._is_valid_token(provided)

        # 允许已鉴权 /sse 握手签发的 session_id 访问 /messages 端点（兼容不支持自定义 Header 的 SSE 客户端）
        if not authorized and path.startswith("/messages"):
            qs = parse_qs((scope.get("query_string") or b"").decode("latin-1"))
            sids = qs.get("session_id") or []
            if sids and sids[0] in self._authorized_sse_set:
                authorized = True

        if not authorized:
            resp = JSONResponse(
                {
                    "error": "unauthorized",
                    "message": "缺少或无效的访问令牌，请在请求头传入 Authorization: Bearer <token>（或 X-API-Key / ?token=）",
                },
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
            await resp(scope, receive, send)
            return

        if path == "/sse":
            async def _capture_sse_session_send(message: dict[str, Any]) -> None:
                if message.get("type") == "http.response.body":
                    body = message.get("body") or b""
                    if b"session_id=" in body:
                        text = body.decode("utf-8", errors="ignore")
                        for m in _SSE_SESSION_ID_RE.finditer(text):
                            self._record_sse_session(m.group(1))
                await send(message)

            await self.app(scope, receive, _capture_sse_session_send)
            return

        await self.app(scope, receive, send)


class _AuditHTTPMiddleware:
    """纯 ASGI 流式安全审计中间件：记录 HTTP/OAuth/MCP 接入轨迹并将请求上下文注入 Tool 审计日志。"""

    def __init__(self, app: Callable[..., Awaitable[Any]]) -> None:
        self.app = app

    @staticmethod
    def _extract_client_ip(headers: dict[str, str], scope: dict[str, Any]) -> str:
        cf_ip = headers.get("cf-connecting-ip", "").strip()
        if cf_ip:
            return cf_ip
        xff = headers.get("x-forwarded-for", "").strip()
        if xff:
            return xff.split(",", 1)[0].strip()
        real_ip = headers.get("x-real-ip", "").strip()
        if real_ip:
            return real_ip
        client_info = scope.get("client")
        if isinstance(client_info, (tuple, list)) and client_info:
            return str(client_info[0])
        return ""

    @staticmethod
    def _detect_auth_scheme(headers: dict[str, str], query_string: str) -> str:
        auth = headers.get("authorization", "")
        if auth.lower().startswith("bearer "):
            return "bearer"
        if headers.get("x-api-key"):
            return "x-api-key"
        qs = parse_qs(query_string)
        if qs.get("token"):
            return "query_token"
        return "none"

    async def __call__(
        self,
        scope: dict[str, Any],
        receive: Callable[..., Awaitable[Any]],
        send: Callable[..., Awaitable[Any]],
    ) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        started = time.perf_counter()
        headers = {
            k.decode("latin-1").lower(): v.decode("latin-1")
            for k, v in (scope.get("headers") or [])
        }
        raw_qs = (scope.get("query_string") or b"").decode("latin-1")
        qs = parse_qs(raw_qs)

        method = str(scope.get("method") or "GET").upper()
        path = str(scope.get("path") or "/")
        client_ip = self._extract_client_ip(headers, scope)
        user_agent = headers.get("user-agent", "")[:160]
        auth_scheme = self._detect_auth_scheme(headers, raw_qs)
        session_id = (
            headers.get("mcp-session-id")
            or (qs.get("session_id") or [""])[0]
            or ""
        ).strip()

        req_ctx = {
            "client_ip": client_ip,
            "mcp_session_id": session_id,
            "user_agent": user_agent,
            "path": path,
        }
        ctx_token = set_request_context(req_ctx)
        status_code = 500

        async def _capture_send(message: dict[str, Any]) -> None:
            nonlocal status_code, session_id
            if message.get("type") == "http.response.start":
                status_code = int(message.get("status") or 200)
                for hk, hv in message.get("headers") or []:
                    if hk.decode("latin-1").lower() == "mcp-session-id":
                        new_sid = hv.decode("latin-1").strip()
                        if new_sid:
                            session_id = new_sid
                            req_ctx["mcp_session_id"] = new_sid
            await send(message)

        try:
            await self.app(scope, receive, _capture_send)
        finally:
            reset_request_context(ctx_token)
            record_audit_event(
                {
                    "event": "http_request",
                    "method": method,
                    "path": path,
                    "status_code": status_code,
                    "duration_ms": round((time.perf_counter() - started) * 1000, 1),
                    "client_ip": client_ip,
                    "auth_scheme": auth_scheme,
                    "mcp_session_id": session_id,
                    "user_agent": user_agent,
                }
            )


def create_http_app(
    *,
    auth_token: str = "",
    public_url: str = "",
    oauth_state_file: Path | None = None,
    audit_log_file: Path | str | None = None,
    allowed_hosts: list[str] | None = None,
    enable_streamable_http: bool = True,
    enable_sse: bool = True,
) -> Any:
    """构建在线 HTTP MCP ASGI 应用（支持 Streamable HTTP `/mcp` 与 SSE `/sse` 双协议）。

    鉴权模式：
    - 当同时配置 `public_url` 与 `auth_token` 时，自动启用标准 **MCP OAuth 2.1 + PKCE + 动态客户端注册（DCR）**，
      完整兼容 Gemini、Claude 等要求标准 OAuth 发现与授权码流程的客户端，同时仍兼容静态 Bearer Token；
    - 当仅配置 `auth_token`（无 `public_url`）时，使用轻量 Bearer / X-API-Key / `?token=` 鉴权中间件。
    """
    if audit_log_file is not None:
        configure_audit_log_path(audit_log_file)

    if allowed_hosts:
        mcp.settings.transport_security = TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=allowed_hosts,
            allowed_origins=[f"http://{h}" for h in allowed_hosts]
            + [f"https://{h}" for h in allowed_hosts],
        )
    else:
        # 在线监听或经反代暴露时由 OAuth/Token 鉴权保障安全，避免误拦合法外网域名 Host 头
        mcp.settings.transport_security = TransportSecuritySettings(
            enable_dns_rebinding_protection=False,
        )

    clean_public_url = (public_url or "").strip().rstrip("/")
    use_oauth = bool(clean_public_url and auth_token)
    oauth_provider: PersonalOAuthProvider | None = None

    if use_oauth:
        issuer = AnyHttpUrl(clean_public_url)
        res_path = mcp.settings.streamable_http_path if enable_streamable_http else mcp.settings.sse_path
        resource_url = AnyHttpUrl(f"{clean_public_url}{res_path}")
        state_path = (
            oauth_state_file
            if oauth_state_file is not None
            else (client.browser_data_dir / "oauth_state.json")
        )
        oauth_provider = PersonalOAuthProvider(
            admin_secret=auth_token,
            issuer_url=str(issuer),
            resource_server_url=str(resource_url),
            state_file=state_path,
        )
        mcp._auth_server_provider = oauth_provider
        mcp._token_verifier = ProviderTokenVerifier(oauth_provider)
        mcp.settings.auth = AuthSettings(
            issuer_url=issuer,
            resource_server_url=resource_url,
            client_registration_options=ClientRegistrationOptions(enabled=True),
            revocation_options=RevocationOptions(enabled=True),
            required_scopes=[],
            validate_token_resource=True,
        )
    else:
        mcp._auth_server_provider = None
        mcp._token_verifier = None
        mcp.settings.auth = None

    # 重置懒加载 session_manager 以确保应用最新的 auth 与 transport_security 配置
    mcp._session_manager = None

    endpoints: dict[str, str] = {}
    routes: list[Any] = []
    middleware: list[Any] = []
    seen_route_keys: set[tuple[str, frozenset[str]]] = set()
    lifespan_fn = None

    def _append_unique_routes(extra_routes: list[Any]) -> None:
        for r in extra_routes:
            rpath = getattr(r, "path", None)
            rmethods = frozenset(getattr(r, "methods", None) or ())
            if rpath is not None:
                rkey = (rpath, rmethods)
                if rkey in seen_route_keys:
                    continue
                seen_route_keys.add(rkey)
            routes.append(r)

    if enable_streamable_http:
        stream_app = mcp.streamable_http_app()
        _append_unique_routes(list(stream_app.routes))
        middleware = list(stream_app.user_middleware)
        endpoints["streamable_http"] = mcp.settings.streamable_http_path

        def _lifespan(_app: Any) -> Any:
            return mcp.session_manager.run()

        lifespan_fn = _lifespan

    if enable_sse:
        sse_sub_app = mcp.sse_app()
        _append_unique_routes(list(sse_sub_app.routes))
        if not middleware:
            middleware = list(sse_sub_app.user_middleware)
        endpoints["sse"] = mcp.settings.sse_path

    if use_oauth and oauth_provider is not None:
        _append_unique_routes(create_consent_routes(oauth_provider))
        # 同时挂载根路径 /.well-known/oauth-protected-resource（RFC 9728 兼容回退），指向实际 MCP 资源地址
        prm_meta = ProtectedResourceMetadata(
            resource=AnyHttpUrl(oauth_provider.resource_server_url),
            authorization_servers=[AnyHttpUrl(clean_public_url)],
            resource_name="LCSC Auto Selector MCP",
        )
        root_prm_route = Route(
            "/.well-known/oauth-protected-resource",
            endpoint=cors_middleware(
                ProtectedResourceMetadataHandler(prm_meta).handle,
                ["GET", "OPTIONS"],
            ),
            methods=["GET", "OPTIONS"],
        )
        _append_unique_routes([root_prm_route])

    auth_mode = "oauth2.1" if use_oauth else ("bearer_token" if auth_token else "none")

    async def _health(_request: Request) -> JSONResponse:
        info: dict[str, Any] = {
            "status": "ok",
            "service": "lcsc-auto-selector",
            "auth_required": bool(auth_token),
            "auth_mode": auth_mode,
            "multi_account_enabled": True,
            "account_count": len(client.account_manager.list_accounts()),
            "audit_logging": get_audit_log_path() is not None,
            "endpoints": endpoints,
        }
        if use_oauth:
            info["oauth_metadata"] = f"{clean_public_url}/.well-known/oauth-authorization-server"
            info["protected_resource_metadata"] = (
                f"{clean_public_url}/.well-known/oauth-protected-resource"
                f"{mcp.settings.streamable_http_path if enable_streamable_http else mcp.settings.sse_path}"
            )
        return JSONResponse(info)

    routes.insert(0, Route("/health", endpoint=_health, methods=["GET"]))
    app: Any = Starlette(
        debug=mcp.settings.debug,
        routes=routes,
        middleware=middleware,
        lifespan=lifespan_fn,
    )
    if auth_token and not use_oauth:
        app = _BearerOrQueryTokenMiddleware(app, token=auth_token)
    app = _AuditHTTPMiddleware(app)
    return app


def main(argv: list[str] | None = None) -> None:
    settings = LCSCSettings()
    parser = argparse.ArgumentParser(
        prog="lcsc-mcp",
        description="LCSC Auto Selector MCP Server（支持 stdio 与在线 HTTP/SSE + OAuth 2.1 双协议）",
    )
    parser.add_argument(
        "--transport",
        choices=("stdio", "http", "streamable-http", "sse"),
        default=settings.mcp_transport,
        help="传输模式：stdio（默认）、http（同时开启 /mcp 与 /sse）、streamable-http 或 sse",
    )
    parser.add_argument(
        "--host",
        default=settings.mcp_host,
        help="HTTP 监听地址（默认 127.0.0.1；需远程/局域网访问时设为 0.0.0.0）",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=settings.mcp_port,
        help="HTTP 监听端口（默认 8765）",
    )
    parser.add_argument(
        "--token",
        default=settings.mcp_auth_token,
        help="HTTP 访问鉴权密钥 / OAuth 授权确认密码（也可通过环境变量 LCSC_MCP_AUTH_TOKEN 配置）",
    )
    parser.add_argument(
        "--public-url",
        default=settings.mcp_public_url,
        help="公网访问根 URL（如 https://lcsc-mcp.mayx.top）；设置后自动启用标准 MCP OAuth 2.1（适配 Gemini）",
    )
    parser.add_argument(
        "--allow-unauthenticated",
        action="store_true",
        help="仅限受信任内网：显式允许在非回环地址上不启用 Token 鉴权（不推荐）",
    )
    parser.add_argument(
        "--audit-log",
        default=settings.audit_log_file,
        help="结构化 JSONL 审计日志路径（默认 ./logs/mcp_audit.jsonl；设为空字符串禁用落盘）",
    )
    args = parser.parse_args(argv)

    if args.transport == "stdio":
        configure_audit_log_path(args.audit_log)
        mcp.run()
        return

    token = (args.token or "").strip()
    if args.host not in _LOOPBACK_HOSTS and not token and not args.allow_unauthenticated:
        raise SystemExit(
            f"安全拦截：监听非本机地址 {args.host}:{args.port} 时必须通过 --token 或 "
            "LCSC_MCP_AUTH_TOKEN 设置访问令牌（避免暴露本机立创商城登录态）。"
        )

    configure_audit_log_path(args.audit_log)

    app = create_http_app(
        auth_token=token,
        public_url=args.public_url,
        audit_log_file=args.audit_log,
        allowed_hosts=settings.mcp_allowed_host_list or None,
        enable_streamable_http=args.transport in ("http", "streamable-http"),
        enable_sse=args.transport in ("http", "sse"),
    )
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
