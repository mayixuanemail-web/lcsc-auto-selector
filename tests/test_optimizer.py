"""凑单与样品券精算引擎单元测试。"""

from lcsc_mcp.models import ComponentCandidate, CouponInfo, PriceTier
from lcsc_mcp.optimizer import (
    align_order_qty,
    build_multi_brand_portfolio,
    calculate_best_plan_for_candidate,
    calculate_cross_sku_bundle_for_candidate,
    rank_multi_brand_plans,
)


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
    assert plan.beats_no_coupon is True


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


def test_step_qty_alignment_and_large_coupon_budget_guard() -> None:
    """验证 5 颗步长对齐（20 颗凑满 16 元），且满 500 减 30 大额券不会误导小额打样需求爆预算。"""
    assert align_order_qty(1, min_order_qty=5, step_qty=5) == 5
    assert align_order_qty(17, min_order_qty=5, step_qty=5) == 20

    bulk_coupon = CouponInfo(
        coupon_id="CPN_500_30",
        brand_name="UMW(友台半导体)",
        threshold=500.0,
        discount=30.0,
    )
    sample_coupon = CouponInfo(
        coupon_id="CPN_16_15",
        brand_name="UMW(友台半导体)",
        threshold=16.0,
        discount=15.0,
    )

    # 情形 1：仅有满500减30大额券时，买 10 颗打样绝不应被强行凑到几百元
    only_bulk = ComponentCandidate(
        product_code="C369599",
        brand_name="UMW(友台半导体)",
        model="30N06",
        package="TO-252",
        stock=10000,
        min_order_qty=5,
        step_qty=5,
        price_tiers=[
            PriceTier(min_qty=5, unit_price=0.8453),
            PriceTier(min_qty=50, unit_price=0.6621),
            PriceTier(min_qty=500, unit_price=0.4903),
        ],
        available_coupons=[bulk_coupon],
    )
    plan_bulk = calculate_best_plan_for_candidate(only_bulk, desired_qty=10)
    assert plan_bulk.applied_coupon is None
    assert plan_bulk.recommended_qty == 10
    assert plan_bulk.final_total == 8.45

    # 情形 2：同时存在大额券与样品券时，无论券顺序如何都稳定选中满16减15且凑单到 20 颗（5 的倍数）
    cand_a = only_bulk.model_copy(update={"available_coupons": [bulk_coupon, sample_coupon]})
    cand_b = only_bulk.model_copy(update={"available_coupons": [sample_coupon, bulk_coupon]})
    plan_a = calculate_best_plan_for_candidate(cand_a, desired_qty=1)
    plan_b = calculate_best_plan_for_candidate(cand_b, desired_qty=1)
    assert plan_a.recommended_qty == 20
    assert plan_a.applied_coupon is not None
    assert plan_a.applied_coupon.coupon_id == "CPN_16_15"
    assert plan_a.final_total == 1.91
    assert plan_a == plan_b


def test_cross_tier_price_break_finds_cheaper_higher_tier() -> None:
    """验证跨越阶梯降价拐点时（50+ 单价大幅下降），能发现在更高阶梯凑满门槛反而实付更低的全局最优解。"""
    coupon = CouponInfo(
        coupon_id="CPN_35_30",
        brand_name="厂家C",
        threshold=35.0,
        discount=30.0,
    )
    cand = ComponentCandidate(
        product_code="C300003",
        brand_name="厂家C",
        model="MOS60N50",
        package="TO-252",
        stock=5000,
        min_order_qty=5,
        step_qty=5,
        price_tiers=[
            PriceTier(min_qty=5, unit_price=0.85),   # 45 颗 = 38.25 -> 实付 8.25 (0.1833/颗)
            PriceTier(min_qty=50, unit_price=0.65),  # 55 颗 = 35.75 -> 实付 5.75 (0.1045/颗)
        ],
        available_coupons=[coupon],
    )
    plan = calculate_best_plan_for_candidate(cand, desired_qty=5)
    assert plan.recommended_qty == 55
    assert plan.final_total == 5.75


