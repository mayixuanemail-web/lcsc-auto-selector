"""确定性凑单与优惠券精算引擎（避免 LLM 算术误差）。"""

from __future__ import annotations

import math
from collections import defaultdict
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from lcsc_mcp.models import (
    ComponentCandidate,
    MultiBrandPortfolioPlan,
    PriceTier,
    PurchasePlan,
)


def round_money(value: float | Decimal) -> float:
    """按立创商城人民币结算精度四舍五入至分（2 位小数）。"""
    d = value if isinstance(value, Decimal) else Decimal(str(value))
    return float(d.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def calc_subtotal(unit_price: float, qty: int) -> float:
    """精确计算单品行小计金额（元，保留 2 位小数）。"""
    raw = Decimal(str(unit_price)) * Decimal(qty)
    return round_money(raw)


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


def align_order_qty(qty: int, min_order_qty: int = 1, step_qty: int = 1) -> int:
    """将数量向上对齐到合法的最小起订量与加购递增步长。"""
    safe_min = max(1, min_order_qty)
    safe_step = max(1, step_qty)
    base = max(qty, safe_min)
    if safe_step <= 1:
        return base
    # 立创商城要求既 >= min_order_qty，又是 step_qty (theRatio) 的整数倍
    remainder = base % safe_step
    return base if remainder == 0 else base + (safe_step - remainder)


# 保留向后兼容内部别名
_align_qty = align_order_qty


def _find_candidate_qtys_for_threshold(
    candidate: ComponentCandidate,
    base_qty: int,
    threshold: float,
    max_search_qty: int,
) -> list[int]:
    """寻找满足满减门槛的所有潜在最优购买数量（含跨越阶梯降价拐点的候选数量）。"""
    start_qty = align_order_qty(base_qty, candidate.min_order_qty, candidate.step_qty)
    if start_qty > max_search_qty:
        return []
    if threshold <= 0:
        return [start_qty]

    sorted_tiers = sorted(candidate.price_tiers, key=lambda t: t.min_qty)
    candidate_starts = [start_qty]
    for tier in sorted_tiers:
        aligned_tier_start = align_order_qty(
            max(start_qty, tier.min_qty),
            candidate.min_order_qty,
            candidate.step_qty,
        )
        if aligned_tier_start <= max_search_qty and aligned_tier_start not in candidate_starts:
            candidate_starts.append(aligned_tier_start)

    low_price = min(t.unit_price for t in sorted_tiers)
    global_upper = min(
        max_search_qty,
        max(start_qty, math.ceil(threshold / low_price) + candidate.step_qty * 4),
    )

    valid_qtys: set[int] = set()
    for probe_start in candidate_starts:
        if probe_start > global_upper:
            continue
        est_unit = get_unit_price(sorted_tiers, probe_start)
        est_qty = align_order_qty(
            max(probe_start, math.ceil(threshold / est_unit)),
            candidate.min_order_qty,
            candidate.step_qty,
        )
        # 从估算值略微回退一步开始线性扫描，兼顾速度与精度
        scan_start = max(
            probe_start,
            align_order_qty(
                est_qty - candidate.step_qty * 2,
                candidate.min_order_qty,
                candidate.step_qty,
            ),
        )
        qty = scan_start
        while qty <= global_upper:
            unit_p = get_unit_price(sorted_tiers, qty)
            if calc_subtotal(unit_p, qty) >= threshold:
                valid_qtys.add(qty)
                break
            qty += candidate.step_qty

    return sorted(valid_qtys)


def calculate_best_plan_for_candidate(
    candidate: ComponentCandidate,
    desired_qty: int = 1,
    allow_quantity_bump: bool = True,
    max_bump_multiplier: float = 10.0,
    max_budget_overflow_ratio: float = 0.25,
    max_extra_spend: float = 8.0,
) -> PurchasePlan:
    """为单个候选元器件计算最优购买数量与用券方案。

    会同时对比：
    1. 不使用优惠券、按目标数量购买的基准方案；
    2. 使用每张可用样品券（必要时自动凑单至门槛，含跨阶梯拐点检测）后的券后总价与折合单价。
    所有可行方案按（折合单颗成本、券后实付总价、购买数量）确定性择优，结果与优惠券输入顺序无关。
    """
    base_qty = align_order_qty(desired_qty, candidate.min_order_qty, candidate.step_qty)
    base_unit = get_unit_price(candidate.price_tiers, base_qty)
    base_total = calc_subtotal(base_unit, base_qty)
    base_eff_unit = round(base_total / base_qty, 6)

    no_coupon_note = "无可用优惠券或不用券更划算"
    if candidate.stock > 0 and base_qty > candidate.stock:
        no_coupon_note = f"当前现货库存（{candidate.stock}）不足最小目标购买量（{base_qty}）"

    baseline_plan = PurchasePlan(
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
        effective_unit_price=base_eff_unit,
        no_coupon_qty=base_qty,
        no_coupon_total=base_total,
        no_coupon_unit_price=base_eff_unit,
        beats_no_coupon=False,
        item_url=candidate.item_url,
        specs=candidate.specs,
        note=no_coupon_note,
    )

    if candidate.is_coupon_unavailable or not candidate.available_coupons:
        return baseline_plan

    max_search_qty = (
        max(base_qty, math.ceil(base_qty * max_bump_multiplier), 2000)
        if allow_quantity_bump
        else base_qty
    )
    if candidate.stock > 0:
        max_search_qty = min(max_search_qty, candidate.stock)
        if max_search_qty < base_qty:
            return baseline_plan

    # 允许的最大实付总预算：按比例溢出或小额打样凑券容差（防止误把满500减30大额券推荐给10元打样需求）
    max_allowed_final = round_money(
        max(
            base_total * (1.0 + max_budget_overflow_ratio),
            base_total + max_extra_spend,
        )
    )

    feasible_coupon_plans: list[PurchasePlan] = []

    for coupon in candidate.available_coupons:
        if coupon.is_sold_out:
            continue
        if not coupon.applies_to_component(
            brand_id=candidate.brand_id,
            brand_name=candidate.brand_name,
            catalog_id=candidate.catalog_id,
            product_code=candidate.product_code,
            is_coupon_unavailable=candidate.is_coupon_unavailable,
        ):
            continue

        candidate_qtys = _find_candidate_qtys_for_threshold(
            candidate=candidate,
            base_qty=base_qty,
            threshold=coupon.threshold,
            max_search_qty=max_search_qty,
        )
        for qty in candidate_qtys:
            unit_price = get_unit_price(candidate.price_tiers, qty)
            subtotal = calc_subtotal(unit_price, qty)
            discount = round_money(min(coupon.discount, subtotal))
            final_total = round_money(max(0.0, subtotal - discount))
            eff_unit = round(final_total / qty, 6)

            is_strictly_cheaper_total = final_total < base_total
            is_worthwhile_bump = (
                qty > base_qty
                and eff_unit < base_eff_unit
                and final_total <= max_allowed_final
            )
            if not (is_strictly_cheaper_total or is_worthwhile_bump):
                continue

            tag_Part = f"[{coupon.restriction_tag}] " if coupon.restriction_tag else ""
            note = (
                f"使用 {tag_Part}{coupon.brand_name} 满{coupon.threshold:g}减{coupon.discount:g} 券"
                + (f"（凑单至 {qty} 颗）" if qty > base_qty else "")
            )
            feasible_coupon_plans.append(
                PurchasePlan(
                    product_code=candidate.product_code,
                    brand_name=candidate.brand_name,
                    model=candidate.model,
                    package=candidate.package,
                    recommended_qty=qty,
                    unit_price_before_coupon=unit_price,
                    subtotal_before_coupon=subtotal,
                    applied_coupon=coupon,
                    discount_amount=discount,
                    final_total=final_total,
                    effective_unit_price=eff_unit,
                    no_coupon_qty=base_qty,
                    no_coupon_total=base_total,
                    no_coupon_unit_price=base_eff_unit,
                    beats_no_coupon=True,
                    item_url=candidate.item_url,
                    specs=candidate.specs,
                    note=note,
                )
            )

    if not feasible_coupon_plans:
        return baseline_plan

    return min(
        feasible_coupon_plans,
        key=lambda p: (p.effective_unit_price, p.final_total, p.recommended_qty),
    )


def calculate_cross_sku_bundle_for_candidate(
    candidate: ComponentCandidate,
    filler_pool: list[ComponentCandidate],
    desired_qty: int = 1,
    max_budget_overflow_ratio: float = 0.25,
    max_extra_spend: float = 8.0,
) -> PurchasePlan | None:
    """计算“目标样品 SKU + 同品牌低价凑单品”跨 SKU 凑满品牌优惠券门槛的最优方案。

    典型场景：某蓝牙模块单价 ￥15.32~￥15.94，距同品牌满 16 减 15 样品券仅差 ￥0.06~￥0.68；
    单 SKU 翻倍凑 2 颗需实付 ￥15.64~￥16.88，而搭配同品牌 ￥1.75 的射频连接器/天线即可实付 ￥2.07~￥2.69。
    """
    if candidate.is_coupon_unavailable or not candidate.available_coupons or not candidate.price_tiers:
        return None

    base_qty = align_order_qty(desired_qty, candidate.min_order_qty, candidate.step_qty)
    if candidate.stock > 0 and base_qty > candidate.stock:
        return None

    base_unit = get_unit_price(candidate.price_tiers, base_qty)
    base_total = calc_subtotal(base_unit, base_qty)
    base_eff_unit = round(base_total / base_qty, 6)

    max_allowed_final = round_money(
        max(
            base_total * (1.0 + max_budget_overflow_ratio),
            base_total + max_extra_spend,
        )
    )

    best_bundle: PurchasePlan | None = None

    for coupon in candidate.available_coupons:
        if coupon.is_sold_out:
            continue
        if not coupon.applies_to_component(
            brand_id=candidate.brand_id,
            brand_name=candidate.brand_name,
            catalog_id=candidate.catalog_id,
            product_code=candidate.product_code,
            is_coupon_unavailable=candidate.is_coupon_unavailable,
        ):
            continue

        gap = round_money(coupon.threshold - base_total)
        if gap <= 0:
            continue

        for filler in filler_pool:
            if (
                filler.product_code == candidate.product_code
                or not filler.price_tiers
                or filler.is_coupon_unavailable
            ):
                continue
            if filler.stock > 0 and filler.stock < filler.min_order_qty:
                continue
            if not coupon.applies_to_component(
                brand_id=filler.brand_id,
                brand_name=filler.brand_name,
                catalog_id=filler.catalog_id,
                product_code=filler.product_code,
                is_coupon_unavailable=filler.is_coupon_unavailable,
            ):
                continue

            filler_max_qty = 2000
            if filler.stock > 0:
                filler_max_qty = min(filler_max_qty, filler.stock)
            if filler_max_qty < filler.min_order_qty:
                continue

            filler_qtys = _find_candidate_qtys_for_threshold(
                candidate=filler,
                base_qty=1,
                threshold=gap,
                max_search_qty=filler_max_qty,
            )
            for f_qty in filler_qtys:
                f_unit = get_unit_price(filler.price_tiers, f_qty)
                f_sub = calc_subtotal(f_unit, f_qty)
                bundle_sub = round_money(base_total + f_sub)
                if bundle_sub < coupon.threshold:
                    continue
                discount = round_money(min(coupon.discount, bundle_sub))
                final_total = round_money(max(0.0, bundle_sub - discount))
                # 跨 SKU 凑单必须严格省钱（总实付低于不凑券买 base_qty 的价格，且不超过预算上限）
                if final_total >= base_total or final_total > max_allowed_final:
                    continue

                # 保守核算：将全部券后实付归摊到目标样品上（即使搭配品按 0 元计，目标单价仍更低）
                eff_unit = round(final_total / base_qty, 6)
                tag_part = f"[{coupon.restriction_tag}] " if coupon.restriction_tag else ""
                filler_entry: dict[str, Any] = {
                    "product_code": filler.product_code,
                    "brand_name": filler.brand_name,
                    "model": filler.model,
                    "package": filler.package,
                    "catalog_name": filler.catalog_name,
                    "qty": f_qty,
                    "unit_price": f_unit,
                    "subtotal": f_sub,
                    "item_url": filler.item_url,
                }
                note = (
                    f"使用 {tag_part}{coupon.brand_name} 满{coupon.threshold:g}减{coupon.discount:g} 券"
                    f"（跨 SKU 搭配同品牌 {filler.product_code} {filler.model} × {f_qty} 凑单 ￥{f_sub:.2f}）"
                )
                plan = PurchasePlan(
                    product_code=candidate.product_code,
                    brand_name=candidate.brand_name,
                    model=candidate.model,
                    package=candidate.package,
                    recommended_qty=base_qty,
                    unit_price_before_coupon=base_unit,
                    subtotal_before_coupon=bundle_sub,
                    applied_coupon=coupon,
                    discount_amount=discount,
                    final_total=final_total,
                    effective_unit_price=eff_unit,
                    no_coupon_qty=base_qty,
                    no_coupon_total=base_total,
                    no_coupon_unit_price=base_eff_unit,
                    beats_no_coupon=True,
                    item_url=candidate.item_url,
                    specs=candidate.specs,
                    filler_items=[filler_entry],
                    note=note,
                )
                if best_bundle is None or (
                    plan.effective_unit_price,
                    plan.final_total,
                    f_sub,
                    filler.product_code,
                ) < (
                    best_bundle.effective_unit_price,
                    best_bundle.final_total,
                    float(best_bundle.filler_items[0]["subtotal"]),
                    str(best_bundle.filler_items[0]["product_code"]),
                ):
                    best_bundle = plan

    return best_bundle


def _pick_better_plan(single_plan: PurchasePlan, bundle_plan: PurchasePlan | None) -> PurchasePlan:
    """在单 SKU 凑单与同品牌跨 SKU 凑单方案之间按折合单价与实付总价确定性择优。"""
    if bundle_plan is None:
        return single_plan
    single_key = (
        single_plan.effective_unit_price,
        single_plan.final_total,
        len(single_plan.filler_items),
        single_plan.recommended_qty,
    )
    bundle_key = (
        bundle_plan.effective_unit_price,
        bundle_plan.final_total,
        len(bundle_plan.filler_items),
        bundle_plan.recommended_qty,
    )
    return bundle_plan if bundle_key < single_key else single_plan


def rank_multi_brand_plans(
    candidates: list[ComponentCandidate],
    desired_qty: int = 1,
    allow_quantity_bump: bool = True,
    max_budget_overflow_ratio: float = 0.25,
    max_extra_spend: float = 8.0,
    allow_cross_sku_bundle: bool = True,
    filler_candidates: list[ComponentCandidate] | None = None,
) -> list[PurchasePlan]:
    """对多个厂家的候选器件分别计算最优用券方案（支持同品牌跨 SKU 凑门槛），并按折合单颗成本升序排列。"""
    valid_candidates = [
        c for c in candidates if c.price_tiers and (c.stock == 0 or c.stock >= c.min_order_qty)
    ]
    filler_pool: list[ComponentCandidate] = []
    if allow_cross_sku_bundle:
        seen_fillers: set[str] = set()
        for fc in [*valid_candidates, *(filler_candidates or [])]:
            if fc.product_code not in seen_fillers and fc.price_tiers:
                seen_fillers.add(fc.product_code)
                filler_pool.append(fc)

    plans: list[PurchasePlan] = []
    for c in valid_candidates:
        single_plan = calculate_best_plan_for_candidate(
            candidate=c,
            desired_qty=desired_qty,
            allow_quantity_bump=allow_quantity_bump,
            max_budget_overflow_ratio=max_budget_overflow_ratio,
            max_extra_spend=max_extra_spend,
        )
        bundle_plan = (
            calculate_cross_sku_bundle_for_candidate(
                candidate=c,
                filler_pool=filler_pool,
                desired_qty=desired_qty,
                max_budget_overflow_ratio=max_budget_overflow_ratio,
                max_extra_spend=max_extra_spend,
            )
            if allow_cross_sku_bundle and filler_pool
            else None
        )
        plans.append(_pick_better_plan(single_plan, bundle_plan))

    # 计算所有候选中“纯无券最低单价”基准，标注假优惠（用券后单价仍高于无券低价型号的情况）
    if plans:
        lowest_no_coupon_plan = min(plans, key=lambda p: p.no_coupon_unit_price)
        min_raw_unit = lowest_no_coupon_plan.no_coupon_unit_price
        for p in plans:
            if (
                p.applied_coupon is not None
                and p.product_code != lowest_no_coupon_plan.product_code
                and p.effective_unit_price > min_raw_unit
            ):
                p.note += (
                    f"（提示：券后单价 ￥{p.effective_unit_price:.4f} 仍高于无券低价型号 "
                    f"{lowest_no_coupon_plan.product_code} 的 ￥{min_raw_unit:.4f}）"
                )

    return sorted(plans, key=lambda p: (p.effective_unit_price, p.final_total))


def _best_no_coupon_fill(
    candidates: list[ComponentCandidate],
    needed_qty: int,
    *,
    exclude_codes: set[str] | None = None,
) -> PurchasePlan | None:
    """计算无券直接买齐 >= needed_qty 颗的全局最低实付单品方案（支持跨阶梯降价更省总价的情况）。"""
    safe_need = max(1, needed_qty)
    excluded = exclude_codes or set()
    best_plan: PurchasePlan | None = None

    for c in candidates:
        if not c.price_tiers or c.product_code in excluded:
            continue
        base_q = align_order_qty(safe_need, c.min_order_qty, c.step_qty)
        probe_qtys = [base_q]
        for tier in c.price_tiers:
            if tier.min_qty > base_q:
                tq = align_order_qty(tier.min_qty, c.min_order_qty, c.step_qty)
                if tq not in probe_qtys:
                    probe_qtys.append(tq)

        base_total_for_c: float | None = None
        for q in sorted(probe_qtys):
            if c.stock > 0 and q > c.stock:
                continue
            u_p = get_unit_price(c.price_tiers, q)
            sub_p = calc_subtotal(u_p, q)
            if base_total_for_c is None:
                base_total_for_c = sub_p
            elif sub_p >= base_total_for_c:
                # 更高阶梯只有在总价严格更低时才值得额外多买
                continue

            eff = round(sub_p / q, 6)
            cand_plan = PurchasePlan(
                product_code=c.product_code,
                brand_name=c.brand_name,
                model=c.model,
                package=c.package,
                recommended_qty=q,
                unit_price_before_coupon=u_p,
                subtotal_before_coupon=sub_p,
                applied_coupon=None,
                discount_amount=0.0,
                final_total=sub_p,
                effective_unit_price=eff,
                no_coupon_qty=q,
                no_coupon_total=sub_p,
                no_coupon_unit_price=eff,
                beats_no_coupon=False,
                item_url=c.item_url,
                specs=c.specs,
                note=(
                    f"无券低价型号采购 {q} 颗"
                    + (f"（跨阶梯凑至 {q} 颗总价更省）" if q > base_q else "")
                ),
            )
            if best_plan is None or (
                cand_plan.final_total,
                cand_plan.effective_unit_price,
                cand_plan.recommended_qty,
                cand_plan.product_code,
            ) < (
                best_plan.final_total,
                best_plan.effective_unit_price,
                best_plan.recommended_qty,
                best_plan.product_code,
            ):
                best_plan = cand_plan

    return best_plan


def _pareto_prune_brand_plans(plans: list[PurchasePlan], max_keep: int = 6) -> list[PurchasePlan]:
    """在同一品牌内保留 (数量, 实付总价) 帕累托前沿，既保留极致低价少颗款也保留多颗凑券高性价比款。"""
    ordered = sorted(
        plans,
        key=lambda p: (
            p.final_total,
            -p.recommended_qty,
            p.effective_unit_price,
            len(p.filler_items),
            p.product_code,
        ),
    )
    frontier: list[PurchasePlan] = []
    max_qty_so_far = 0
    for p in ordered:
        # 因按 final_total 升序遍历，若已有方案花钱 <= 当前且颗数 >= 当前，则当前方案被严格支配
        if p.recommended_qty <= max_qty_so_far:
            continue
        frontier.append(p)
        max_qty_so_far = p.recommended_qty

    if len(frontier) > max_keep:
        frontier.sort(key=lambda p: (p.effective_unit_price, p.final_total, -p.recommended_qty))
        frontier = frontier[:max_keep]
    return frontier


def build_multi_brand_portfolio(
    candidates: list[ComponentCandidate],
    target_total_qty: int = 50,
    per_brand_desired_qty: int = 1,
    max_brands: int = 6,
    allow_quantity_bump: bool = True,
    max_budget_overflow_ratio: float = 0.25,
    max_extra_spend: float = 8.0,
    allow_cross_sku_bundle: bool = True,
    filler_candidates: list[ComponentCandidate] | None = None,
) -> MultiBrandPortfolioPlan:
    """构建跨厂家分单凑券全局最优组合清单（动态规划精算，保证绝不贵于无券直买基准）。

    核心原则：
    1. 每个有券品牌至多使用 1 张品牌样品券，但会在该品牌帕累托前沿内全局择优（而非仅看单品孤立单价）；
    2. 综合考虑无券补齐件的阶梯价断层（例如 10 颗降价拐点），对比“多厂家凑券 + 无券补齐”与
       “纯无券单品直买”的真实总实付金额，绝不输出比无券直买更贵的伪优惠组合；
    3. 自动支持同品牌跨 SKU 凑门槛搭配品，并将主商品与搭配品一并输出至 `cart_items`。
    """
    valid_candidates = [
        c for c in candidates if c.price_tiers and (c.stock == 0 or c.stock >= c.min_order_qty)
    ]
    if not valid_candidates:
        return MultiBrandPortfolioPlan(summary_note="未找到具有有效阶梯价的候选元器件")

    effective_target = max(1, target_total_qty)
    max_k = max(1, max_brands)

    ranked = rank_multi_brand_plans(
        candidates=valid_candidates,
        desired_qty=per_brand_desired_qty,
        allow_quantity_bump=allow_quantity_bump,
        max_budget_overflow_ratio=max_budget_overflow_ratio,
        max_extra_spend=max_extra_spend,
        allow_cross_sku_bundle=allow_cross_sku_bundle,
        filler_candidates=filler_candidates,
    )
    if not ranked:
        return MultiBrandPortfolioPlan(summary_note="未找到具有有效阶梯价的候选元器件")

    # 1. 计算同数量下纯无券单品直买的全局最优基准（含跨阶梯总价更低的情况）
    best_no_coupon_plan = _best_no_coupon_fill(valid_candidates, effective_target)
    best_single_raw: dict[str, Any] | None = None
    if best_no_coupon_plan is not None:
        best_single_raw = {
            "product_code": best_no_coupon_plan.product_code,
            "brand_name": best_no_coupon_plan.brand_name,
            "model": best_no_coupon_plan.model,
            "qty": best_no_coupon_plan.recommended_qty,
            "unit_price": best_no_coupon_plan.effective_unit_price,
            "total_pay": best_no_coupon_plan.final_total,
        }

    # 2. 按品牌聚合所有有效用券方案，并在每品牌内保留 (数量, 实付) 帕累托前沿
    brand_buckets: dict[str, list[PurchasePlan]] = defaultdict(list)
    for plan in ranked:
        if plan.applied_coupon is None:
            continue
        bkey = (
            plan.applied_coupon.brand_id
            if plan.applied_coupon.brand_id
            else plan.brand_name.strip().lower()
        )
        brand_buckets[bkey].append(plan)

    brand_frontiers: list[list[PurchasePlan]] = [
        _pareto_prune_brand_plans(plist, max_keep=6)
        for plist in brand_buckets.values()
        if plist
    ]
    brand_frontiers.sort(
        key=lambda flist: (
            min(p.effective_unit_price for p in flist),
            min(p.final_total for p in flist),
        )
    )
    # 限制参与组合搜索的头部有券品牌数以保证极速响应
    brand_frontiers = brand_frontiers[:16]

    # 3. 稀疏帕累托 DP：dp[used_brands][q_bucket] = (total_pay, actual_qty, plans, used_coupon_ids)
    #    其中 q_bucket = min(actual_qty, effective_target)
    StateType = tuple[float, int, list[PurchasePlan], frozenset[str]]
    dp: list[dict[int, StateType]] = [{} for _ in range(max_k + 1)]
    dp[0][0] = (0.0, 0, [], frozenset())

    def _is_better_state(cand_state: StateType, cur_state: StateType, q_bucket: int) -> bool:
        c_pay, c_qty, c_plans, _ = cand_state
        o_pay, o_qty, o_plans, _ = cur_state
        if q_bucket >= effective_target:
            c_unit = round(c_pay / max(1, c_qty), 6)
            o_unit = round(o_pay / max(1, o_qty), 6)
            return (c_pay, c_unit, len(c_plans), -c_qty) < (o_pay, o_unit, len(o_plans), -o_qty)
        return (c_pay, -c_qty, len(c_plans)) < (o_pay, -o_qty, len(o_plans))

    for frontier in brand_frontiers:
        # 倒序更新层数，保证每个品牌至多选 1 个方案
        for used in range(max_k - 1, -1, -1):
            if not dp[used]:
                continue
            existing_items = list(dp[used].items())
            for _, (cur_pay, cur_qty, cur_plans, cur_cpns) in existing_items:
                for plan in frontier:
                    cpn_key = (
                        plan.applied_coupon.coupon_uuid or plan.applied_coupon.coupon_id
                        if plan.applied_coupon
                        else ""
                    )
                    if cpn_key and cpn_key in cur_cpns:
                        continue
                    new_pay = round_money(cur_pay + plan.final_total)
                    new_qty = cur_qty + plan.recommended_qty
                    new_bucket = min(new_qty, effective_target)
                    new_cpns = cur_cpns | ({cpn_key} if cpn_key else frozenset())
                    new_state: StateType = (new_pay, new_qty, [*cur_plans, plan], new_cpns)
                    prev = dp[used + 1].get(new_bucket)
                    if prev is None or _is_better_state(new_state, prev, new_bucket):
                        dp[used + 1][new_bucket] = new_state

        # 每层剪枝掉被严格支配的半成品状态（q1 >= q2 且 pay1 <= pay2）
        for used in range(1, max_k + 1):
            layer = dp[used]
            if len(layer) <= 2:
                continue
            pruned: dict[int, StateType] = {}
            best_pay_for_higher_q = float("inf")
            for qb in sorted(layer.keys(), reverse=True):
                st = layer[qb]
                if st[0] < best_pay_for_higher_q:
                    pruned[qb] = st
                    best_pay_for_higher_q = st[0]
            dp[used] = pruned

    # 4. 汇总所有完整可行解（满足 >= effective_target，含纯无券直买与凑券+无券补齐），全局择优
    complete_solutions: list[tuple[float, int, list[PurchasePlan]]] = []
    partial_solutions: list[tuple[float, int, list[PurchasePlan]]] = []

    for used in range(max_k + 1):
        for qb, (cur_pay, cur_qty, cur_plans, _) in dp[used].items():
            if cur_qty >= effective_target and cur_plans:
                complete_solutions.append((cur_pay, cur_qty, cur_plans))
                continue

            rem_needed = effective_target - cur_qty
            if rem_needed > 0 and used < max_k:
                exclude_codes = {p.product_code for p in cur_plans}
                filler = _best_no_coupon_fill(
                    valid_candidates,
                    rem_needed,
                    exclude_codes=exclude_codes,
                )
                if filler is not None:
                    if cur_plans:
                        filler = filler.model_copy(
                            update={"note": f"无券低价型号补齐剩余数量 {filler.recommended_qty} 颗"}
                        )
                    tot_pay = round_money(cur_pay + filler.final_total)
                    tot_qty = cur_qty + filler.recommended_qty
                    complete_solutions.append((tot_pay, tot_qty, [*cur_plans, filler]))
                elif cur_plans:
                    partial_solutions.append((cur_pay, cur_qty, cur_plans))
            elif cur_plans:
                partial_solutions.append((cur_pay, cur_qty, cur_plans))

    if complete_solutions:
        _, acc_qty, selected = min(
            complete_solutions,
            key=lambda s: (
                s[0],
                round(s[0] / max(1, s[1]), 6),
                len(s[2]),
                -s[1],
            ),
        )
    elif partial_solutions:
        _, acc_qty, selected = min(
            partial_solutions,
            key=lambda s: (
                -s[1],
                s[0],
                len(s[2]),
            ),
        )
    else:
        selected = [ranked[0]]
        acc_qty = selected[0].recommended_qty

    total_before = round_money(sum(p.subtotal_before_coupon for p in selected))
    total_disc = round_money(sum(p.discount_amount for p in selected))
    total_pay = round_money(sum(p.final_total for p in selected))
    blended_unit = round(total_pay / acc_qty, 6) if acc_qty > 0 else 0.0

    coupon_ids_to_claim: list[str] = []
    for p in selected:
        if p.applied_coupon and not p.applied_coupon.is_claimed:
            cid = p.applied_coupon.coupon_uuid or p.applied_coupon.coupon_id
            if cid and cid not in coupon_ids_to_claim:
                coupon_ids_to_claim.append(cid)

    cart_items: list[dict[str, Any]] = []
    for p in selected:
        cart_items.append(
            {
                "product_code": p.product_code,
                "qty": p.recommended_qty,
                "brand_name": p.brand_name,
                "model": p.model,
            }
        )
        for fi in p.filler_items:
            cart_items.append(
                {
                    "product_code": fi["product_code"],
                    "qty": fi["qty"],
                    "brand_name": fi.get("brand_name", p.brand_name),
                    "model": fi.get("model", ""),
                    "is_coupon_filler": True,
                }
            )

    if total_disc > 0:
        summary = (
            f"跨 {len(selected)} 个厂家共凑单 {acc_qty} 颗，券前总额 ￥{total_before:.2f}，"
            f"共抵扣 ￥{total_disc:.2f}，券后实付 ￥{total_pay:.2f}（折合 ￥{blended_unit:.4f}/颗）。"
        )
    else:
        summary = (
            f"经精算对比，直接无券采购 {selected[0].brand_name} {selected[0].product_code} "
            f"共 {acc_qty} 颗总价最低：实付 ￥{total_pay:.2f}（折合 ￥{blended_unit:.4f}/颗）。"
        )

    if best_single_raw is not None and total_disc > 0:
        raw_total = float(best_single_raw["total_pay"])
        raw_u = float(best_single_raw["unit_price"])
        est_raw_cost = raw_total if acc_qty == int(best_single_raw["qty"]) else round_money(raw_u * acc_qty)
        saved_vs_raw = round_money(est_raw_cost - total_pay)
        if saved_vs_raw > 0:
            summary += (
                f" 相比直接购买全场最低价无券型号 {best_single_raw['product_code']} "
                f"（￥{raw_u:.4f}/颗，同数量约 ￥{est_raw_cost:.2f}），额外再省 ￥{saved_vs_raw:.2f}。"
            )

    return MultiBrandPortfolioPlan(
        selected_plans=selected,
        total_qty=acc_qty,
        total_before_coupon=total_before,
        total_discount=total_disc,
        total_final_pay=total_pay,
        blended_unit_price=blended_unit,
        coupon_ids_to_claim=coupon_ids_to_claim,
        cart_items=cart_items,
        best_no_coupon_baseline=best_single_raw,
        summary_note=summary,
    )
