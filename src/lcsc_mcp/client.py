"""立创商城只读接口层（HTTPX）与写操作执行层（Playwright）客户端骨架。

后续实现可参考 docs/PRD.md 第 6 节收录的开源参考项目：
- 公开优惠券拉取：xiaowine/szlcsc-help、ResAlexander/szlcsc-coupons
- 商品检索建模：WangONC/SZLCSC_API
- 浏览器领券逻辑：Greasy Fork 立创商城领取优惠券脚本
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from lcsc_mcp.models import ComponentCandidate, CouponInfo


class LCSCClient:
    """立创商城数据抓取与浏览器自动化客户端。"""

    def __init__(
        self,
        browser_data_dir: str | None = None,
        headless: bool | None = None,
    ) -> None:
        self.browser_data_dir = Path(
            browser_data_dir or os.getenv("LCSC_BROWSER_DATA_DIR", "./.browser_data")
        )
        if headless is None:
            self.headless = os.getenv("LCSC_HEADLESS", "false").lower() == "true"
        else:
            self.headless = headless

    async def fetch_public_coupons(
        self,
        brand_keyword: str | None = None,
        exclude_new_user: bool = True,
    ) -> list[CouponInfo]:
        """拉取立创商城当前公开的品牌样品券/满减券列表。"""
        raise NotImplementedError(
            "待接入立创商城公开优惠券接口（可参考 docs/PRD.md 第 6 节的开源参考实现）。"
        )

    async def search_components(
        self,
        keyword: str,
        packages: list[str] | None = None,
        in_stock_only: bool = True,
        prefer_coupon_brands: bool = True,
        limit: int = 20,
    ) -> list[ComponentCandidate]:
        """按关键词与封装检索立创商城候选元器件，并关联品牌样品券。"""
        raise NotImplementedError(
            "待接入立创商城商品检索接口（可参考 WangONC/SZLCSC_API 等数据结构）。"
        )

    async def claim_coupons(self, coupon_ids: list[str]) -> list[dict[str, Any]]:
        """通过 Playwright 持久化登录态批量领取目标优惠券。"""
        raise NotImplementedError(
            "待实现 Playwright 持久化上下文自动领券流程。"
        )

    async def add_to_cart(self, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """通过 Playwright 持久化登录态将选定 SKU 与数量批量加入立创商城购物车。"""
        raise NotImplementedError(
            "待实现 Playwright 持久化上下文自动加购流程。"
        )
