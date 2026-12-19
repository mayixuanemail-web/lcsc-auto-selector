"""多账号隔离管理、Cookie 解析导入与 LCSCClient 多账号编排单元测试。"""

from __future__ import annotations

import json
import stat
from pathlib import Path
from typing import Any

import httpx
import pytest

from lcsc_mcp.accounts import AccountManager, normalize_account_id, parse_cookies_input
from lcsc_mcp.browser import _extract_lcsc_account_name
from lcsc_mcp.client import LCSCClient


class MultiAccountFakeExecutor:
    """按账号隔离记录调用的模拟浏览器执行器。"""

    def __init__(self, account_id: str, browser_data_dir: Path, *, logged_in: bool = True) -> None:
        self.account_id = account_id
        self.browser_data_dir = browser_data_dir
        self.logged_in = logged_in
        self.account_name = f"{account_id.upper()}_10086A" if logged_in else ""
        self.imported_cookies: list[dict[str, Any]] = []
        self.claimed_targets: list[dict[str, Any]] = []
        self.cart_targets: list[dict[str, Any]] = []

    async def check_session(
        self,
        *,
        open_login_page: bool = False,
        wait_seconds: int = 0,
    ) -> dict[str, Any]:
        return {
            "status": "logged_in" if self.logged_in else "not_logged_in",
            "logged_in": self.logged_in,
            "account_name": self.account_name,
            "browser_data_dir": str(self.browser_data_dir),
            "open_login_page": open_login_page,
            "wait_seconds": wait_seconds,
        }

    async def import_cookies(
        self,
        cookies: list[dict[str, Any]],
        *,
        verify_login: bool = True,
    ) -> dict[str, Any]:
        self.imported_cookies.extend(cookies)
        self.logged_in = True
        self.account_name = f"{self.account_id.upper()}_99881A"
        return {
            "status": "logged_in" if verify_login else "imported",
            "logged_in": True if verify_login else None,
            "imported_count": len(cookies),
            "domains": sorted({str(c["domain"]) for c in cookies}),
            "browser_data_dir": str(self.browser_data_dir),
            "account_name": self.account_name if verify_login else "",
        }

    async def claim_coupons(self, targets: list[dict[str, Any]]) -> list[dict[str, Any]]:
        self.claimed_targets.extend(targets)
        return [
            {
                "requested": t["input_id"],
                "coupon_id": t.get("coupon_id", ""),
                "coupon_uuid": t.get("coupon_uuid", ""),
                "brand_name": t.get("brand_name", ""),
                "status": "claimed" if t.get("coupon_uuid") else "not_found",
            }
            for t in targets
        ]

    async def add_to_cart(self, resolved_items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        self.cart_targets.extend(resolved_items)
        return [
            {
                "product_code": item["product_code"],
                "status": "added" if not item.get("error") else "not_found",
                "logged_in": self.logged_in,
                "added_qty": 0 if item.get("error") else item["aligned_qty"],
            }
            for item in resolved_items
        ]


def test_account_manager_crud_persistence_hot_reload_and_safety(tmp_path: Path) -> None:
    mgr = AccountManager(browser_data_dir=tmp_path)

    # 1. 默认存在 builtin default 账号，且直接映射至根 browser_data_dir（保持向后兼容）
    initial = mgr.list_accounts()
    assert len(initial) == 1
    assert initial[0].account_id == "default"
    assert initial[0].is_active is True
    assert initial[0].is_default_builtin is True
    assert Path(initial[0].browser_data_dir) == tmp_path

    # 2. 校验非法账号 ID 与保留字拦截
    for bad in ("", " ", "../evil", "a/b", "-bad", "default", "all", "accounts"):
        with pytest.raises(ValueError):
            if bad in ("default", "all", "accounts"):
                mgr.add_account(bad)
            else:
                normalize_account_id(bad)

    # 3. 新增独立账号并校验隔离目录与持久化文件权限
    work = mgr.add_account("Work_Team", label="公司采购号", notes="PLUS会员", set_active=True)
    assert work.account_id == "work_team"
    assert work.is_active is True
    assert Path(work.browser_data_dir) == tmp_path / "accounts" / "work_team"
    assert (tmp_path / "accounts" / "work_team").is_dir()
    assert (tmp_path / "accounts.json").is_file()
    mode = stat.S_IMODE((tmp_path / "accounts.json").stat().st_mode)
    assert mode == 0o600

    # 4. 重建新实例验证持久化恢复与跨实例 mtime 感知热加载
    mgr2 = AccountManager(browser_data_dir=tmp_path)
    assert mgr2.active_account_id == "work_team"
    assert {a.account_id for a in mgr2.list_accounts()} == {"default", "work_team"}

    mgr2.add_account("alt1", label="备用号")
    # mgr1 应自动感知 accounts.json 更新
    assert {a.account_id for a in mgr.list_accounts()} == {"default", "work_team", "alt1"}

    # 5. 更新账号备注与切换激活账号
    updated = mgr.update_account("alt1", label="打样小号", notes="满16减15专用")
    assert updated.label == "打样小号"
    assert updated.notes == "满16减15专用"

    switched = mgr.switch_account("alt1")
    assert switched.is_active is True
    assert mgr.active_account_id == "alt1"

    # 6. 内置 default 受保护不可删除
    with pytest.raises(ValueError, match="受保护不可删除"):
        mgr.remove_account("default")

    # 7. 删除当前激活账号并清理目录：自动切回 default，且绝不误删根目录
    (tmp_path / "accounts" / "alt1" / "dummy.txt").write_text("hi", encoding="utf-8")
    removed = mgr.remove_account("alt1", delete_browser_data=True)
    assert removed["removed_account"] == "alt1"
    assert removed["was_active"] is True
    assert removed["active_account"] == "default"
    assert removed["deleted_browser_data"] is True
    assert not (tmp_path / "accounts" / "alt1").exists()
    assert tmp_path.exists()
    assert mgr.active_account_id == "default"


def test_parse_cookies_input_formats_and_domain_filtering() -> None:
    # 1. Cookie-Editor / EditThisCookie JSON 格式 + 无关域名过滤
    raw_json = json.dumps(
        [
            {
                "name": "tgc",
                "value": "TGT-12345",
                "domain": ".jlc.com",
                "path": "/",
                "expirationDate": 1893456000.5,
                "httpOnly": True,
                "secure": True,
                "sameSite": "no_restriction",
            },
            {
                "name": "customer_info",
                "value": "abc",
                "domain": ".szlcsc.com",
                "sameSite": "lax",
            },
            {
                "name": "unrelated_sid",
                "value": "secret",
                "domain": ".example.com",
            },
        ]
    )
    parsed, skipped = parse_cookies_input(cookies_json=raw_json)
    assert skipped == 1
    assert len(parsed) == 2
    assert parsed[0]["name"] == "tgc"
    assert parsed[0]["expires"] == 1893456000.5
    assert parsed[0]["sameSite"] == "None"
    assert parsed[0]["secure"] is True
    assert parsed[1]["sameSite"] == "Lax"

    # 2. Playwright storage_state JSON 对象格式
    storage_state = json.dumps(
        {
            "cookies": [
                {"name": "PROD-JLC-CAS-SID", "value": "sid_1", "domain": "passport.jlc.com"}
            ],
            "origins": [],
        }
    )
    parsed2, skipped2 = parse_cookies_input(cookies_json=storage_state)
    assert skipped2 == 0
    assert len(parsed2) == 1
    assert parsed2[0]["domain"] == "passport.jlc.com"

    # 3. 原始 Cookie Header 字符串格式
    parsed3, skipped3 = parse_cookies_input(
        cookie_header="Cookie: sid=xyz; token=123=456",
        default_domain=".szlcsc.com",
    )
    assert skipped3 == 0
    assert [(c["name"], c["value"]) for c in parsed3] == [("sid", "xyz"), ("token", "123=456")]

    # 4. 仅包含无关域名应报错
    with pytest.raises(ValueError, match="szlcsc.com"):
        parse_cookies_input(
            cookies_json=json.dumps([{"name": "x", "value": "1", "domain": ".evil.com"}])
        )


def test_extract_lcsc_account_name() -> None:
    assert _extract_lcsc_account_name("您好，123456A 退出 个人中心") == "123456A"
    assert _extract_lcsc_account_name("您好，mayx_ee 退出 购物车") == "mayx_ee"
    assert _extract_lcsc_account_name("您好，请登录 免费注册") == ""


async def test_client_multi_account_isolation_and_cookie_import(tmp_path: Path) -> None:
    executors: dict[str, MultiAccountFakeExecutor] = {}

    def _factory(account_id: str, profile_dir: Path) -> MultiAccountFakeExecutor:
        ex = MultiAccountFakeExecutor(
            account_id,
            profile_dir,
            logged_in=(account_id == "default"),
        )
        executors[account_id] = ex
        return ex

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
                        "productList": [
                            {
                                "id": 343460,
                                "code": "C369599",
                                "catalogId": 381,
                                "brandId": 11853,
                                "brandName": "UMW(友台半导体)",
                                "model": "30N06",
                                "splitRatio": 5,
                                "totalStockNumber": 5000,
                                "priceList": [{"startNumber": 1, "endNumber": -1, "price": 0.85}],
                            }
                        ]
                    },
                },
            )
        if "list.szlcsc.com/phone/p/product/list" in url:
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "result": {
                        "productList": [
                            {
                                "id": 343460,
                                "code": "C369599",
                                "catalogId": 381,
                                "brandId": 11853,
                                "brandName": "UMW(友台半导体)",
                                "model": "30N06",
                                "splitRatio": 5,
                                "totalStockNumber": 5000,
                                "priceList": [{"startNumber": 1, "endNumber": -1, "price": 0.85}],
                            }
                        ]
                    },
                },
            )
        return httpx.Response(404, json={"code": 404})

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    lcsc = LCSCClient(
        browser_data_dir=tmp_path,
        http_client=http_client,
        browser_executor_factory=_factory,  # type: ignore[arg-type]
    )

    try:
        # 1. 创建第二个账号 alt1，不切换默认激活账号
        created = lcsc.add_account("alt1", label="备用号", notes="独立领券")
        assert created["status"] == "created"
        assert created["active_account"] == "default"

        # 2. 实时巡检全部账号登录态：default 已登录，alt1 未登录
        listed = await lcsc.list_accounts(check_login=True)
        assert listed["total"] == 2
        by_id = {a["account_id"]: a for a in listed["accounts"]}
        assert by_id["default"]["last_login_status"] == "logged_in"
        assert by_id["default"]["lcsc_account_name"] == "DEFAULT_10086A"
        assert by_id["alt1"]["last_login_status"] == "not_logged_in"

        # 3. 为 alt1 远程导入 Cookie 并自动验证登录态
        imp = await lcsc.import_account_cookies(
            cookie_header="tgc=TGT_ALT1; customer_info=info_alt1",
            account="alt1",
            verify_login=True,
        )
        assert imp["account"] == "alt1"
        assert imp["logged_in"] is True
        assert imp["imported_count"] == 2
        assert len(executors["alt1"].imported_cookies) == 2

        # 4. 显式指定 account="alt1" 领券与加购，不影响 default 执行器
        claim_alt = await lcsc.claim_coupons(["67570"], account="alt1")
        assert claim_alt[0]["account"] == "alt1"
        assert claim_alt[0]["status"] == "claimed"
        assert len(executors["alt1"].claimed_targets) == 1
        assert len(executors["default"].claimed_targets) == 0

        # 5. 切换激活账号为 alt1 后，不传 account 默认作用于 alt1
        lcsc.switch_account("alt1")
        cart_alt = await lcsc.add_to_cart([{"product_code": "C369599", "qty": 10}])
        assert cart_alt[0]["account"] == "alt1"
        assert cart_alt[0]["status"] == "added"
        assert len(executors["alt1"].cart_targets) == 1
        assert len(executors["default"].cart_targets) == 0

        # 6. 仍可临时指定 account="default" 加购
        cart_def = await lcsc.add_to_cart([{"product_code": "C369599", "qty": 5}], account="default")
        assert cart_def[0]["account"] == "default"
        assert len(executors["default"].cart_targets) == 1
    finally:
        await http_client.aclose()