def test_build_multi_brand_portfolio_deduplicates_brand_coupons() -> None:
    """验证跨厂家分单组合：同一品牌的多个型号仅占用 1 张品牌样品券，跨多品牌凑齐目标总颗数。"""
    cpn_w = CouponInfo(
        coupon_id="67577",
        coupon_uuid="UUID_WINSOK",
        brand_id="941",
        brand_name="WINSOK(微硕)",
        threshold=21.0,
        discount=20.0,
    )
    cpn_g = CouponInfo(
        coupon_id="67468",
        coupon_uuid="UUID_GOODWORK",
        brand_id="12245",
        brand_name="GOODWORK(固得沃克)",
        threshold=16.0,
        discount=15.0,
    )
    candidates = [
        ComponentCandidate(
            product_code="C54820776",
            brand_id="941",
            brand_name="WINSOK(微硕)",
            model="WSF30N06",
            package="TO-252",
            stock=2000,
            min_order_qty=5,
            step_qty=5,
            price_tiers=[PriceTier(min_qty=5, unit_price=0.70)],
            available_coupons=[cpn_w],
        ),
        ComponentCandidate(
            product_code="C54820777",
            brand_id="941",
            brand_name="WINSOK(微硕)",
            model="WSF40N06",
            package="TO-252",
            stock=2000,
            min_order_qty=5,
            step_qty=5,
            price_tiers=[PriceTier(min_qty=5, unit_price=0.75)],
            available_coupons=[cpn_w],
        ),
        ComponentCandidate(
            product_code="C5807887",
            brand_id="12245",
            brand_name="GOODWORK(固得沃克)",
            model="30N06",
            package="TO-252",
            stock=5000,
            min_order_qty=5,
            step_qty=5,
            price_tiers=[PriceTier(min_qty=5, unit_price=0.65)],
            available_coupons=[cpn_g],
        ),
        ComponentCandidate(
            product_code="C55034744",
            brand_id="99999",
            brand_name="Hangyu(航昱微)",
            model="30N06-RAW",
            package="TO-252",
            stock=10000,
            min_order_qty=5,
            step_qty=5,
            price_tiers=[PriceTier(min_qty=5, unit_price=0.28)],
            available_coupons=[],
        ),
    ]

    portfolio = build_multi_brand_portfolio(candidates, target_total_qty=50, max_brands=4)
    selected_codes = [p.product_code for p in portfolio.selected_plans]
    # 微硕只入选 1 款最优型号（30 颗 * 0.70 = 21.0 -> 实付 1.0），固得沃克入选 1 款（25 颗 * 0.65 = 16.25 -> 实付 1.25）
    assert "C54820776" in selected_codes
    assert "C54820777" not in selected_codes
    assert "C5807887" in selected_codes
    assert portfolio.total_qty == 55
    assert portfolio.total_final_pay == 2.25
    assert set(portfolio.coupon_ids_to_claim) == {"UUID_WINSOK", "UUID_GOODWORK"}
    assert len(portfolio.cart_items) == 2


def test_multi_brand_portfolio_dp_beats_tier_cliff_and_never_exceeds_no_coupon() -> None:
    """回归测试：WiFi/蓝牙模块 10 颗采购存在无券 10+ 阶梯降价断层时，DP 应选出全局更省方案且绝不贵于无券直买。"""
    cpn_vollgo = CouponInfo(
        coupon_id="67656",
        coupon_uuid="UUID_VOLLGO",
        brand_id="12356",
        brand_name="Vollgo(沃进)",
        threshold=16.0,
        discount=15.0,
    )
    cpn_cansec = CouponInfo(
        coupon_id="67616",
        coupon_uuid="UUID_CANSEC",
        brand_id="25059",
        brand_name="Cansec Wireless(加安电子)",
        threshold=21.0,
        discount=20.0,
    )

    vg_ms = ComponentCandidate(
        product_code="C48818398",
        brand_id="12356",
        brand_name="Vollgo(沃进)",
        model="VG6328A-MS",
        stock=950,
        price_tiers=[PriceTier(min_qty=1, unit_price=8.34)],  # 2颗 -> 1.68 (0.84/颗)
        available_coupons=[cpn_vollgo],
    )
    vg_pro = ComponentCandidate(
        product_code="C53263476",
        brand_id="12356",
        brand_name="Vollgo(沃进)",
        model="VG6328A-Pro",
        stock=1469,
        price_tiers=[PriceTier(min_qty=1, unit_price=5.86)],  # 3颗 -> 2.58 (0.86/颗)
        available_coupons=[cpn_vollgo],
    )
    cansec = ComponentCandidate(
        product_code="C52177898",
        brand_id="25059",
        brand_name="Cansec Wireless(加安电子)",
        model="AN2340SA-B",
        stock=39,
        price_tiers=[PriceTier(min_qty=1, unit_price=24.39)],  # 1颗 -> 4.39 (4.39/颗)
        available_coupons=[cpn_cansec],
    )
    hlk = ComponentCandidate(
        product_code="C7465230",
        brand_id="13000",
        brand_name="HI-LINK(海凌科)",
        model="HLK-B25",
        stock=1578,
        price_tiers=[
            PriceTier(min_qty=1, unit_price=5.28),
            PriceTier(min_qty=10, unit_price=4.28),  # 10颗直买 = 42.80
        ],
        available_coupons=[],
    )

    # 情形 1：完整候选下应自动选中 3颗 VG6328A-Pro (2.58) + 1颗 AN2340SA-B (4.39) + 6颗 HLK-B25 (31.68) = 38.65
    portfolio = build_multi_brand_portfolio(
        [vg_ms, vg_pro, cansec, hlk],
        target_total_qty=10,
        per_brand_desired_qty=1,
        max_brands=6,
    )
    assert portfolio.total_qty == 10
    assert portfolio.total_final_pay == 38.65
    assert portfolio.total_final_pay < 42.80
    assert {p.product_code for p in portfolio.selected_plans} == {"C53263476", "C52177898", "C7465230"}

    # 情形 2：仅有 2颗 VG6328A-MS (1.68) + 8颗 HLK-B25 (42.24) = 43.92 > 10颗直买 42.80 时，必须回退无券直买 42.80
    fallback_portfolio = build_multi_brand_portfolio(
        [vg_ms, hlk],
        target_total_qty=10,
        per_brand_desired_qty=1,
        max_brands=6,
    )
    assert fallback_portfolio.total_qty == 10
    assert fallback_portfolio.total_final_pay == 42.80
    assert fallback_portfolio.total_discount == 0.0
    assert fallback_portfolio.selected_plans[0].product_code == "C7465230"


