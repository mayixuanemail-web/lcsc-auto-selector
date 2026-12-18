"""LCSC Auto Selector MCP Server 入口。"""

from __future__ import annotations

from typing import Any

from mcp.server.fastmcp import FastMCP

from lcsc_mcp.client import LCSCClient
from lcsc_mcp.models import ComponentCandidate
from lcsc_mcp.optimizer import rank_multi_brand_plans

mcp = FastMCP("lcsc-auto-selector")
client = LCSCClient()


@mcp.tool()
async def list_sample_coupons(
    brand_keyword: str | None = None,
    exclude_new_user: bool = True,
) -> list[dict[str, Any]]:
    """查询立创商城当前可用的品牌样品券与满减优惠券。"""
    coupons = await client.fetch_public_coupons(
        brand_keyword=brand_keyword,
        exclude_new_user=exclude_new_user,
    )
    return [c.model_dump() for c in coupons]


@mcp.tool()
async def search_components(
    keyword: str,
    packages: list[str] | None = None,
    in_stock_only: bool = True,
    prefer_coupon_brands: bool = True,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """检索立创商城元器件，优先返回有可用样品券的厂家与现货型号。"""
    candidates = await client.search_components(
        keyword=keyword,
        packages=packages,
        in_stock_only=in_stock_only,
        prefer_coupon_brands=prefer_coupon_brands,
        limit=limit,
    )
    return [c.model_dump() for c in candidates]


@mcp.tool()
def calculate_coupon_plan(
    candidates: list[dict[str, Any]],
    desired_qty: int = 1,
    allow_quantity_bump: bool = True,
) -> list[dict[str, Any]]:
    """对多个候选元器件精确计算最优凑单数量、券后总价与折合单颗成本。"""
    parsed = [ComponentCandidate.model_validate(item) for item in candidates]
    plans = rank_multi_brand_plans(
        candidates=parsed,
        desired_qty=desired_qty,
        allow_quantity_bump=allow_quantity_bump,
    )
    return [p.model_dump() for p in plans]


@mcp.tool()
async def claim_coupons(coupon_ids: list[str]) -> list[dict[str, Any]]:
    """复用本地浏览器登录态，自动领取指定 ID 的立创商城样品券。"""
    return await client.claim_coupons(coupon_ids=coupon_ids)


@mcp.tool()
async def add_to_cart(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """将确认后的元器件列表（含 product_code 与 qty）批量加入立创商城购物车。"""
    return await client.add_to_cart(items=items)


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
