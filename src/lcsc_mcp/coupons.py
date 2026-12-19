"""立创商城公开优惠券解析、过滤与品牌映射索引模块。"""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from lcsc_mcp.models import CouponInfo, normalize_brand_tokens

COUPON_CENTER_API_URL = "https://activity.szlcsc.com/activity/coupon"


def parse_raw_coupon(raw: dict[str, Any], section_key: str = "") -> CouponInfo | None:
    """将立创领券中心接口的单条原始 JSON 转换为 CouponInfo；非商品满减券返回 None。"""
    coupon_type = str(raw.get("couponType") or "")
    if coupon_type != "product":
        return None

    order_type = str(raw.get("orderType") or "")
    if order_type == "dos_order" or raw.get("isDosCoupon"):
        return None

    amount = float(raw.get("couponAmount") or 0.0)
    if amount <= 0:
        return None

    threshold = float(raw.get("minOrderMoney") or 0.0)
    coupon_id = str(raw.get("couponId") or "").strip()
    coupon_uuid = str(raw.get("uuid") or "").strip()
    if not coupon_id and not coupon_uuid:
        return None

    brand_ids = str(raw.get("brandIds") or "").strip()
    brand_names = str(raw.get("brandNames") or "").strip()
    coupon_name = str(raw.get("couponName") or "").strip()
    customer_type = str(raw.get("customerType") or "all").strip()
    use_channel = str(raw.get("useChannel") or "all").strip()
    catalog_ids = str(raw.get("catalogIds") or "").strip()
    limit_catalog_ids = str(raw.get("limitCatalogIds") or "").strip()

    # 识别新人/首单/身份限制标签
    tags: list[str] = []
    is_mall_new = (
        "商城新人" in coupon_name
        or "新客" in coupon_name
        or customer_type in ("new", "panel_new")
        or bool(raw.get("mroNewUser"))
        or bool(raw.get("bomFirstOrder"))
    )
    is_brand_new = "品牌新人" in coupon_name or bool(raw.get("brandFirstOrder"))
    is_any_new = is_mall_new or is_brand_new or ("新人" in coupon_name)

    if is_mall_new:
        tags.append("商城新人")
    elif is_brand_new:
        tags.append("品牌新人")
    elif is_any_new:
        tags.append("新人专享")

    if customer_type == "student_auth" or "学生认证" in coupon_name:
        tags.append("学生认证")
    if customer_type == "plus" or section_key == "plus" or "PLUS" in coupon_name.upper():
        tags.append("PLUS专享")
    if use_channel == "app":
        tags.append("仅移动端")
    if catalog_ids and catalog_ids not in ("-1", "-2"):
        tags.append("指定类目")

    is_sold_out = bool(raw.get("isDone")) or bool(raw.get("isInvalid"))
    receive_count = max(0, int(raw.get("receiveCustomerNum") or 0))
    total_num = raw.get("totalCouponNum")
    remaining_ratio: float | None = None
    if is_sold_out:
        remaining_ratio = 0.0
    elif isinstance(total_num, (int, float)) and total_num > 0:
        remaining_ratio = round(max(0.0, min(1.0, (total_num - receive_count) / total_num)), 4)

    return CouponInfo(
        coupon_id=coupon_id or coupon_uuid,
        coupon_uuid=coupon_uuid,
        brand_id=brand_ids,
        brand_name=brand_names or str(raw.get("couponTypeName") or "全品类"),
        title=coupon_name,
        activity_name=str(raw.get("couponActivityName") or ""),
        threshold=threshold,
        discount=amount,
        customer_type=customer_type,
        use_channel=use_channel,
        restriction_tag="/".join(tags),
        catalog_ids=catalog_ids,
        limit_catalog_ids=limit_catalog_ids,
        applicable_product_codes=str(raw.get("productCode") or "").strip(),
        limit_product_codes=str(raw.get("limitProductCodes") or "").strip(),
        is_new_user_only=is_any_new,
        is_claimed=bool(raw.get("isReceive")),
        is_sold_out=is_sold_out,
        receive_count=receive_count,
        remaining_ratio=remaining_ratio,
        valid_until=str(raw.get("couponValidEndTime") or ""),
        target_url=str(raw.get("targetUrl") or ""),
    )


def parse_and_filter_coupons(
    api_payload: dict[str, Any],
    *,
    brand_keyword: str | None = None,
    exclude_new_user: bool = True,
    exclude_plus_and_student: bool = True,
    brand_only: bool = True,
    exclude_mro_only: bool = True,
    include_sold_out: bool = False,
    min_discount_rate: float = 0.0,
    max_net_pay: float | None = None,
) -> list[CouponInfo]:
    """从领券中心完整响应中提取、去重、过滤并按优惠力度排序的品牌样品券列表。"""
    result = api_payload.get("result") or {}
    section_map = (
        result.get("couponModelVOListMap")
        or result.get("CouponModelVOListMap")
        or {}
    )
    if not isinstance(section_map, dict):
        return []

    seen_keys: set[str] = set()
    coupons: list[CouponInfo] = []
    kw = (brand_keyword or "").strip().lower()

    for sec_key, raw_list in section_map.items():
        if not isinstance(raw_list, list):
            continue
        for raw in raw_list:
            if not isinstance(raw, dict):
                continue
            parsed = parse_raw_coupon(raw, section_key=str(sec_key))
            if parsed is None:
                continue

            dedup_key = parsed.coupon_uuid or parsed.coupon_id
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)

            if brand_only and not parsed.brand_id:
                continue
            if exclude_mro_only and parsed.catalog_ids == "-1":
                continue
            if not include_sold_out and parsed.is_sold_out:
                continue
            if exclude_new_user and parsed.is_new_user_only:
                continue
            if exclude_plus_and_student and (
                parsed.customer_type in ("plus", "student_auth")
                or "PLUS专享" in parsed.restriction_tag
                or "学生认证" in parsed.restriction_tag
            ):
                continue
            if min_discount_rate > 0 and parsed.discount_rate < min_discount_rate:
                continue
            if max_net_pay is not None and parsed.min_net_pay > max_net_pay:
                continue

            if kw:
                haystack = f"{parsed.brand_name} {parsed.title} {parsed.brand_id}".lower()
                brand_tokens = normalize_brand_tokens(parsed.brand_name)
                if kw not in haystack and kw not in brand_tokens:
                    continue

            coupons.append(parsed)

    # 排序优先级：折扣率高（如 16-15=93.75%、21-20=95.24%）-> 最低实付低 -> 抵扣面额大 -> 领取热度高
    coupons.sort(
        key=lambda c: (
            -c.discount_rate,
            c.min_net_pay,
            -c.discount,
            -c.receive_count,
        )
    )
    return coupons


