"""立创商城只读接口层（HTTPX）与写操作执行层（Playwright）统一客户端。"""

from __future__ import annotations

import asyncio
import contextlib
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
from playwright.async_api import Error as PlaywrightError

from lcsc_mcp.accounts import DEFAULT_ACCOUNT_ID, AccountManager, parse_cookies_input
from lcsc_mcp.browser import LCSCBrowserExecutor
from lcsc_mcp.config import LCSCSettings, RulesConfig
from lcsc_mcp.coupons import (
    COUPON_CENTER_API_URL,
    BrandCouponIndex,
    parse_and_filter_coupons,
)
from lcsc_mcp.models import ComponentCandidate, CouponInfo
from lcsc_mcp.optimizer import (
    align_order_qty,
    calc_subtotal,
    calculate_best_plan_for_candidate,
    calculate_cross_sku_bundle_for_candidate,
    get_unit_price,
    round_money,
)
from lcsc_mcp.search import (
    build_param_expression,
    estimate_package_footprint_mm2,
    expand_excluded_package_standards,
    expand_package_standards,
    extract_product_codes,
    infer_fallback_catalog_id,
    matches_excluded_packages,
    parse_catalog_parameters,
    parse_component_record,
    rank_search_catalogs,
    resolve_priority_catalog_hint,
    select_diverse_candidates,
)

SEARCH_API_URL = "https://so.szlcsc.com/phone/p/product/search"
CATALOG_PRODUCT_LIST_API_URL = "https://list.szlcsc.com/phone/p/product/list"
ITEM_DETAIL_API_PREFIX = "https://item.szlcsc.com/phone/p/"

_PC_HEADERS: dict[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Referer": "https://www.szlcsc.com/",
}

_MOBILE_API_HEADERS: dict[str, str] = {
    "Accept": "*/*",
    "X-Lc-Source": "Ios",
    "Accept-Language": "zh-CN,zh-Hans;q=0.9",
    "Origin": "https://m.szlcsc.com",
    "Referer": "https://m.szlcsc.com/",
    "User-Agent": (
        "Mozilla/5.0 (iPhone; CPU iPhone OS 18_1_1 like Mac OS X) "
        "AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148 Html5Plus/1.0 (Immersed/20) uni-app"
    ),
}

_GENERIC_CATEGORY_STRIP_WORDS: tuple[str, ...] = (
    "mosfet",
    "mos管",
    "mos",
    "场效应管",
    "贴片电阻",
    "贴片电容",
    "贴片电感",
    "功率电感",
    "mlcc",
    "三极管",
    "bjt",
    "线性稳压器",
    "灯珠",
    "rgb灯珠",
    "内置ic",
    "幻彩",
    "幻彩灯珠",
    "幻彩led",
    "幻彩rgb",
    "幻彩rgb灯珠",
    "全彩",
    "全彩灯珠",
    "全彩led",
    "可寻址",
    "可寻址rgb",
    "可编程",
    "可编程rgb",
    "发光二极管",
)

_LED_COMPOUND_STRIP_RE = re.compile(
    r"(?:内置ic|发光二极管|可寻址|可编程|幻彩|全彩|灯珠|rgb|led|[的()（）])+",
    re.IGNORECASE,
)


def _clean_keyword_for_catalog(keyword: str, catalog_name: str = "") -> str:
    """当已锁定具体分类 ID（如 381 场效应管(MOSFET) 或 13484 RGB LED(内置IC)）后，剔除纯品类词，保留规格/型号特征词。"""
    tokens = [t for t in re.split(r"\s+", (keyword or "").strip()) if t]
    if not tokens:
        return ""
    cat_low = (catalog_name or "").lower()
    is_led_cat = any(w in cat_low for w in ("rgb", "led", "发光二极管"))
    kept: list[str] = []
    for tok in tokens:
        t_low = tok.lower()
        if t_low in _GENERIC_CATEGORY_STRIP_WORDS:
            continue
        if cat_low and len(t_low) >= 2 and t_low in cat_low:
            continue
        if is_led_cat and not _LED_COMPOUND_STRIP_RE.sub("", t_low).strip():
            continue
        kept.append(tok)
    return " ".join(kept).strip()