def test_cross_sku_same_brand_filler_bundle_beats_single_sku_bump() -> None:
    """回归测试：单价 ￥15.32 模块距满 16 减 15 仅差 ￥0.68 时，跨 SKU 搭配同品牌连接器实付 ￥2.07 远优于单 SKU 凑 2 颗（￥15.64）。"""
    cpn_dl = CouponInfo(
        coupon_id="67625",
        coupon_uuid="UUID_DREAMLNK",
        brand_id="11933",
        brand_name="DreamLNK(骏晔科技)",
        threshold=16.0,
        discount=15.0,
    )
    ble_mod = ComponentCandidate(
        product_code="C54946282",
        brand_id="11933",
        brand_name="DreamLNK(骏晔科技)",
        model="DL-OW3621-T",
        catalog_id=11225,
        catalog_name="蓝牙模块",
        stock=27,
        price_tiers=[PriceTier(min_qty=1, unit_price=15.32)],
        available_coupons=[cpn_dl],
    )
    ipex_conn = ComponentCandidate(
        product_code="C46641946",
        brand_id="11933",
        brand_name="DreamLNK(骏晔科技)",
        model="DL-IPEX-4",
        catalog_id=11072,
        catalog_name="RF射频同轴连接器",
        stock=8180,
        min_order_qty=5,
        step_qty=5,
        price_tiers=[PriceTier(min_qty=5, unit_price=0.3497)],  # 5个 = 1.75
        available_coupons=[cpn_dl],
    )

    single = calculate_best_plan_for_candidate(ble_mod, desired_qty=1)
    assert single.recommended_qty == 2
    assert single.final_total == 15.64

    bundle = calculate_cross_sku_bundle_for_candidate(ble_mod, [ipex_conn], desired_qty=1)
    assert bundle is not None
    assert bundle.recommended_qty == 1
    assert bundle.final_total == 2.07
    assert bundle.effective_unit_price == 2.07
    assert len(bundle.filler_items) == 1
    assert bundle.filler_items[0]["product_code"] == "C46641946"
    assert bundle.filler_items[0]["qty"] == 5

    # 验证 build_multi_brand_portfolio 也会自动携带跨 SKU 搭配品到 cart_items
    portfolio = build_multi_brand_portfolio(
        [ble_mod],
        target_total_qty=1,
        per_brand_desired_qty=1,
        filler_candidates=[ipex_conn],
    )
    assert portfolio.total_final_pay == 2.07
    assert [i["product_code"] for i in portfolio.cart_items] == ["C54946282", "C46641946"]
    assert portfolio.cart_items[1]["is_coupon_filler"] is True
