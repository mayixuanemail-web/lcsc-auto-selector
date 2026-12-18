"""确定性凑单与优惠券精算引擎（避免 LLM 算术误差）。"""

from __future__ import annotations

import math

from lcsc_mcp.models import ComponentCandidate, CouponInfo, PriceTier, PurchasePlan


def get_unit_price(price_tiers: list[PriceTier], qty: int) -> float:
    """根据购买数量匹配对应的阶梯单价。"""
    if not price_tiers:
        raise ValueError("price_tiers 不能为空")
    sorted_tiers = sorted(price_tiers, key=lambda t: t.min_qty)
    matched = sorted_tiers[0].unit_price
    for tier in sorted_tiers:
        if qty >= tier.min_qty:
            matched = tier.unit_price
        else:
            break
    return matched


def _align_qty(qty: int, min_order_qty: int, step_qty: int) -> int:
    """将数量向上对齐到合法的起订量与加购步长。"""
    base = max(qty, min_order_qty)
    if step_qty <= 1:
        return base
    remainder = (base - min_order_qty) % step_qty
    return base if remainder == 0 else base + (step_qty - remainder)


def _find_min_qty_for_threshold(
    candidate: ComponentCandidate,
    base_qty: int,
    threshold: float,
    max_search_qty: int,
) -> int | None:
    """寻找满足满减门槛的最小合法购买数量。"""
    if threshold <= 0:
        return _align_qty(base_qty, candidate.min_order_qty, candidate.step_qty)

    # 先基于起始阶梯价估算大致数量，再逐级检查避免阶梯降价导致刚好不够门槛
    start_qty = _align_qty(base_qty, candidate.min_order_qty, candidate.step_qty)
    if start_qty * get_unit_price(candidate.price_tiers, start_qty) >= threshold:
        return start_qty

    low_price = min(t.unit_price for t in candidate.price_tiers)
    upper_bound = min(
        max_search_qty,
        max(start_qty, math.ceil(threshold / low_price) + candidate.step_qty * 2),
    )

    qty = start_qty
    while qty <= upper_bound:
        if qty * get_unit_price(candidate.price_tiers, qty) >= threshold:
            return qty
        qty += candidate.step_qty
    return None


def calculate_best_plan_for_candidate(
    candidate: ComponentCandidate,
    desired_qty: int = 1,
    allow_quantity_bump: bool = True,
    max_bump_multiplier: float = 10.0,
) -> PurchasePlan:
    """为单个候选元器件计算最优购买数量与用券方案。

    会同时对比：
    1. 不使用优惠券、按目标数量购买的基准方案；
    2. 使用每张可用样品券（必要时自动凑单至门槛）后的券后总价与折合单价。
    """
    base_qty = _align_qty(desired_qty, candidate.min_order_qty, candidate.step_qty)
    base_unit = get_unit_price(candidate.price_tiers, base_qty)
    base_total = round(base_qty * base_unit, 4)

    best_plan = PurchasePlan(
        product_code=candidate.product_code,
        brand_name=candidate.brand_name,
        model=candidate.model,
        package=candidate.package,
        recommended_qty=base_qty,
        unit_price_before_coupon=base_unit,
        subtotal_before_coupon=base_total,
        applied_coupon=None,
        discount_amount=0.0,
        final_total=base_total,
        effective_unit_price=round(base_total / base_qty, 6),
        note="无可用优惠券或不用券更划算",
    )

    max_search_qty = (
        max(base_qty, int(math.ceil(base_qty * max_bump_multiplier)), 500)
        if allow_quantity_bump
        else base_qty
    )
    if candidate.stock > 0:
        max_search_qty = min(max_search_qty, candidate.stock)

    for coupon in candidate.available_coupons:
        qty = _find_min_qty_for_threshold(
            candidate=candidate,
            base_qty=base_qty,
            threshold=coupon.threshold,
            max_search_qty=max_search_qty,
        )
        if qty is None:
            continue

        unit_price = get_unit_price(candidate.price_tiers, qty)
        subtotal = round(qty * unit_price, 4)
        discount = min(coupon.discount, subtotal)
        final_total = round(max(0.0, subtotal - discount), 4)
        eff_unit = round(final_total / qty, 6)

        # 优先比较折合单颗实付成本；若单颗成本更低且总价未明显高于无券基准，则采纳
        is_better = (
            final_total < best_plan.final_total
            or (
                eff_unit < best_plan.effective_unit_price
                and qty > base_qty
                and final_total <= max(base_total * 1.25, coupon.threshold - coupon.discount + 5.0)
            )
        )
        if is_better:
            note = (
                f"使用 {coupon.brand_name} 满{coupon.threshold:g}减{coupon.discount:g} 券"
                + (f"（凑单至 {qty} 颗）" if qty > base_qty else "")
            )
            best_plan = PurchasePlan(
                product_code=candidate.product_code,
                brand_name=candidate.brand_name,
                model=candidate.model,
                package=candidate.package,
                recommended_qty=qty,
                unit_price_before_coupon=unit_price,
                subtotal_before_coupon=subtotal,
                applied_coupon=coupon,
                discount_amount=round(discount, 4),
                final_total=final_total,
                effective_unit_price=eff_unit,
                note=note,
            )

    return best_plan


def rank_multi_brand_plans(
    candidates: list[ComponentCandidate],
    desired_qty: int = 1,
    allow_quantity_bump: bool = True,
) -> list[PurchasePlan]:
    """对多个厂家的候选器件分别计算最优用券方案，并按折合单颗成本升序排列。"""
    plans = [
        calculate_best_plan_for_candidate(
            candidate=c,
            desired_qty=desired_qty,
            allow_quantity_bump=allow_quantity_bump,
        )
        for c in candidates
        if c.price_tiers
    ]
    return sorted(plans, key=lambda p: (p.effective_unit_price, p.final_total))