class LCSCClient:
    """立创商城数据抓取（HTTPX）与持久化浏览器自动化（Playwright）客户端。"""

    def __init__(
        self,
        browser_data_dir: str | Path | None = None,
        headless: bool | None = None,
        request_delay_sec: float | None = None,
        http_client: httpx.AsyncClient | None = None,
        browser_executor: LCSCBrowserExecutor | None = None,
        default_account: str | None = None,
        browser_executor_factory: Callable[[str, Path], LCSCBrowserExecutor] | None = None,
    ) -> None:
        self.settings = LCSCSettings()
        self.rules: RulesConfig = self.settings.load_rules()

        self.browser_data_dir = Path(
            browser_data_dir if browser_data_dir is not None else self.settings.browser_data_dir
        )
        self.headless = self.settings.headless if headless is None else headless
        self.request_delay_sec = (
            self.settings.request_delay_sec
            if request_delay_sec is None
            else max(0.0, request_delay_sec)
        )

        self._external_http = http_client is not None
        self._http: httpx.AsyncClient | None = http_client
        self._injected_browser = browser_executor
        self._browser_executor_factory = browser_executor_factory
        self._persist_login_checks = not (browser_executor is not None and browser_data_dir is None)

        self.account_manager = AccountManager(
            browser_data_dir=self.browser_data_dir,
            default_account=default_account or self.settings.default_account,
        )
        self._browser_executors: dict[str, LCSCBrowserExecutor] = {}
        if browser_executor is not None:
            self._browser_executors[DEFAULT_ACCOUNT_ID] = browser_executor

        self._coupon_cache_payload: dict[str, Any] | None = None
        self._coupon_cache_ts: float = 0.0

    def _get_browser_executor(self, account_id: str | None = None) -> tuple[str, LCSCBrowserExecutor]:
        resolved_id = self.account_manager.resolve_account_id(account_id)
        executor = self._browser_executors.get(resolved_id)
        if executor is None:
            profile_dir = self.account_manager.get_browser_dir(resolved_id)
            if self._browser_executor_factory is not None:
                executor = self._browser_executor_factory(resolved_id, profile_dir)
            elif self._injected_browser is not None and resolved_id == DEFAULT_ACCOUNT_ID:
                executor = self._injected_browser
            else:
                executor = LCSCBrowserExecutor(
                    browser_data_dir=profile_dir,
                    headless=self.headless,
                    request_delay_sec=self.request_delay_sec,
                    account_id=resolved_id,
                )
            self._browser_executors[resolved_id] = executor
        return resolved_id, executor

    @property
    def _browser(self) -> LCSCBrowserExecutor:
        _, executor = self._get_browser_executor(None)
        return executor

    def _get_http(self) -> httpx.AsyncClient:
        if self._http is None or self._http.is_closed:
            self._http = httpx.AsyncClient(
                timeout=httpx.Timeout(20.0, connect=10.0),
                follow_redirects=True,
            )
            self._external_http = False
        return self._http

    async def aclose(self) -> None:
        """关闭内部维护的异步 HTTP 连接池。"""
        if self._http is not None and not self._external_http and not self._http.is_closed:
            await self._http.aclose()

    async def _fetch_raw_coupon_payload(self, force_refresh: bool = False) -> dict[str, Any]:
        """获取领券中心原始数据（带内存 TTL 缓存以减少重复请求与触发风控概率）。"""
        now = time.monotonic()
        ttl = self.settings.coupon_cache_ttl_sec
        if (
            not force_refresh
            and self._coupon_cache_payload is not None
            and (now - self._coupon_cache_ts) < ttl
        ):
            return self._coupon_cache_payload

        http = self._get_http()
        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                resp = await http.get(COUPON_CENTER_API_URL, headers=_PC_HEADERS)
                resp.raise_for_status()
                data = resp.json()
                if data.get("code") != 200:
                    raise RuntimeError(f"立创优惠券接口返回异常状态: code={data.get('code')} msg={data.get('msg')}")
                self._coupon_cache_payload = data
                self._coupon_cache_ts = time.monotonic()
                return data
            except (httpx.HTTPError, ValueError, RuntimeError) as exc:
                last_exc = exc
                if attempt < 2:
                    await asyncio.sleep(0.6 * (attempt + 1))
        raise RuntimeError(f"拉取立创商城公开优惠券失败: {last_exc}") from last_exc

    async def fetch_public_coupons(
        self,
        brand_keyword: str | None = None,
        exclude_new_user: bool = True,
        min_discount_rate: float = 0.0,
        max_net_pay: float | None = None,
        exclude_plus_and_student: bool = True,
        include_sold_out: bool = False,
        force_refresh: bool = False,
    ) -> list[CouponInfo]:
        """拉取并过滤立创商城当前公开的品牌样品券/满减券列表。"""
        payload = await self._fetch_raw_coupon_payload(force_refresh=force_refresh)
        return parse_and_filter_coupons(
            payload,
            brand_keyword=brand_keyword,
            exclude_new_user=exclude_new_user,
            exclude_plus_and_student=exclude_plus_and_student,
            min_discount_rate=min_discount_rate,
            max_net_pay=max_net_pay,
            include_sold_out=include_sold_out,
        )

    async def _mobile_get(self, url: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """调用立创移动端只读 JSON 接口并校验返回码。"""
        http = self._get_http()
        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                resp = await http.get(url, headers=_MOBILE_API_HEADERS, params=params)
                resp.raise_for_status()
                data = resp.json()
                if data.get("code") != 200:
                    raise RuntimeError(f"接口 {url} 返回错误: code={data.get('code')} msg={data.get('msg')}")
                return data.get("result") or {}
            except (httpx.HTTPError, ValueError, RuntimeError) as exc:
                last_exc = exc
                if attempt < 2:
                    await asyncio.sleep(0.4 * (attempt + 1))
        raise RuntimeError(f"请求立创接口失败 ({url}): {last_exc}") from last_exc

    async def _resolve_catalog_candidates(
        self,
        keyword: str,
        in_stock_only: bool = True,
    ) -> list[dict[str, Any]]:
        """通过全局搜索的相关性商品与类目聚合结果，返回按相关性排序的候选分类列表。"""
        clean_kw = (keyword or "").strip()
        priority_hint = resolve_priority_catalog_hint(clean_kw)
        ranked: list[dict[str, Any]] = []
        if clean_kw:
            with contextlib.suppress(httpx.HTTPError, ValueError, RuntimeError):
                res = await self._mobile_get(
                    SEARCH_API_URL,
                    params={
                        "keyword": clean_kw,
                        "currPage": 1,
                        "pageSize": 10,
                        "sort": 0,
                        "stock": in_stock_only,
                    },
                )
                ranked = rank_search_catalogs(
                    clean_kw,
                    res.get("groupCatalog"),
                    res.get("productList"),
                )

        if priority_hint is not None:
            hint_cid, hint_name = priority_hint
            existing = next((c for c in ranked if int(c["catalog_id"]) == hint_cid), None)
            rest = [c for c in ranked if int(c["catalog_id"]) != hint_cid]
            promoted = existing or {
                "catalog_id": hint_cid,
                "catalog_name": hint_name,
                "in_stock_count": 0,
            }
            return [promoted, *rest]

        if ranked:
            return ranked

        fallback_id = infer_fallback_catalog_id(clean_kw)
        if fallback_id is not None:
            return [{"catalog_id": fallback_id, "catalog_name": "", "in_stock_count": 0}]
        return []

    async def _resolve_catalog(
        self,
        keyword: str,
        in_stock_only: bool = True,
    ) -> tuple[int | None, str]:
        """定位最匹配的主导元器件分类 ID 与名称（综合立创相关性排序与类目名匹配）。"""
        ranked = await self._resolve_catalog_candidates(keyword, in_stock_only=in_stock_only)
        if ranked:
            return int(ranked[0]["catalog_id"]), str(ranked[0].get("catalog_name") or "")
        return None, ""

    async def inspect_catalog_parameters(
        self,
        keyword: str,
        catalog_id: int | None = None,
        param_filters: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """查询目标元器件分类支持的结构化参数定义、封装分布（含最小体积封装排行）及可用样品券品牌概览。

        传入可选 `param_filters` 时，会进一步按电气参数过滤后返回实际可行的封装与有券品牌列表，
        便于在“体积尽可能小 + 满足特定电流/耐压/感值”场景下精准锁定最小可行封装。
        """
        cat_name = ""
        resolved_cid = catalog_id
        candidate_catalogs: list[dict[str, Any]] = []
        if resolved_cid is None:
            candidate_catalogs = await self._resolve_catalog_candidates(keyword, in_stock_only=True)
            if candidate_catalogs:
                resolved_cid = int(candidate_catalogs[0]["catalog_id"])
                cat_name = str(candidate_catalogs[0].get("catalog_name") or "")
        if resolved_cid is None:
            return {
                "catalog_id": None,
                "catalog_name": "",
                "message": f"未能从关键词 '{keyword}' 解析出对应元器件分类，请换用更具体的品类名（如 MOSFET、贴片电容、LDO）。",
                "candidate_catalogs": [],
                "parameters": [],
                "top_packages": [],
                "smallest_packages": [],
                "sample_coupon_brands": [],
            }

        list_res = await self._mobile_get(
            CATALOG_PRODUCT_LIST_API_URL,
            params={
                "catalog": resolved_cid,
                "keyword": "",
                "currPage": 1,
                "pageSize": 5,
                "stock": True,
            },
        )
        if not cat_name:
            plist = list_res.get("productList") or []
            if plist:
                cat_name = str(plist[0].get("catalogName") or "")
        if (
            candidate_catalogs
            and int(candidate_catalogs[0].get("catalog_id") or -1) == resolved_cid
            and int(candidate_catalogs[0].get("in_stock_count") or 0) == 0
            and int(list_res.get("total") or 0) > 0
        ):
            candidate_catalogs[0]["in_stock_count"] = int(list_res.get("total") or 0)

        raw_param_list = list_res.get("paramList")
        params = parse_catalog_parameters(raw_param_list)

        active_res = list_res
        applied_param_expr = ""
        if param_filters:
            applied_param_expr = build_param_expression(param_filters, raw_param_list)
            if applied_param_expr:
                active_res = await self._mobile_get(
                    CATALOG_PRODUCT_LIST_API_URL,
                    params={
                        "catalog": resolved_cid,
                        "keyword": "",
                        "currPage": 1,
                        "pageSize": 5,
                        "stock": True,
                        "param": applied_param_expr,
                    },
                )

        raw_standards = active_res.get("groupStandard") or []
        top_packages = [
            {"package": str(s.get("label")), "in_stock_count": int(s.get("count") or 0)}
            for s in raw_standards[:25]
            if s.get("label")
        ]

        sized_packages: list[tuple[float, int, str]] = []
        for s in raw_standards:
            lbl = str(s.get("label") or "").strip()
            cnt = int(s.get("count") or 0)
            if not lbl or cnt <= 0:
                continue
            area = estimate_package_footprint_mm2(lbl)
            if area is not None:
                sized_packages.append((area, -cnt, lbl))
        sized_packages.sort()
        smallest_packages = [
            {
                "package": lbl,
                "in_stock_count": -neg_cnt,
                "footprint_mm2": round(area, 2),
            }
            for area, neg_cnt, lbl in sized_packages[:15]
        ]

        coupons = await self.fetch_public_coupons(exclude_new_user=True)
        cpn_idx = BrandCouponIndex(coupons)
        coupon_brands = []
        for b in active_res.get("groupBrand") or []:
            bid = str(b.get("value") or "")
            best_c = cpn_idx.best_coupon_for_brand_in_catalog(
                bid,
                resolved_cid,
                max_sample_net_pay=15.0,
            )
            if best_c is not None:
                coupon_brands.append(
                    {
                        "brand_id": bid,
                        "brand_name": str(b.get("label") or best_c.brand_name),
                        "sku_count": int(b.get("count") or 0),
                        "best_coupon": f"满{best_c.threshold:g}减{best_c.discount:g} ({best_c.title})",
                    }
                )

        return {
            "catalog_id": resolved_cid,
            "catalog_name": cat_name,
            "total_in_stock_skus": int(active_res.get("total") or 0),
            "applied_param_filters": param_filters or {},
            "candidate_catalogs": candidate_catalogs[:8],
            "parameters": [p.model_dump() for p in params],
            "top_packages": top_packages,
            "smallest_packages": smallest_packages,
            "sample_coupon_brands": coupon_brands[:30],
        }

    async def _enrich_candidate_specs(
        self,
        candidates: list[ComponentCandidate],
        concurrency: int = 6,
    ) -> None:
        """并发调用详情接口补全候选元器件的完整电气参数字典（如导通电阻、阈值电压、Qg 等）。"""
        sem = asyncio.Semaphore(max(1, concurrency))

        async def _enrich_one(cand: ComponentCandidate) -> None:
            if not cand.product_sign_id:
                return
            async with sem:
                try:
                    det = await self._mobile_get(f"{ITEM_DETAIL_API_PREFIX}{cand.product_sign_id}")
                except (httpx.HTTPError, ValueError, RuntimeError):
                    return
                raw_param = det.get("param")
                if isinstance(raw_param, dict):
                    cleaned_specs = {
                        str(k).strip(): str(v).strip()
                        for k, v in raw_param.items()
                        if k and v not in (None, "", "-") and str(v).strip() != "-"
                    }
                    if cleaned_specs:
                        cand.specs = cleaned_specs

                pdf_raw = str(det.get("pdfUrl") or "").strip()
                if pdf_raw and not cand.datasheet_url:
                    cand.datasheet_url = (
                        pdf_raw
                        if pdf_raw.startswith("http")
                        else f"https://atta.szlcsc.com/{pdf_raw.lstrip('/')}"
                    )

                min_buy_packets = int(det.get("minBuyNumber") or 1)
                if min_buy_packets > 1:
                    cand.min_order_qty = max(cand.min_order_qty, min_buy_packets * cand.step_qty)

        await asyncio.gather(*(_enrich_one(c) for c in candidates))

    async def resolve_product_by_code(
        self,
        product_code: str,
        coupon_index: BrandCouponIndex | None = None,
        enrich_specs: bool = True,
    ) -> ComponentCandidate | None:
        """根据精确的立创商品编号（如 C369599）查询包含阶梯价、库存、起订步长与样品券的完整信息。"""
        code = (product_code or "").strip().upper()
        if not code:
            return None

        search_res = await self._mobile_get(
            SEARCH_API_URL,
            params={"keyword": code, "currPage": 1, "pageSize": 10},
        )
        plist = search_res.get("productList") or []
        exact = next((p for p in plist if str(p.get("code") or "").upper() == code), None)
        if exact is None:
            return None

        cat_id = exact.get("catalogId")
        target_raw = exact
        if cat_id:
            cat_res = await self._mobile_get(
                CATALOG_PRODUCT_LIST_API_URL,
                params={"catalog": cat_id, "keyword": code, "currPage": 1, "pageSize": 10},
            )
            cat_match = next(
                (p for p in (cat_res.get("productList") or []) if str(p.get("code") or "").upper() == code),
                None,
            )
            if cat_match is not None:
                target_raw = cat_match

        cand = parse_component_record(target_raw, coupon_index=coupon_index)
        if cand is not None and enrich_specs:
            await self._enrich_candidate_specs([cand], concurrency=1)
        return cand

    async def search_components(
        self,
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
        enrich_specs: bool = True,
    ) -> list[ComponentCandidate]:
        """按关键词、封装（含白名单/排除名单）与可选结构化参数检索候选元器件，关联品牌样品券并补全电气参数。"""
        safe_limit = max(1, min(int(limit or 20), 60))
        coupons = await self.fetch_public_coupons(exclude_new_user=True)
        coupon_index = BrandCouponIndex(coupons)

        # 分支 1：直接输入了一个或多个 C 编号（如 "C369599 C5807887"）
        direct_codes = extract_product_codes(keyword)
        if direct_codes:
            resolved = await asyncio.gather(
                *(
                    self.resolve_product_by_code(
                        code,
                        coupon_index=coupon_index,
                        enrich_specs=enrich_specs,
                    )
                    for code in direct_codes[:safe_limit]
                )
            )
            return [
                c
                for c in resolved
                if c is not None and (not in_stock_only or c.stock > 0)
            ]

        # 分支 2：按品类 + 关键词/封装/参数检索
        cat_name = ""
        resolved_cid = catalog_id
        if resolved_cid is None:
            resolved_cid, cat_name = await self._resolve_catalog(keyword, in_stock_only=in_stock_only)

        if resolved_cid is None:
            return []

        # 当使用了精确 param_filters 时，分类内列表查询默认不再叠加容易误伤标题的泛词；
        # 若未使用 param_filters，则剔除纯分类名后保留规格词（如 "60V 30A"）并在 0 结果时自动回退
        list_kw = "" if param_filters else _clean_keyword_for_catalog(keyword, cat_name)

        discovery = await self._mobile_get(
            CATALOG_PRODUCT_LIST_API_URL,
            params={
                "catalog": resolved_cid,
                "keyword": list_kw,
                "currPage": 1,
                "pageSize": 30,
                "stock": in_stock_only,
                "sort": 1,
            },
        )
        if int(discovery.get("total") or 0) == 0 and list_kw:
            list_kw = ""
            discovery = await self._mobile_get(
                CATALOG_PRODUCT_LIST_API_URL,
                params={
                    "catalog": resolved_cid,
                    "keyword": "",
                    "currPage": 1,
                    "pageSize": 30,
                    "stock": in_stock_only,
                    "sort": 1,
                },
            )

        excluded_stds = expand_excluded_package_standards(
            exclude_packages, discovery.get("groupStandard")
        )
        expanded_stds = expand_package_standards(
            packages, discovery.get("groupStandard"), max_expanded=24
        )
        if excluded_stds and expanded_stds:
            expanded_stds = [s for s in expanded_stds if s.upper() not in excluded_stds]
        standard_filter = "$".join(expanded_stds) if expanded_stds else None
        param_expr = build_param_expression(param_filters, discovery.get("paramList")) or None

        def _accept_candidate(cand: ComponentCandidate | None) -> bool:
            if cand is None:
                return False
            if in_stock_only and cand.stock <= 0:
                return False
            return not (
                exclude_packages and matches_excluded_packages(cand, exclude_packages, excluded_stds)
            )

        # 如果带上了封装或参数过滤，重新刷新一次该过滤条件下的品牌聚合列表，以便精准定位有货的有券品牌
        base_query_params: dict[str, Any] = {
            "catalog": resolved_cid,
            "keyword": list_kw,
            "currPage": 1,
            "pageSize": max(30, safe_limit * 2),
            "stock": in_stock_only,
            "sort": 1,
        }
        if standard_filter:
            base_query_params["standard"] = standard_filter
        if param_expr:
            base_query_params["param"] = param_expr

        if brand_keyword:
            kw_low = brand_keyword.strip().lower()
            matched_bids = [
                str(b.get("value"))
                for b in (discovery.get("groupBrand") or [])
                if b.get("value")
                and (kw_low in str(b.get("label") or "").lower() or kw_low == str(b.get("value")))
            ]
            if matched_bids:
                base_query_params["brand"] = "$".join(matched_bids[:20])

        baseline_res = await self._mobile_get(CATALOG_PRODUCT_LIST_API_URL, params=base_query_params)
        # 若叠加封装/参数后 list_kw 过于严苛导致 0 结果，自动放宽 list_kw 重试一次
        if int(baseline_res.get("total") or 0) == 0 and list_kw and (standard_filter or param_expr):
            base_query_params["keyword"] = ""
            baseline_res = await self._mobile_get(CATALOG_PRODUCT_LIST_API_URL, params=base_query_params)

        baseline_pool = [
            cand
            for raw in (baseline_res.get("productList") or [])
            if _accept_candidate(cand := parse_component_record(raw, coupon_index=coupon_index))
        ]

        coupon_pool: list[ComponentCandidate] = [c for c in baseline_pool if c.available_coupons]

        # 若开启优先有券厂家且未强制锁定单一品牌，专门针对当前过滤条件下有货的样品券品牌发起一次定向拉取
        if prefer_coupon_brands and not brand_keyword:
            active_group_brands = {
                str(b.get("value")): int(b.get("count") or 0)
                for b in (baseline_res.get("groupBrand") or [])
                if b.get("value")
            }
            sample_bids = [
                bid
                for bid in coupon_index.eligible_brand_ids_for_catalog(
                    resolved_cid, max_sample_net_pay=15.0
                )
                if bid in active_group_brands
            ]
            if len(sample_bids) < 3:
                wider_bids = [
                    bid
                    for bid in coupon_index.eligible_brand_ids_for_catalog(
                        resolved_cid, max_sample_net_pay=None
                    )
                    if bid in active_group_brands and bid not in sample_bids
                ]
                sample_bids.extend(wider_bids)

            if sample_bids:
                cpn_params = dict(base_query_params)
                cpn_params["brand"] = "$".join(sample_bids[:30])
                cpn_params["pageSize"] = min(100, max(50, safe_limit * 4))
                cpn_params["sort"] = 1
                cpn_res = await self._mobile_get(CATALOG_PRODUCT_LIST_API_URL, params=cpn_params)
                for raw in cpn_res.get("productList") or []:
                    cand = parse_component_record(raw, coupon_index=coupon_index)
                    if _accept_candidate(cand) and cand is not None and cand.available_coupons:
                        coupon_pool.append(cand)

                # 防单品牌刷屏饿死其他有券厂家：仅统计 sample_bids 内部的已覆盖品牌，避免低折大额券品牌占位误判
                if diversify_brands and len(sample_bids) > 1:
                    sample_bid_set = set(sample_bids)
                    covered_bids = {
                        c.brand_id for c in coupon_pool if c.brand_id in sample_bid_set
                    }
                    target_brand_coverage = min(len(sample_bids), max(8, min(safe_limit, 12)))
                    if len(covered_bids) < target_brand_coverage:
                        missing_bids = [
                            bid for bid in sample_bids if bid not in covered_bids
                        ][: target_brand_coverage - len(covered_bids)]
                        sem = asyncio.Semaphore(4)
                        backfill_page_size = 15 if exclude_packages else 6

                        async def _fetch_single_brand(bid: str) -> list[ComponentCandidate]:
                            async with sem:
                                single_params = dict(base_query_params)
                                single_params["brand"] = bid
                                single_params["pageSize"] = backfill_page_size
                                single_params["sort"] = 1
                                try:
                                    b_res = await self._mobile_get(
                                        CATALOG_PRODUCT_LIST_API_URL,
                                        params=single_params,
                                    )
                                except (httpx.HTTPError, ValueError, RuntimeError):
                                    return []
                                out: list[ComponentCandidate] = []
                                for raw_b in b_res.get("productList") or []:
                                    cand_b = parse_component_record(
                                        raw_b, coupon_index=coupon_index
                                    )
                                    if (
                                        _accept_candidate(cand_b)
                                        and cand_b is not None
                                        and cand_b.available_coupons
                                    ):
                                        out.append(cand_b)
                                return out

                        extra_batches = await asyncio.gather(
                            *(_fetch_single_brand(bid) for bid in missing_bids)
                        )
                        for batch in extra_batches:
                            coupon_pool.extend(batch)

        selected = select_diverse_candidates(
            coupon_pool=coupon_pool,
            baseline_pool=baseline_pool,
            limit=safe_limit,
            prefer_coupon_brands=prefer_coupon_brands,
            diversify_brands=diversify_brands,
            include_no_coupon_baseline=self.rules.coupon_strategy.compare_against_no_coupon_lowest_price,
            excluded_brands=self.rules.search_preferences.excluded_brands,
            preferred_warehouses=self.rules.search_preferences.preferred_warehouses,
        )

        if enrich_specs and selected:
            await self._enrich_candidate_specs(selected)
            if exclude_packages:
                selected = [
                    c
                    for c in selected
                    if not matches_excluded_packages(c, exclude_packages, excluded_stds)
                ]

        return selected

    async def find_brand_filler_bundle(
        self,
        product_code: str,
        desired_qty: int = 1,
        coupon_id: str | None = None,
        max_catalogs_to_scan: int = 5,
    ) -> dict[str, Any]:
        """针对样品金额略低于品牌样品券门槛的商品，跨分类检索同品牌最便宜的凑单品并精算最优跨 SKU 凑券方案。"""
        code = (product_code or "").strip().upper()
        coupons = await self.fetch_public_coupons(exclude_new_user=True)
        coupon_index = BrandCouponIndex(coupons)

        cand = await self.resolve_product_by_code(code, coupon_index=coupon_index, enrich_specs=True)
        if cand is None or not cand.price_tiers:
            return {
                "found": False,
                "product_code": code,
                "message": f"未检索到有效的现货商品编号：{code}",
            }

        target_cand = cand
        if coupon_id:
            cid_q = coupon_id.strip()
            filtered_cpns = [
                c
                for c in cand.available_coupons
                if c.coupon_id == cid_q or c.coupon_uuid.upper() == cid_q.upper()
            ]
            if filtered_cpns:
                target_cand = cand.model_copy(update={"available_coupons": filtered_cpns})

        strategy = self.rules.coupon_strategy
        single_plan = calculate_best_plan_for_candidate(
            candidate=target_cand,
            desired_qty=desired_qty,
            allow_quantity_bump=strategy.allow_quantity_bump_for_threshold,
            max_budget_overflow_ratio=strategy.max_budget_overflow_ratio,
            max_extra_spend=strategy.max_extra_spend,
        )

        base_qty = align_order_qty(desired_qty, target_cand.min_order_qty, target_cand.step_qty)
        base_unit = get_unit_price(target_cand.price_tiers, base_qty)
        base_total = calc_subtotal(base_unit, base_qty)

        gap_coupons = [
            c
            for c in target_cand.available_coupons
            if not c.is_sold_out and round_money(c.threshold - base_total) > 0
        ]

        filler_pool: list[ComponentCandidate] = []
        scanned_catalogs: list[dict[str, Any]] = []

        if gap_coupons and target_cand.brand_id:
            # 1. 按价格升序全局搜索该品牌现货，提取最便宜商品所在的分类 ID
            brand_search = await self._mobile_get(
                SEARCH_API_URL,
                params={
                    "brand": target_cand.brand_id,
                    "keyword": "",
                    "currPage": 1,
                    "pageSize": 15,
                    "stock": True,
                    "sort": 1,
                },
            )
            cat_order: list[tuple[int, str]] = []
            seen_cids: set[int] = set()
            for prod in brand_search.get("productList") or []:
                cid_raw = prod.get("catalogId")
                if cid_raw is not None and str(cid_raw).isdigit():
                    cid_i = int(cid_raw)
                    if cid_i not in seen_cids:
                        seen_cids.add(cid_i)
                        cat_order.append((cid_i, str(prod.get("catalogName") or "")))
            for gc in brand_search.get("groupCatalog") or []:
                cid_s = str(gc.get("value") or "").strip()
                if cid_s.isdigit():
                    cid_i = int(cid_s)
                    if cid_i not in seen_cids:
                        seen_cids.add(cid_i)
                        cat_order.append((cid_i, str(gc.get("label") or "")))
            if target_cand.catalog_id is not None and target_cand.catalog_id not in seen_cids:
                seen_cids.add(target_cand.catalog_id)
                cat_order.append((target_cand.catalog_id, target_cand.catalog_name))

            # 仅扫描满足至少一张缺口券类目限制的分类
            eligible_cats = [
                (cid_i, cname)
                for cid_i, cname in cat_order
                if any(
                    cp.applies_to_component(brand_id=target_cand.brand_id, catalog_id=cid_i)
                    for cp in gap_coupons
                )
            ][: max(1, min(max_catalogs_to_scan, 8))]

            async def _fetch_cat_fillers(cid_i: int, cname: str) -> list[ComponentCandidate]:
                try:
                    res = await self._mobile_get(
                        CATALOG_PRODUCT_LIST_API_URL,
                        params={
                            "catalog": cid_i,
                            "brand": target_cand.brand_id,
                            "currPage": 1,
                            "pageSize": 10,
                            "stock": True,
                            "sort": 1,
                        },
                    )
                except (httpx.HTTPError, ValueError, RuntimeError):
                    return []
                items: list[ComponentCandidate] = []
                for raw in res.get("productList") or []:
                    parsed = parse_component_record(raw, coupon_index=coupon_index)
                    if parsed is not None and parsed.stock > 0 and parsed.price_tiers:
                        items.append(parsed)
                if items:
                    scanned_catalogs.append(
                        {"catalog_id": cid_i, "catalog_name": cname or items[0].catalog_name, "count": len(items)}
                    )
                return items

            cat_batches = await asyncio.gather(
                *(_fetch_cat_fillers(cid_i, cname) for cid_i, cname in eligible_cats)
            )
            seen_codes: set[str] = {target_cand.product_code}
            for batch in cat_batches:
                for item in batch:
                    if item.product_code not in seen_codes:
                        seen_codes.add(item.product_code)
                        filler_pool.append(item)

        bundle_plan = (
            calculate_cross_sku_bundle_for_candidate(
                candidate=target_cand,
                filler_pool=filler_pool,
                desired_qty=desired_qty,
                max_budget_overflow_ratio=strategy.max_budget_overflow_ratio,
                max_extra_spend=strategy.max_extra_spend,
            )
            if filler_pool
            else None
        )

        # 择优：若跨 SKU 搭配方案比单 SKU 方案折合单价更低（或同单价实付更低），则推荐搭配方案
        use_bundle = bundle_plan is not None and (
            bundle_plan.effective_unit_price,
            bundle_plan.final_total,
        ) < (
            single_plan.effective_unit_price,
            single_plan.final_total,
        )
        recommended = bundle_plan if use_bundle else single_plan
        saved_vs_single = (
            round_money(single_plan.final_total - bundle_plan.final_total)
            if (use_bundle and bundle_plan is not None)
            else 0.0
        )

        coupon_ids_to_claim: list[str] = []
        if recommended.applied_coupon and not recommended.applied_coupon.is_claimed:
            cid_claim = recommended.applied_coupon.coupon_uuid or recommended.applied_coupon.coupon_id
            if cid_claim:
                coupon_ids_to_claim.append(cid_claim)

        cart_items: list[dict[str, Any]] = [
            {
                "product_code": recommended.product_code,
                "qty": recommended.recommended_qty,
                "brand_name": recommended.brand_name,
                "model": recommended.model,
            }
        ]
        for fi in recommended.filler_items:
            cart_items.append(
                {
                    "product_code": fi["product_code"],
                    "qty": fi["qty"],
                    "brand_name": fi.get("brand_name", recommended.brand_name),
                    "model": fi.get("model", ""),
                    "is_coupon_filler": True,
                }
            )

        if use_bundle and bundle_plan is not None:
            fi = bundle_plan.filler_items[0]
            summary = (
                f"推荐跨 SKU 凑券：{target_cand.product_code} ({target_cand.model}) × {base_qty} "
                f"+ 同品牌凑单品 {fi['product_code']} ({fi['model']}) × {fi['qty']}（￥{fi['subtotal']:.2f}），"
                f"券前 ￥{bundle_plan.subtotal_before_coupon:.2f}，抵扣 ￥{bundle_plan.discount_amount:.2f}，"
                f"实付仅 ￥{bundle_plan.final_total:.2f}（相比单 SKU 方案实付 ￥{single_plan.final_total:.2f} "
                f"再省 ￥{saved_vs_single:.2f}）。"
            )
        elif not gap_coupons:
            summary = (
                f"商品 {target_cand.product_code} 购买 {base_qty} 颗已达可用券门槛或无适用缺口券，"
                f"无需跨 SKU 搭配，沿用单 SKU 方案（实付 ￥{single_plan.final_total:.2f}）。"
            )
        else:
            summary = (
                f"已扫描同品牌 {len(scanned_catalogs)} 个分类共 {len(filler_pool)} 款低价现货，"
                f"单 SKU 方案（买 {single_plan.recommended_qty} 颗实付 ￥{single_plan.final_total:.2f}，"
                f"折合 ￥{single_plan.effective_unit_price:.4f}/颗）已是最优。"
            )

        return {
            "found": True,
            "product_code": target_cand.product_code,
            "brand_name": target_cand.brand_name,
            "model": target_cand.model,
            "desired_qty": base_qty,
            "no_coupon_total": base_total,
            "scanned_catalogs": scanned_catalogs,
            "filler_candidates_evaluated": len(filler_pool),
            "single_sku_plan": single_plan.model_dump(),
            "cross_sku_bundle_plan": bundle_plan.model_dump() if bundle_plan is not None else None,
            "recommended_plan": recommended.model_dump(),
            "saved_vs_single_sku": saved_vs_single,
            "coupon_ids_to_claim": coupon_ids_to_claim,
            "cart_items": cart_items,
            "summary_note": summary,
        }

    async def list_accounts(self, check_login: bool = False) -> dict[str, Any]:
        """列出所有已配置的立创商城账号及当前激活账号；可选逐个实时检查登录状态。"""
        profiles = self.account_manager.list_accounts()
        live_checks: dict[str, dict[str, Any]] = {}
        if check_login:
            for profile in profiles:
                try:
                    live_checks[profile.account_id] = await self.check_login_status(
                        account=profile.account_id
                    )
                except (PlaywrightError, RuntimeError, ValueError, OSError) as exc:
                    live_checks[profile.account_id] = {
                        "status": "error",
                        "logged_in": False,
                        "message": f"检查账号 {profile.account_id} 登录态失败：{exc}",
                    }
            profiles = self.account_manager.list_accounts()

        accounts_out: list[dict[str, Any]] = []
        for profile in profiles:
            item = profile.model_dump()
            if profile.account_id in live_checks:
                item["live_check"] = live_checks[profile.account_id]
            accounts_out.append(item)

        return {
            "active_account": self.account_manager.active_account_id,
            "total": len(accounts_out),
            "accounts": accounts_out,
        }

    def add_account(
        self,
        account_id: str,
        *,
        label: str = "",
        notes: str = "",
        set_active: bool = False,
    ) -> dict[str, Any]:
        """新增一个拥有独立持久化浏览器目录的立创商城账号配置。"""
        profile = self.account_manager.add_account(
            account_id,
            label=label,
            notes=notes,
            set_active=set_active,
        )
        return {
            "status": "created",
            "active_account": self.account_manager.active_account_id,
            "account": profile.model_dump(),
            "message": (
                f"已创建账号 {profile.account_id}（备注名：{profile.label}，"
                f"独立目录：{profile.browser_data_dir}）"
                + ("，并已设为当前默认激活账号。" if profile.is_active else "。")
                + "请通过 import_account_cookies 导入 Cookie 或在桌面模式调用 check_browser_session 登录该账号。"
            ),
        }

    def switch_account(self, account_id: str) -> dict[str, Any]:
        """切换当前默认激活的立创商城账号（持久化保存）。"""
        profile = self.account_manager.switch_account(account_id)
        return {
            "status": "switched",
            "active_account": profile.account_id,
            "account": profile.model_dump(),
            "message": (
                f"已将当前默认激活账号切换为 {profile.account_id}"
                + (f"（{profile.label}）" if profile.label else "")
                + "，后续未显式指定 account 参数的领券与加购操作都将作用于该账号。"
            ),
        }

    def update_account(
        self,
        account_id: str,
        *,
        label: str | None = None,
        notes: str | None = None,
    ) -> dict[str, Any]:
        """更新指定立创商城账号的显示名称或备注信息。"""
        profile = self.account_manager.update_account(
            account_id,
            label=label,
            notes=notes,
        )
        return {
            "status": "updated",
            "active_account": self.account_manager.active_account_id,
            "account": profile.model_dump(),
            "message": f"已更新账号 {profile.account_id} 的配置信息。",
        }

    def remove_account(
        self,
        account_id: str,
        *,
        delete_browser_data: bool = False,
    ) -> dict[str, Any]:
        """移除指定立创商城账号配置（内置 default 账号受保护不可删除）。"""
        info = self.account_manager.remove_account(
            account_id,
            delete_browser_data=delete_browser_data,
        )
        self._browser_executors.pop(info["removed_account"], None)
        return {
            "status": "removed",
            **info,
            "message": (
                f"已移除账号 {info['removed_account']}"
                + ("并清理了独立浏览器目录" if info["deleted_browser_data"] else "（保留了浏览器目录文件）")
                + (
                    f"，因该账号原为激活账号，已自动切回 {info['active_account']}。"
                    if info["was_active"]
                    else "。"
                )
            ),
        }

    async def import_account_cookies(
        self,
        *,
        cookies: list[dict[str, Any]] | None = None,
        cookies_json: str = "",
        cookie_header: str = "",
        account: str | None = None,
        default_domain: str = ".szlcsc.com",
        verify_login: bool = True,
    ) -> dict[str, Any]:
        """为指定立创商城账号导入浏览器 Cookie（便于在线/无桌面环境配置多账号登录态）。"""
        normalized, skipped_other_domains = parse_cookies_input(
            cookies=cookies,
            cookies_json=cookies_json,
            cookie_header=cookie_header,
            default_domain=default_domain,
        )
        resolved_id, executor = self._get_browser_executor(account)
        profile = self.account_manager.get_account(resolved_id)

        result = await executor.import_cookies(normalized, verify_login=verify_login)
        status = str(result.get("status") or "")
        if self._persist_login_checks and status in (
            "logged_in",
            "not_logged_in",
            "needs_manual_verification",
        ):
            self.account_manager.record_login_check(
                resolved_id,
                status=status,
                lcsc_account_name=str(result.get("account_name") or ""),
            )

        return {
            **result,
            "account": resolved_id,
            "account_label": profile.label,
            "skipped_other_domains": skipped_other_domains,
        }

    async def check_login_status(
        self,
        open_login_page: bool = False,
        wait_seconds: int = 0,
        account: str | None = None,
    ) -> dict[str, Any]:
        """检查指定账号（默认当前激活账号）持久化浏览器目录中的立创商城登录状态。"""
        resolved_id, executor = self._get_browser_executor(account)
        profile = self.account_manager.get_account(resolved_id)
        result = await executor.check_session(
            open_login_page=open_login_page,
            wait_seconds=wait_seconds,
        )
        status = str(result.get("status") or "")
        if self._persist_login_checks and status in (
            "logged_in",
            "not_logged_in",
            "needs_manual_verification",
        ):
            self.account_manager.record_login_check(
                resolved_id,
                status=status,
                lcsc_account_name=str(result.get("account_name") or ""),
            )
        return {
            **result,
            "account": resolved_id,
            "account_label": profile.label,
        }

    async def claim_coupons(
        self,
        coupon_ids: list[str],
        account: str | None = None,
    ) -> list[dict[str, Any]]:
        """通过 Playwright 持久化登录态批量领取目标样品券（支持传入优惠券 ID、UUID 或品牌名称，可指定账号）。"""
        if not coupon_ids:
            return []

        resolved_id, executor = self._get_browser_executor(account)

        # 拉取全量商品券（包含新人/已领完状态）以确保显式指定的 ID/UUID 均能精确解析到状态
        all_coupons = await self.fetch_public_coupons(
            exclude_new_user=False,
            exclude_plus_and_student=False,
            include_sold_out=True,
        )
        full_index = BrandCouponIndex(all_coupons)

        targets: list[dict[str, Any]] = []
        seen_uuids: set[str] = set()
        for raw_ident in coupon_ids:
            ident = (raw_ident or "").strip()
            if not ident:
                continue
            matched = full_index.resolve_identifier(ident)
            if not matched:
                targets.append(
                    {
                        "input_id": ident,
                        "coupon_id": "",
                        "coupon_uuid": "",
                        "brand_name": "",
                        "title": "",
                    }
                )
                continue

            # 若用户传入的是品牌名，优先挑选非新人、非 PLUS/学生、未抢光且折扣最高的样品券
            matched.sort(
                key=lambda c: (
                    1 if c.is_sold_out else 0,
                    1 if c.is_new_user_only else 0,
                    1 if c.customer_type != "all" else 0,
                    -c.discount_rate,
                    c.min_net_pay,
                )
            )
            chosen = matched[0]
            dedup_key = chosen.coupon_uuid or chosen.coupon_id
            if dedup_key in seen_uuids:
                continue
            seen_uuids.add(dedup_key)
            targets.append(
                {
                    "input_id": ident,
                    "coupon_id": chosen.coupon_id,
                    "coupon_uuid": chosen.coupon_uuid,
                    "brand_name": chosen.brand_name,
                    "title": chosen.title,
                    "is_claimed": chosen.is_claimed,
                    "is_sold_out": chosen.is_sold_out,
                }
            )

        raw_results = await executor.claim_coupons(targets)
        statuses = {str(r.get("status") or "") for r in raw_results}
        if self._persist_login_checks:
            if "not_logged_in" in statuses:
                self.account_manager.record_login_check(resolved_id, status="not_logged_in")
            elif "needs_manual_verification" in statuses:
                self.account_manager.record_login_check(
                    resolved_id, status="needs_manual_verification"
                )
            elif statuses & {"claimed", "already_claimed"}:
                self.account_manager.record_login_check(resolved_id, status="logged_in")

        return [{**entry, "account": resolved_id} for entry in raw_results]

    async def add_to_cart(
        self,
        items: list[dict[str, Any]],
        account: str | None = None,
    ) -> list[dict[str, Any]]:
        """通过 Playwright 持久化登录态将选定 SKU 与数量批量加入指定账号的立创商城购物车。"""
        if not items:
            return []

        resolved_id, executor = self._get_browser_executor(account)

        resolved_items: list[dict[str, Any]] = []
        for entry in items:
            pcode = str(
                entry.get("product_code") or entry.get("code") or ""
            ).strip().upper()
            raw_qty = (
                entry.get("qty")
                if entry.get("qty") is not None
                else (
                    entry.get("quantity")
                    if entry.get("quantity") is not None
                    else entry.get("recommended_qty", 1)
                )
            )
            try:
                req_qty = max(1, int(raw_qty))
            except (TypeError, ValueError):
                req_qty = 1

            if not re.match(r"^C\d{3,12}$", pcode):
                resolved_items.append(
                    {
                        "product_code": pcode or str(entry),
                        "requested_qty": req_qty,
                        "aligned_qty": req_qty,
                        "error": f"非法的立创商品编号格式：{pcode!r}（应为形如 C123456 的编号）",
                    }
                )
                continue

            cand = await self.resolve_product_by_code(pcode, enrich_specs=False)
            if cand is None or cand.product_id is None:
                resolved_items.append(
                    {
                        "product_code": pcode,
                        "requested_qty": req_qty,
                        "aligned_qty": req_qty,
                        "error": f"未在立创商城检索到商品编号：{pcode}",
                    }
                )
                continue

            aligned_qty = align_order_qty(req_qty, cand.min_order_qty, cand.step_qty)
            if cand.stock <= 0:
                resolved_items.append(
                    {
                        "product_code": pcode,
                        "product_id": cand.product_id,
                        "brand_name": cand.brand_name,
                        "model": cand.model,
                        "requested_qty": req_qty,
                        "aligned_qty": aligned_qty,
                        "item_url": cand.item_url,
                        "error": f"商品 {pcode}（{cand.brand_name} {cand.model}）当前现货库存为 0",
                    }
                )
                continue

            if aligned_qty > cand.stock:
                resolved_items.append(
                    {
                        "product_code": pcode,
                        "product_id": cand.product_id,
                        "brand_name": cand.brand_name,
                        "model": cand.model,
                        "requested_qty": req_qty,
                        "aligned_qty": aligned_qty,
                        "item_url": cand.item_url,
                        "error": (
                            f"商品 {pcode} 对齐起订量后需 {aligned_qty} 颗，"
                            f"超出当前现货库存 {cand.stock} 颗"
                        ),
                    }
                )
                continue

            resolved_items.append(
                {
                    "product_code": cand.product_code,
                    "product_id": cand.product_id,
                    "brand_name": cand.brand_name,
                    "model": cand.model,
                    "requested_qty": req_qty,
                    "aligned_qty": aligned_qty,
                    "item_url": cand.item_url,
                }
            )

        raw_receipts = await executor.add_to_cart(resolved_items)
        statuses = {str(r.get("status") or "") for r in raw_receipts}
        if self._persist_login_checks:
            if "not_logged_in" in statuses:
                self.account_manager.record_login_check(resolved_id, status="not_logged_in")
            elif "needs_manual_verification" in statuses:
                self.account_manager.record_login_check(
                    resolved_id, status="needs_manual_verification"
                )
            elif any(r.get("status") == "added" and r.get("logged_in") for r in raw_receipts):
                self.account_manager.record_login_check(resolved_id, status="logged_in")

        return [{**receipt, "account": resolved_id} for receipt in raw_receipts]
