"""凑单与样品券精算引擎单元测试。"""

from lcsc_mcp.models import ComponentCandidate, CouponInfo, PriceTier
from lcsc_mcp.optimizer import calculate_best_plan_for_candidate, rank_multi_brand_plans


def test_mosfet_sample_coupon_bump_to_threshold() -> None:
    """验证单颗 0.85 元的 MOS 管搭配满 16 减 15 样品券时，自动凑单至 19 颗（16.15 -> 实付 1.15 元）。"""
    coupon = CouponInfo(
        coupon_id="CPN_BRAND_A",
        brand_name="厂家A",
        title="厂家A 满16减15样品券",
        threshold=16.0,
        discount=15.0,
    )
    mosfet = ComponentCandidate(
        product_code="C100001",
        brand_name="厂家A",
        model="MOS60N30A",
        package="TO-252",
        stock=5000,
        min_order_qty=1,
        step_qty=1,
        price_tiers=[
            PriceTier(min_qty=1, unit_price=0.85),
            PriceTier(min_qty=100, unit_price=0.65),
        ],
        available_coupons=[coupon],
    )

    plan = calculate_best_plan_for_candidate(mosfet, desired_qty=10)
    assert plan.recommended_qty == 19
    assert plan.applied_coupon is not None
    assert plan.final_total == 1.15
    assert plan.effective_unit_price < 0.07


def test_rank_multi_brand_prefers_lower_effective_unit_price() -> None:
    """验证多厂家横评时，有样品券的厂家折合单颗成本低于无券厂家并排在前面。"""
    with_coupon = ComponentCandidate(
        product_code="C100001",
        brand_name="厂家A",
        model="MOS60N30A",
        package="PDFN5x6",
        stock=2000,
        price_tiers=[PriceTier(min_qty=1, unit_price=0.9)],
        available_coupons=[
            CouponInfo(
                coupon_id="CPN_A",
                brand_name="厂家A",
                threshold=16.0,
                discount=15.0,
            )
        ],
    )
    without_coupon = ComponentCandidate(
        product_code="C200002",
        brand_name="厂家B",
        model="MOS60N30B",
        package="PDFN5x6",
        stock=2000,
        price_tiers=[PriceTier(min_qty=1, unit_price=0.55)],
        available_coupons=[],
    )

    plans = rank_multi_brand_plans([without_coupon, with_coupon], desired_qty=10)
    assert plans[0].brand_name == "厂家A"
    assert plans[0].effective_unit_price < plans[1].effective_unit_price
