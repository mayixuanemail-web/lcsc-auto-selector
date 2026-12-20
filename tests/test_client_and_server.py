"""LCSCClient Mock 联调与 FastMCP stdio 协议握手测试。"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from lcsc_mcp.client import LCSCClient


class FakeBrowserExecutor:
    """用于离线测试领券与加购编排逻辑的内存模拟浏览器执行器。"""

    def __init__(self) -> None:
        self.claimed_targets: list[dict[str, Any]] = []
        self.cart_targets: list[dict[str, Any]] = []

    async def check_session(
        self,
        *,
        open_login_page: bool = False,
        wait_seconds: int = 0,
    ) -> dict[str, Any]:
        return {
            "status": "logged_in",
            "logged_in": True,
            "open_login_page": open_login_page,
            "wait_seconds": wait_seconds,
        }

    async def claim_coupons(self, targets: list[dict[str, Any]]) -> list[dict[str, Any]]:
        self.claimed_targets.extend(targets)
        out = []
        for t in targets:
            status = "claimed" if t.get("coupon_uuid") else "not_found"
            out.append(
                {
                    "requested": t["input_id"],
                    "coupon_id": t.get("coupon_id", ""),
                    "coupon_uuid": t.get("coupon_uuid", ""),
                    "brand_name": t.get("brand_name", ""),
                    "status": status,
                }
            )
        return out

    async def add_to_cart(self, resolved_items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        self.cart_targets.extend(resolved_items)
        out = []
        for item in resolved_items:
            if item.get("error"):
                out.append(
                    {
                        "product_code": item["product_code"],
                        "status": "not_found",
                        "added_qty": 0,
                        "message": item["error"],
                    }
                )
            else:
                out.append(
                    {
                        "product_code": item["product_code"],
                        "status": "added",
                        "added_qty": item["aligned_qty"],
                        "cart_url": "https://cart.szlcsc.com/cart/display.html",
                    }
                )
        return out


def _build_mock_transport(call_counter: dict[str, int]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "activity.szlcsc.com/activity/coupon" in url:
            call_counter["coupons"] = call_counter.get("coupons", 0) + 1
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "result": {
                        "couponModelVOListMap": {
                            "2": [
                                {
                                    "couponId": 67570,
                                    "uuid": "UUID_UMW_15",
                                    "couponName": "15元友台半导体品牌商品券",
                                    "couponAmount": 15.0,
                                    "minOrderMoney": 16.0,
                                    "brandIds": "11853",
                                    "brandNames": "UMW(友台半导体)",
                                    "catalogIds": "-2",
                                    "couponType": "product",
                                    "customerType": "all",
                                }
                            ]
                        }
                    },
                },
            )

        if "so.szlcsc.com/phone/p/product/search" in url:
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "result": {
                        "groupCatalog": [{"label": "场效应管(MOSFET)", "value": "381", "count": 100}],
                        "productList": [
                            {
                                "id": 343460,
                                "productSignId": "SIGN_343460",
                                "code": "C369599",
                                "catalogId": 381,
                                "catalogName": "场效应管(MOSFET)",
                                "brandId": 11853,
                                "brandName": "UMW(友台半导体)",
                                "model": "30N06",
                                "standard": "TO-252",
                            }
                        ],
                    },
                },
            )

        if "list.szlcsc.com/phone/p/product/list" in url:
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "result": {
                        "total": 2,
                        "groupStandard": [
                            {"label": "TO-252", "count": 50},
                            {"label": "DFN-8(5x6)", "count": 30},
                        ],
                        "groupBrand": [
                            {"label": "UMW(友台半导体)", "value": "11853", "count": 10},
                            {"label": "Hangyu(航昱微)", "value": "99999", "count": 10},
                        ],
                        "paramList": [
                            {
                                "parameterName": "漏源电压(Vdss)",
                                "parameterCode": "param_11380_n",
                                "parameterType": "param_detail",
                                "unitConversionList": ["V-1"],
                                "normUnit": "V",
                                "minNumAndMaxNum": "-650~4700",
                            }
                        ],
                        "productList": [
                            {
                                "id": 343460,
                                "productSignId": "SIGN_343460",
                                "code": "C369599",
                                "catalogId": 381,
                                "catalogName": "场效应管(MOSFET)",
                                "brandId": 11853,
                                "brandName": "UMW(友台半导体)",
                                "model": "30N06",
                                "standard": "TO-252",
                                "splitRatio": 5,
                                "totalStockNumber": 5000,
                                "gdWarehouseStockNumber": 5000,
                                "priceList": [{"startNumber": 1, "endNumber": -1, "price": 0.85}],
                            },
                            {
                                "id": 550001,
                                "productSignId": "SIGN_550001",
                                "code": "C550001",
                                "catalogId": 381,
                                "catalogName": "场效应管(MOSFET)",
                                "brandId": 99999,
                                "brandName": "Hangyu(航昱微)",
                                "model": "HY30N06",
                                "standard": "DFN-8(5x6)",
                                "splitRatio": 5,
                                "totalStockNumber": 8000,
                                "gdWarehouseStockNumber": 8000,
                                "priceList": [{"startNumber": 1, "endNumber": -1, "price": 0.30}],
                            },
                        ],
                    },
                },
            )

        if "item.szlcsc.com/phone/p/" in url:
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "result": {
                        "minBuyNumber": 1,
                        "pdfUrl": "upload/public/pdf/demo.pdf",
                        "param": {
                            "类型": "N沟道",
                            "漏源电压(Vdss)": "60V",
                            "连续漏极电流(Id)": "30A",
                            "导通电阻(RDS(on))": "18mΩ@10V",
                        },
                    },
                },
            )

        return httpx.Response(404, json={"code": 404, "msg": "not mocked"})

    return httpx.MockTransport(handler)


async def test_client_search_claim_and_add_to_cart_orchestration() -> None:
    counter: dict[str, int] = {}
    http_client = httpx.AsyncClient(transport=_build_mock_transport(counter))
    fake_browser = FakeBrowserExecutor()
    lcsc = LCSCClient(http_client=http_client, browser_executor=fake_browser)  # type: ignore[arg-type]

    try:
        # 1. 拉取优惠券并验证缓存命中
        c1 = await lcsc.fetch_public_coupons()
        c2 = await lcsc.fetch_public_coupons()
        assert len(c1) == 1
        assert len(c2) == 1
        assert counter["coupons"] == 1

        # 2. 检索元器件（包含品牌券关联与详情电气参数补全）
        candidates = await lcsc.search_components(
            keyword="MOSFET",
            packages=["TO-252", "PDFN5x6"],
            param_filters={"漏源电压": ">=60V"},
            limit=10,
        )
        assert len(candidates) == 2
        umw_cand = next(c for c in candidates if c.product_code == "C369599")
        assert len(umw_cand.available_coupons) == 1
        assert umw_cand.specs["导通电阻(RDS(on))"] == "18mΩ@10V"
        assert umw_cand.datasheet_url.startswith("https://atta.szlcsc.com/")

        # 3. 领券支持按品牌名或不存在 ID 解析
        claim_res = await lcsc.claim_coupons(["友台半导体", "NON_EXISTENT_CPN"])
        assert claim_res[0]["status"] == "claimed"
        assert claim_res[0]["coupon_uuid"] == "UUID_UMW_15"
        assert claim_res[1]["status"] == "not_found"

        # 4. 加购自动按 splitRatio=5 向上对齐数量（17 -> 20），并拦截非法编号
        cart_res = await lcsc.add_to_cart(
            [
                {"product_code": "C369599", "qty": 17},
                {"product_code": "BAD_CODE", "qty": 5},
            ]
        )
        assert cart_res[0]["status"] == "added"
        assert cart_res[0]["added_qty"] == 20
        assert cart_res[1]["status"] == "not_found"
    finally:
        await http_client.aclose()


@pytest.mark.asyncio
async def test_mcp_stdio_server_handshake_and_pure_tools() -> None:
    """启动真实 stdio MCP Server 子进程，验证协议握手、Tool 列表暴露与纯精算工具调用。"""
    repo_root = Path(__file__).resolve().parents[1]
    server_params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "lcsc_mcp.server"],
        cwd=str(repo_root),
        env={**os.environ, "PYTHONPATH": str(repo_root / "src")},
    )

    async with (
        stdio_client(server_params) as (read_stream, write_stream),
        ClientSession(read_stream, write_stream) as session,
    ):
        await session.initialize()
        tools_resp = await session.list_tools()
        tool_names = {t.name for t in tools_resp.tools}
        expected = {
            "list_sample_coupons",
            "get_catalog_parameters",
            "search_components",
            "calculate_coupon_plan",
            "plan_multi_brand_order",
            "find_coupon_filler_bundle",
            "list_accounts",
            "add_account",
            "switch_account",
            "update_account",
            "remove_account",
            "import_account_cookies",
            "check_browser_session",
            "claim_coupons",
            "add_to_cart",
        }
        assert expected.issubset(tool_names)

        calc_resp = await session.call_tool(
            "calculate_coupon_plan",
            {
                "candidates": [
                    {
                        "product_code": "C369599",
                        "brand_name": "UMW(友台半导体)",
                        "model": "30N06",
                        "package": "TO-252",
                        "stock": 5000,
                        "min_order_qty": 5,
                        "step_qty": 5,
                        "price_tiers": [{"min_qty": 5, "unit_price": 0.85}],
                        "available_coupons": [
                            {
                                "coupon_id": "67570",
                                "brand_name": "UMW(友台半导体)",
                                "threshold": 16.0,
                                "discount": 15.0,
                            }
                        ],
                    }
                ],
                "desired_qty": 10,
            },
        )
        assert not calc_resp.isError
        assert "1.0" in str(calc_resp.content) or "20" in str(calc_resp.content)


async def test_client_inspect_catalog_candidates_and_brand_filler_bundle() -> None:
    """验证 inspect_catalog_parameters 返回 candidate_catalogs 且正确过滤类目券，以及 find_brand_filler_bundle 跨分类凑单。"""

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "activity.szlcsc.com/activity/coupon" in url:
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "result": {
                        "couponModelVOListMap": {
                            "2": [
                                {
                                    "couponId": 67625,
                                    "uuid": "UUID_DL_15",
                                    "couponName": "15元骏晔科技品牌商品券",
                                    "couponAmount": 15.0,
                                    "minOrderMoney": 16.0,
                                    "brandIds": "11933",
                                    "brandNames": "DreamLNK(骏晔科技)",
                                    "catalogIds": "",
                                    "couponType": "product",
                                    "customerType": "all",
                                },
                                {
                                    "couponId": 70001,
                                    "uuid": "UUID_RESTRICTED",
                                    "couponName": "20元骏晔科技指定类目券",
                                    "couponAmount": 20.0,
                                    "minOrderMoney": 21.0,
                                    "brandIds": "11933",
                                    "brandNames": "DreamLNK(骏晔科技)",
                                    "catalogIds": "99999",
                                    "couponType": "product",
                                    "customerType": "all",
                                },
                            ]
                        }
                    },
                },
            )

        if "so.szlcsc.com/phone/p/product/search" in url:
            q = request.url.params
            if q.get("keyword") == "C54946282":
                return httpx.Response(
                    200,
                    json={
                        "code": 200,
                        "result": {
                            "productList": [
                                {
                                    "id": 5001,
                                    "code": "C54946282",
                                    "catalogId": 11225,
                                    "catalogName": "蓝牙模块",
                                    "brandId": 11933,
                                    "brandName": "DreamLNK(骏晔科技)",
                                    "model": "DL-OW3621-T",
                                }
                            ]
                        },
                    },
                )
            if q.get("brand") == "11933":
                return httpx.Response(
                    200,
                    json={
                        "code": 200,
                        "result": {
                            "groupCatalog": [{"label": "RF射频同轴连接器", "value": "11072", "count": 18}],
                            "productList": [
                                {"code": "C46641946", "catalogId": 11072, "catalogName": "RF射频同轴连接器"}
                            ],
                        },
                    },
                )
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "result": {
                        "groupCatalog": [
                            {"label": "贴片电感", "value": "337", "count": 780},
                            {"label": "蓝牙模块", "value": "11225", "count": 266},
                        ],
                        "productList": [
                            {"code": "C54946282", "catalogId": 11225, "catalogName": "蓝牙模块"}
                        ],
                    },
                },
            )

        if "list.szlcsc.com/phone/p/product/list" in url:
            cid = request.url.params.get("catalog")
            if cid == "11072":
                return httpx.Response(
                    200,
                    json={
                        "code": 200,
                        "result": {
                            "total": 1,
                            "productList": [
                                {
                                    "id": 5002,
                                    "code": "C46641946",
                                    "catalogId": 11072,
                                    "catalogName": "RF射频同轴连接器",
                                    "brandId": 11933,
                                    "brandName": "DreamLNK(骏晔科技)",
                                    "model": "DL-IPEX-4",
                                    "splitRatio": 5,
                                    "totalStockNumber": 8180,
                                    "priceList": [{"startNumber": 1, "endNumber": -1, "price": 0.3497}],
                                }
                            ],
                        },
                    },
                )
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "result": {
                        "total": 266,
                        "groupStandard": [{"label": "SMD", "count": 100}],
                        "groupBrand": [{"label": "DreamLNK(骏晔科技)", "value": "11933", "count": 5}],
                        "paramList": [],
                        "productList": [
                            {
                                "id": 5001,
                                "code": "C54946282",
                                "catalogId": 11225,
                                "catalogName": "蓝牙模块",
                                "brandId": 11933,
                                "brandName": "DreamLNK(骏晔科技)",
                                "model": "DL-OW3621-T",
                                "splitRatio": 1,
                                "totalStockNumber": 27,
                                "priceList": [{"startNumber": 1, "endNumber": -1, "price": 15.32}],
                            }
                        ],
                    },
                },
            )

        return httpx.Response(404, json={"code": 404, "msg": "not mocked"})

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    lcsc = LCSCClient(http_client=http_client, browser_executor=FakeBrowserExecutor())  # type: ignore[arg-type]
    try:
        cat_info = await lcsc.inspect_catalog_parameters(keyword="蓝牙")
        assert cat_info["catalog_id"] == 11225
        assert len(cat_info["candidate_catalogs"]) == 2
        assert "满16减15" in cat_info["sample_coupon_brands"][0]["best_coupon"]
        assert "满21减20" not in cat_info["sample_coupon_brands"][0]["best_coupon"]

        bundle_res = await lcsc.find_brand_filler_bundle(product_code="C54946282", desired_qty=1)
        assert bundle_res["found"] is True
        assert bundle_res["recommended_plan"]["final_total"] == 2.07
        assert bundle_res["saved_vs_single_sku"] == 13.57
        assert [i["product_code"] for i in bundle_res["cart_items"]] == ["C54946282", "C46641946"]
    finally:
        await http_client.aclose()


async def test_client_brand_starvation_backfill_and_filtered_smallest_packages() -> None:
    """验证单页合并拉取被单一大户品牌刷屏时自动补齐缺失有券品牌，以及 get_catalog_parameters 支持 param_filters 与 smallest_packages。"""

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "activity.szlcsc.com/activity/coupon" in url:
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "result": {
                        "couponModelVOListMap": {
                            "2": [
                                {
                                    "couponId": 1001,
                                    "uuid": "UUID_B1",
                                    "couponName": "15元品牌A券",
                                    "couponAmount": 15.0,
                                    "minOrderMoney": 16.0,
                                    "brandIds": "101",
                                    "brandNames": "BrandA",
                                    "couponType": "product",
                                    "customerType": "all",
                                },
                                {
                                    "couponId": 1002,
                                    "uuid": "UUID_B2",
                                    "couponName": "15元品牌B券",
                                    "couponAmount": 15.0,
                                    "minOrderMoney": 16.0,
                                    "brandIds": "102",
                                    "brandNames": "BrandB",
                                    "couponType": "product",
                                    "customerType": "all",
                                },
                                {
                                    "couponId": 1003,
                                    "uuid": "UUID_B3",
                                    "couponName": "20元品牌C券",
                                    "couponAmount": 20.0,
                                    "minOrderMoney": 21.0,
                                    "brandIds": "103",
                                    "brandNames": "BrandC",
                                    "couponType": "product",
                                    "customerType": "all",
                                },
                            ]
                        }
                    },
                },
            )

        if "list.szlcsc.com/phone/p/product/list" in url:
            q = request.url.params
            brand_param = q.get("brand", "")
            param_expr = q.get("param", "")
            # 模拟合并 brand 查询被 BrandA 刷屏独占；单品牌回补查询分别返回 BrandB / BrandC
            if brand_param == "102":
                plist = [
                    {
                        "id": 202,
                        "code": "C200002",
                        "catalogId": 14722,
                        "brandId": 102,
                        "brandName": "BrandB",
                        "model": "IND-B",
                        "standard": "0806",
                        "splitRatio": 10,
                        "totalStockNumber": 1000,
                        "priceList": [{"startNumber": 1, "endNumber": -1, "price": 0.25}],
                    }
                ]
            elif brand_param == "103":
                plist = [
                    {
                        "id": 203,
                        "code": "C200003",
                        "catalogId": 14722,
                        "brandId": 103,
                        "brandName": "BrandC",
                        "model": "IND-C",
                        "standard": "1008",
                        "splitRatio": 10,
                        "totalStockNumber": 1000,
                        "priceList": [{"startNumber": 1, "endNumber": -1, "price": 0.22}],
                    }
                ]
            else:
                plist = [
                    {
                        "id": 201,
                        "code": "C200001",
                        "catalogId": 14722,
                        "brandId": 101,
                        "brandName": "BrandA",
                        "model": "IND-A1",
                        "standard": "1008",
                        "splitRatio": 10,
                        "totalStockNumber": 1000,
                        "priceList": [{"startNumber": 1, "endNumber": -1, "price": 0.24}],
                    },
                    {
                        "id": 204,
                        "code": "C200004",
                        "catalogId": 14722,
                        "brandId": 101,
                        "brandName": "BrandA",
                        "model": "IND-A2",
                        "standard": "1008",
                        "splitRatio": 10,
                        "totalStockNumber": 1000,
                        "priceList": [{"startNumber": 1, "endNumber": -1, "price": 0.24}],
                    },
                ]

            group_std = (
                [
                    {"label": "SMD,7x6.6mm", "count": 300},
                    {"label": "1008", "count": 36},
                    {"label": "0806", "count": 4},
                ]
                if param_expr
                else [
                    {"label": "0402", "count": 500},
                    {"label": "1008", "count": 100},
                    {"label": "0806", "count": 20},
                ]
            )
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "result": {
                        "total": 40 if param_expr else 500,
                        "groupStandard": group_std,
                        "groupBrand": [
                            {"label": "BrandA", "value": "101", "count": 50},
                            {"label": "BrandB", "value": "102", "count": 10},
                            {"label": "BrandC", "value": "103", "count": 10},
                        ],
                        "paramList": [
                            {
                                "parameterName": "电感值",
                                "parameterCode": "param_34827_n",
                                "parameterType": "param_detail",
                                "unitConversionList": ["uH-1"],
                                "normUnit": "uH",
                                "minNumAndMaxNum": "0.1~1000",
                            }
                        ],
                        "productList": plist,
                    },
                },
            )

        return httpx.Response(404, json={"code": 404, "msg": "not mocked"})

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    lcsc = LCSCClient(http_client=http_client, browser_executor=FakeBrowserExecutor())  # type: ignore[arg-type]
    try:
        # 1. 带 param_filters 查询分类参数时，smallest_packages 应排除无过滤时的 0402，直接排在最前的是 0806
        info = await lcsc.inspect_catalog_parameters(
            keyword="一体成型电感",
            catalog_id=14722,
            param_filters={"电感值": "4.7uH~10uH"},
        )
        assert info["smallest_packages"][0]["package"] == "0806"
        assert info["smallest_packages"][0]["footprint_mm2"] == 3.2

        # 2. 检索时虽然合并查询被 BrandA 刷屏，但应自动回补 BrandB 和 BrandC
        cands = await lcsc.search_components(
            keyword="一体成型电感",
            catalog_id=14722,
            packages=["2016", "2520"],
            param_filters={"电感值": "4.7uH~10uH"},
            diversify_brands=True,
            enrich_specs=False,
            limit=10,
        )
        brands_found = {c.brand_name for c in cands}
        assert {"BrandA", "BrandB", "BrandC"}.issubset(brands_found)
    finally:
        await http_client.aclose()


async def test_client_builtin_ic_rgb_search_exclude_5050_and_sample_brand_backfill() -> None:
    """回归测试：内置IC RGB灯珠场景下纠正 528 误分类、支持 exclude_packages=['5050'] 且不因大额券品牌占位饿死小样品券品牌。"""

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "activity.szlcsc.com/activity/coupon" in url:
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "result": {
                        "couponModelVOListMap": {
                            "2": [
                                {
                                    "couponId": 1001,
                                    "uuid": "UUID_XL",
                                    "couponName": "15元成兴光品牌商品券",
                                    "couponAmount": 15.0,
                                    "minOrderMoney": 16.0,
                                    "brandIds": "12469",
                                    "brandNames": "XINGLIGHT(成兴光)",
                                    "couponType": "product",
                                    "customerType": "all",
                                },
                                {
                                    "couponId": 1002,
                                    "uuid": "UUID_MH",
                                    "couponName": "15元美华品牌商品券",
                                    "couponAmount": 15.0,
                                    "minOrderMoney": 16.0,
                                    "brandIds": "11965",
                                    "brandNames": "MEIHUA(美华)",
                                    "couponType": "product",
                                    "customerType": "all",
                                },
                                {
                                    "couponId": 1003,
                                    "uuid": "UUID_GG_BULK",
                                    "couponName": "30元桂光光电品牌商品券",
                                    "couponAmount": 30.0,
                                    "minOrderMoney": 200.0,
                                    "brandIds": "24911",
                                    "brandNames": "Guiguang light(桂光光电)",
                                    "couponType": "product",
                                    "customerType": "all",
                                },
                            ]
                        }
                    },
                },
            )

        if "so.szlcsc.com/phone/p/product/search" in url:
            # 模拟立创搜索对“内置IC的rgb灯珠”仅返回 528 发光二极管/LED
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "result": {
                        "groupCatalog": [{"label": "发光二极管/LED", "value": "528", "count": 7040}],
                        "productList": [
                            {"code": "C5356078", "catalogId": 528, "catalogName": "发光二极管/LED"}
                        ],
                    },
                },
            )

        if "list.szlcsc.com/phone/p/product/list" in url:
            q = request.url.params
            assert q.get("catalog") == "13484", f"expected catalog 13484, got {q.get('catalog')}"
            brand_param = q.get("brand", "")
            if brand_param == "11965":
                plist = [
                    {
                        "id": 3028831,
                        "code": "C3028831",
                        "catalogId": 13484,
                        "catalogName": "RGB LED(内置IC)",
                        "brandId": 11965,
                        "brandName": "MEIHUA(美华)",
                        "model": "MHP1515ICRGBDT",
                        "standard": "SMD-4P,1.5x1.5mm",
                        "splitRatio": 5,
                        "totalStockNumber": 4500,
                        "priceList": [{"startNumber": 1, "endNumber": -1, "price": 1.54}],
                    }
                ]
            else:
                # 合并查询仅返回成兴光(含5050、泛型SMD 5050和1615)与桂光光电(仅大额200-30券)，故意不包含美华
                plist = [
                    {
                        "id": 22461793,
                        "code": "C22461793",
                        "catalogId": 13484,
                        "catalogName": "RGB LED(内置IC)",
                        "brandId": 12469,
                        "brandName": "XINGLIGHT(成兴光)",
                        "model": "XL-5050RGBC-2812B-S",
                        "standard": "SMD5050-4P",
                        "splitRatio": 20,
                        "totalStockNumber": 100000,
                        "priceList": [{"startNumber": 1, "endNumber": -1, "price": 0.20}],
                    },
                    {
                        "id": 48586675,
                        "code": "C48586675",
                        "catalogId": 13484,
                        "catalogName": "RGB LED(内置IC)",
                        "brandId": 12469,
                        "brandName": "XINGLIGHT(成兴光)",
                        "model": "XL-5050RGBW-2812B-HM",
                        "name": "5050幻彩雾状黑面",
                        "standard": "SMD",
                        "splitRatio": 10,
                        "totalStockNumber": 9000,
                        "priceList": [{"startNumber": 1, "endNumber": -1, "price": 0.42}],
                    },
                    {
                        "id": 41413180,
                        "code": "C41413180",
                        "catalogId": 13484,
                        "catalogName": "RGB LED(内置IC)",
                        "brandId": 12469,
                        "brandName": "XINGLIGHT(成兴光)",
                        "model": "XL-1615RGBC-2812B-S",
                        "standard": "SMD-4P,1.6x1.5mm",
                        "splitRatio": 20,
                        "totalStockNumber": 174020,
                        "priceList": [{"startNumber": 1, "endNumber": -1, "price": 0.20}],
                    },
                    {
                        "id": 51933366,
                        "code": "C51933366",
                        "catalogId": 13484,
                        "catalogName": "RGB LED(内置IC)",
                        "brandId": 24911,
                        "brandName": "Guiguang light(桂光光电)",
                        "model": "GL3528RGB01H-W",
                        "standard": "SMD3528-4P",
                        "splitRatio": 10,
                        "totalStockNumber": 5000,
                        "priceList": [{"startNumber": 1, "endNumber": -1, "price": 0.27}],
                    },
                ]
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "result": {
                        "total": 327,
                        "groupStandard": [
                            {"label": "SMD5050-4P", "count": 41},
                            {"label": "SMD-4P,1.6x1.5mm", "count": 7},
                            {"label": "SMD-4P,1.5x1.5mm", "count": 3},
                            {"label": "SMD3528-4P", "count": 11},
                            {"label": "SMD", "count": 33},
                        ],
                        "groupBrand": [
                            {"label": "XINGLIGHT(成兴光)", "value": "12469", "count": 44},
                            {"label": "Guiguang light(桂光光电)", "value": "24911", "count": 21},
                            {"label": "MEIHUA(美华)", "value": "11965", "count": 2},
                        ],
                        "paramList": [],
                        "productList": plist,
                    },
                },
            )

        return httpx.Response(404, json={"code": 404, "msg": "not mocked"})

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    lcsc = LCSCClient(http_client=http_client, browser_executor=FakeBrowserExecutor())  # type: ignore[arg-type]
    try:
        cat_info = await lcsc.inspect_catalog_parameters(keyword="内置IC的rgb灯珠")
        assert cat_info["catalog_id"] == 13484
        assert cat_info["catalog_name"] == "RGB LED(内置IC)"

        cands = await lcsc.search_components(
            keyword="内置IC的rgb灯珠",
            exclude_packages=["5050"],
            diversify_brands=True,
            enrich_specs=False,
            limit=10,
        )
        codes = {c.product_code for c in cands}
        # 5050 标准封装与泛型 SMD 标注的 5050 型号都必须被过滤掉
        assert "C22461793" not in codes
        assert "C48586675" not in codes
        # 成兴光 1615 与被回补的美华 1515 必须同时入选
        assert "C41413180" in codes
        assert "C3028831" in codes
    finally:
        await http_client.aclose()