class BrandCouponIndex:
    """品牌 ID / 品牌名称到可用优惠券列表的快速查找索引。"""

    def __init__(self, coupons: list[CouponInfo]) -> None:
        self.all_coupons = coupons
        self.by_brand_id: dict[str, list[CouponInfo]] = defaultdict(list)
        self.by_brand_token: dict[str, list[CouponInfo]] = defaultdict(list)
        self.by_id_or_uuid: dict[str, CouponInfo] = {}

        for c in coupons:
            if c.coupon_id:
                self.by_id_or_uuid[c.coupon_id] = c
            if c.coupon_uuid:
                self.by_id_or_uuid[c.coupon_uuid.upper()] = c
                self.by_id_or_uuid[c.coupon_uuid] = c
            for bid in c.brand_id.split(","):
                bid = bid.strip()
                if bid:
                    self.by_brand_id[bid].append(c)
            for tok in normalize_brand_tokens(c.brand_name):
                self.by_brand_token[tok].append(c)

    def match_for_product(
        self,
        *,
        brand_id: str | int | None,
        brand_name: str,
        catalog_id: int | None = None,
        product_code: str = "",
        is_mro: bool = False,
        is_coupon_unavailable: bool = False,
    ) -> list[CouponInfo]:
        """查找适用于某个具体元器件 SKU 的全部品牌优惠券。"""
        if is_coupon_unavailable:
            return []

        bid = str(brand_id).strip() if brand_id not in (None, "") else ""
        candidates: list[CouponInfo] = []
        seen: set[str] = set()

        if bid and bid in self.by_brand_id:
            for c in self.by_brand_id[bid]:
                key = c.coupon_uuid or c.coupon_id
                if key not in seen:
                    seen.add(key)
                    candidates.append(c)
        else:
            for tok in normalize_brand_tokens(brand_name):
                for c in self.by_brand_token.get(tok, ()):
                    key = c.coupon_uuid or c.coupon_id
                    if key not in seen:
                        seen.add(key)
                        candidates.append(c)

        return [
            c
            for c in candidates
            if c.applies_to_component(
                brand_id=bid,
                brand_name=brand_name,
                catalog_id=catalog_id,
                product_code=product_code,
                is_mro=is_mro,
                is_coupon_unavailable=is_coupon_unavailable,
            )
        ]

    def best_coupon_for_brand_in_catalog(
        self,
        brand_id: str | int | None,
        catalog_id: int | None,
        *,
        max_sample_net_pay: float | None = 15.0,
    ) -> CouponInfo | None:
        """返回指定品牌在目标分类下实际可用的最优优惠券（严格校验分类限制）。"""
        bid = str(brand_id).strip() if brand_id not in (None, "") else ""
        if not bid or bid not in self.by_brand_id:
            return None
        applicable = [
            c
            for c in self.by_brand_id[bid]
            if c.applies_to_component(brand_id=bid, catalog_id=catalog_id)
            and (max_sample_net_pay is None or c.min_net_pay <= max_sample_net_pay)
        ]
        if not applicable:
            return None
        return max(applicable, key=lambda c: (c.discount_rate, -c.min_net_pay, c.discount))

    def eligible_brand_ids_for_catalog(
        self,
        catalog_id: int | None,
        *,
        max_sample_net_pay: float | None = 15.0,
    ) -> list[str]:
        """获取在指定分类下拥有高性价比样品券的品牌 ID 列表（按最优折扣排序）。"""
        scored: list[tuple[float, float, str]] = []
        for bid in self.by_brand_id:
            best = self.best_coupon_for_brand_in_catalog(
                bid,
                catalog_id,
                max_sample_net_pay=max_sample_net_pay,
            )
            if best is None:
                continue
            scored.append((-best.discount_rate, best.min_net_pay, bid))

        scored.sort()
        return [bid for _, _, bid in scored]

    def resolve_identifier(self, identifier: str) -> list[CouponInfo]:
        """将用户/LLM 传入的 coupon_id、coupon_uuid、brand_id 或品牌名解析为 CouponInfo。"""
        ident = (identifier or "").strip()
        if not ident:
            return []
        if ident in self.by_id_or_uuid:
            return [self.by_id_or_uuid[ident]]
        if ident.upper() in self.by_id_or_uuid:
            return [self.by_id_or_uuid[ident.upper()]]
        if ident in self.by_brand_id:
            return list(self.by_brand_id[ident])

        lower_ident = ident.lower()
        if lower_ident in self.by_brand_token:
            return list(self.by_brand_token[lower_ident])

        # 子串模糊匹配品牌名或券标题
        matched = [
            c
            for c in self.all_coupons
            if lower_ident in c.brand_name.lower() or lower_ident in c.title.lower()
        ]
        return matched
