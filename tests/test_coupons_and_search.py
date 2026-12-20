"""优惠券过滤索引、封装展开、参数范围构建与商品阶梯价解析单元测试。"""

from lcsc_mcp.coupons import BrandCouponIndex, parse_and_filter_coupons
from lcsc_mcp.models import ComponentCandidate, CouponInfo
from lcsc_mcp.search import (
    build_param_expression,
    estimate_package_footprint_mm2,
    expand_excluded_package_standards,
    expand_package_standards,
    extract_product_codes,
    matches_excluded_packages,
    parse_component_record,
    rank_search_catalogs,
    resolve_priority_catalog_hint,
)


def _sample_coupon_api_payload() -> dict:
    return {
        "code": 200,
        "result": {
            "couponModelVOListMap": {
                "1": [
                    {
                        "couponId": 67718,
                        "uuid": "UUID_FREIGHT",
                        "couponName": "9.9自营免邮券",
                        "couponAmount": 9.0,
                        "minOrderMoney": 9.9,
                        "couponType": "freight",
                        "customerType": "all",
                    }
                ],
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
                        "totalCouponNum": 4000,
                        "receiveCustomerNum": 1000,
                        "isDone": False,
                    },
                    {
                        "couponId": 67577,
                        "uuid": "UUID_WINSOK_20",
                        "couponName": "20元微硕品牌指定类目商品券",
                        "couponAmount": 20.0,
                        "minOrderMoney": 21.0,
                        "brandIds": "941",
                        "brandNames": "WINSOK(微硕)",
                        "catalogIds": "326,381,526",
                        "couponType": "product",
                        "customerType": "all",
                        "isDone": False,
                    },
                    {
                        "couponId": 67424,
                        "uuid": "UUID_FUSE_ONLY",
                        "couponName": "20元佰宏品牌指定类目商品券",
                        "couponAmount": 20.0,
                        "minOrderMoney": 21.0,
                        "brandIds": "12424",
                        "brandNames": "BHFUSE(佰宏)",
                        "catalogIds": "396,399",
                        "couponType": "product",
                        "customerType": "all",
                        "isDone": False,
                    },
                    {
                        "couponId": 67709,
                        "uuid": "UUID_NEW_BRAND",
                        "couponName": "<品牌新人>20元宏嘉诚品牌商品券",
                        "couponAmount": 20.0,
                        "minOrderMoney": 21.0,
                        "brandIds": "15352",
                        "brandNames": "R+O(宏嘉诚)",
                        "couponType": "product",
                        "customerType": "all",
                    },
                    {
                        "couponId": 67221,
                        "uuid": "UUID_STUDENT",
                        "couponName": "学生认证 | 10元友台半导体品牌商品券",
                        "couponAmount": 10.0,
                        "minOrderMoney": 11.0,
                        "brandIds": "11853",
                        "brandNames": "UMW(友台半导体)",
                        "couponType": "product",
                        "customerType": "student_auth",
                    },
                ],
            }
        },
    }


def test_parse_and_filter_coupons_and_catalog_matching() -> None:
    payload = _sample_coupon_api_payload()
    coupons = parse_and_filter_coupons(payload, exclude_new_user=True)
    ids = [c.coupon_id for c in coupons]
    # 运费券、品牌新人券、学生认证券均应被默认排除；21-20 折扣率高于 16-15 排在前面
    assert ids == ["67577", "67424", "67570"]

    umw_only = parse_and_filter_coupons(payload, brand_keyword="友台")
    assert len(umw_only) == 1
    assert umw_only[0].coupon_uuid == "UUID_UMW_15"
    assert umw_only[0].remaining_ratio == 0.75

    idx = BrandCouponIndex(coupons)
    # WINSOK 指定类目包含 381 (MOSFET)，应命中
    m_winsok = idx.match_for_product(brand_id="941", brand_name="WINSOK(微硕)", catalog_id=381)
    assert len(m_winsok) == 1
    # BHFUSE 指定类目为保险丝 396/399，对 381 (MOSFET) 不应误匹配
    m_fuse_on_mos = idx.match_for_product(brand_id="12424", brand_name="BHFUSE(佰宏)", catalog_id=381)
    assert m_fuse_on_mos == []


def test_expand_package_standards_handles_dfn5x6_and_sot23() -> None:
    group_standards = [
        {"label": "TO-252", "count": 6500},
        {"label": "SOT-23(TO-236)", "count": 6142},
        {"label": "DFN-8(5x6)", "count": 3664},
        {"label": "SOT-23-6", "count": 963},
        {"label": "TO-252-4L", "count": 107},
        {"label": "DFN-5(5x6)", "count": 82},
        {"label": "PDFN5x6", "count": 2},
        {"label": "WLCSP-8(2.5x6)", "count": 1},
    ]

    expanded = expand_package_standards(["TO-252", "PDFN5x6"], group_standards)
    assert "TO-252" in expanded
    assert "DFN-8(5x6)" in expanded
    assert "DFN-5(5x6)" in expanded
    # 2.5x6 绝不能误匹配 5x6
    assert "WLCSP-8(2.5x6)" not in expanded

    sot23_expanded = expand_package_standards(["SOT-23"], group_standards)
    assert sot23_expanded == ["SOT-23(TO-236)"]


def test_build_param_expression_unit_conversion() -> None:
    raw_params = [
        {
            "parameterName": "类型",
            "parameterCode": "param_31730",
            "parameterType": "",
            "unitConversionList": [],
            "minNumAndMaxNum": "-1~-1",
        },
        {
            "parameterName": "漏源电压(Vdss)",
            "parameterCode": "param_11380_n",
            "parameterType": "param_detail",
            "unitConversionList": ["uV-0.000001", "V-1"],
            "normUnit": "V",
            "minNumAndMaxNum": "-650~4700",
        },
        {
            "parameterName": "连续漏极电流(Id)",
            "parameterCode": "param_11381_n",
            "parameterType": "param_detail",
            "unitConversionList": ["A-1", "mA-0.001"],
            "normUnit": "A",
            "minNumAndMaxNum": "-330~916",
        },
        {
            "parameterName": "导通电阻(RDS(on))",
            "parameterCode": "param_11383_nt",
            "parameterType": "param_detail",
            "unitConversionList": ["Ω-1", "MΩ-1000000", "mΩ-0.001"],
            "normUnit": "Ω",
            "minNumAndMaxNum": "0.00008~25000000000",
        },
    ]

    expr = build_param_expression(
        {
            "类型": "N沟道",
            "耐压": ">=60V",
            "连续漏极电流": "30A~200A",
            "内阻": "<=15mΩ",
        },
        raw_params,
    )
    assert expr == (
        "N沟道@param_31730$"
        "60~4700@param_11380_n#range$"
        "30~200@param_11381_n#range$"
        "0.00008~0.015@param_11383_nt#range"
    )


def test_parse_component_record_multiplies_price_tiers_by_split_ratio() -> None:
    assert extract_product_codes("C369599, C5807887") == ["C369599", "C5807887"]
    assert extract_product_codes("60V 30A C369599") == []

    raw_sku = {
        "id": 343460,
        "productSignId": "2726f2e873f828e7b758f332b5f61175",
        "code": "C369599",
        "brandId": 11853,
        "brandName": "UMW(友台半导体)",
        "model": "30N06",
        "name": "1个N沟道 耐压:60V 电流:30A",
        "catalogId": 381,
        "catalogName": "场效应管(MOSFET)",
        "standard": "TO-252",
        "splitRatio": 5,
        "productUnsealVendition": "yes",
        "packageNumber": 2500,
        "totalStockNumber": 110420,
        "gdWarehouseStockNumber": 110420,
        "jsWarehouseStockNumber": 0,
        "priceList": [
            {"startNumber": 1, "endNumber": 9, "price": 0.8453},
            {"startNumber": 10, "endNumber": 29, "price": 0.6621},
            {"startNumber": 1000, "endNumber": -1, "price": 0.4239},
        ],
    }

    cand = parse_component_record(raw_sku)
    assert cand is not None
    assert cand.min_order_qty == 5
    assert cand.step_qty == 5
    assert [t.min_qty for t in cand.price_tiers] == [5, 50, 5000]
    assert cand.price_tiers[0].max_qty == 49
    assert cand.price_tiers[2].max_qty is None
    assert cand.item_url == "https://item.szlcsc.com/343460.html"


def test_rank_search_catalogs_avoids_inductor_misclassification() -> None:
    """验证搜索“蓝牙”或“无线模块”时结合相关性商品与类目名匹配，不再被 SKU 基数最大的贴片电感误导。"""
    ble_group = [
        {"value": "337", "label": "贴片电感", "count": 780},
        {"value": "537", "label": "无源晶振", "count": 525},
        {"value": "11225", "label": "蓝牙模块", "count": 266},
        {"value": "542", "label": "无线收发芯片", "count": 237},
        {"value": "939", "label": "WiFi模块", "count": 152},
    ]
    ble_products = [
        {"code": "C20539408", "catalogId": 11225, "catalogName": "蓝牙模块"},
        {"code": "C53263476", "catalogId": 11225, "catalogName": "蓝牙模块"},
        {"code": "C7465230", "catalogId": 11225, "catalogName": "蓝牙模块"},
    ]
    ranked_ble = rank_search_catalogs("蓝牙", ble_group, ble_products)
    assert ranked_ble[0]["catalog_id"] == 11225
    assert ranked_ble[0]["catalog_name"] == "蓝牙模块"

    rf_group = [
        {"value": "337", "label": "贴片电感", "count": 494},
        {"value": "941", "label": "射频模块", "count": 179},
        {"value": "11223", "label": "LoRa模块", "count": 107},
    ]
    rf_products = [
        {"code": "C3001531", "catalogId": 11223, "catalogName": "LoRa模块"},
        {"code": "C54525107", "catalogId": 941, "catalogName": "射频模块"},
    ]
    ranked_rf = rank_search_catalogs("无线模块", rf_group, rf_products)
    assert ranked_rf[0]["catalog_id"] in (11223, 941)
    assert ranked_rf[0]["catalog_id"] != 337


def test_best_coupon_for_brand_in_catalog_filters_restricted_coupons() -> None:
    """验证品牌同时拥有指定类目高折券与全品类券时，查询非指定类目绝不返回不适用的类目限定券。"""
    restricted = CouponInfo(
        coupon_id="CPN_RESTRICTED",
        brand_id="27311",
        brand_name="合肥智感",
        title="15元合肥智感品牌指定类目商品券",
        threshold=16.0,
        discount=15.0,
        catalog_ids="435,541",
    )
    general = CouponInfo(
        coupon_id="CPN_GENERAL",
        brand_id="27311",
        brand_name="合肥智感",
        title="20元合肥智感品牌商品券",
        threshold=30.0,
        discount=20.0,
        catalog_ids="",
    )
    # 即使 restricted 排在 general 前面，查询 11225 类目也只能命中 general
    idx = BrandCouponIndex([restricted, general])
    chosen_other = idx.best_coupon_for_brand_in_catalog("27311", 11225, max_sample_net_pay=15.0)
    assert chosen_other is not None
    assert chosen_other.coupon_id == "CPN_GENERAL"

    chosen_allowed = idx.best_coupon_for_brand_in_catalog("27311", 435, max_sample_net_pay=15.0)
    assert chosen_allowed is not None
    assert chosen_allowed.coupon_id == "CPN_RESTRICTED"


def test_expand_package_standards_inductor_metric_imperial_and_footprint() -> None:
    """验证电感/被动器件公制↔英制封装映射（2016->0806, 2520->1008/SMD,2.5x2mm, 4x4mm->SMD,4.1x4.1mm）及面积估算。"""
    group_standards = [
        {"label": "1008", "count": 36},
        {"label": "0806", "count": 4},
        {"label": "SMD,2.5x2mm", "count": 2},
        {"label": "1210", "count": 113},
        {"label": "SMD,3x3mm", "count": 116},
        {"label": "SMD,4.1x4.1mm", "count": 146},
        {"label": "SMD,4x4mm", "count": 32},
    ]

    expanded = expand_package_standards(["2016", "2520"], group_standards)
    assert "0806" in expanded
    assert "1008" in expanded
    assert "SMD,2.5x2mm" in expanded

    expanded_6d = expand_package_standards(["201612", "4x4mm"], group_standards)
    assert "0806" in expanded_6d
    assert "SMD,4x4mm" in expanded_6d
    assert "SMD,4.1x4.1mm" in expanded_6d

    assert estimate_package_footprint_mm2("0806") == 3.2
    assert estimate_package_footprint_mm2("1008") == 5.0
    assert estimate_package_footprint_mm2("SMD,2.5x2mm") == 5.0
    assert estimate_package_footprint_mm2("1210") == 8.0
    assert estimate_package_footprint_mm2("SMD,3x3mm") == 9.0


def test_build_param_expression_greek_mu_and_non_base_norm_unit() -> None:
    """验证 unitConversionList 使用希腊字母 μH/µF 或缺失换算表时，基于 normUnit 仍能准确换算。"""
    raw_params = [
        {
            "parameterName": "电感值",
            "parameterCode": "param_34827_n",
            "parameterType": "param_detail",
            "unitConversionList": ["μH-1", "nH-0.001", "mH-1000"],
            "normUnit": "μH",
            "minNumAndMaxNum": "0.00015~2200",
        },
        {
            "parameterName": "容值",
            "parameterCode": "param_cap_n",
            "parameterType": "param_detail",
            "unitConversionList": [],
            "normUnit": "uF",
            "minNumAndMaxNum": "0.000001~10000",
        },
    ]

    expr = build_param_expression(
        {"电感值": "4.7uH~10μH", "容值": "100nF~10uF"},
        raw_params,
    )
    assert expr == "4.7~10@param_34827_n#range$0.1~10@param_cap_n#range"


def test_priority_catalog_hint_for_builtin_ic_rgb_led() -> None:
    """验证“内置IC RGB灯珠 / 幻彩灯珠 / 内置IC RGB LED”精准命中 13484，不被立创搜索误路由到 528 单色 LED。"""
    for kw in (
        "内置IC RGB灯珠",
        "内置IC的rgb灯珠",
        "内置IC RGB LED",
        "RGB LED 内置IC",
        "幻彩灯珠",
        "幻彩RGB灯珠",
        "可寻址RGB",
        "WS2812B",
    ):
        hint = resolve_priority_catalog_hint(kw)
        assert hint == (13484, "RGB LED(内置IC)"), f"unexpected hint for {kw!r}: {hint}"

    assert resolve_priority_catalog_hint("RGB灯珠") == (13483, "RGB LED")
    # LED 驱动芯片与普通单色贴片 LED 不应被误判为内置 IC RGB 灯珠
    assert resolve_priority_catalog_hint("RGB LED驱动") is None
    assert resolve_priority_catalog_hint("贴片LED") is None


def test_expand_and_exclude_led_metric_packages_and_footprints() -> None:
    """验证 LED 公制 4 位封装（SMD5050-4P/SMD2020-4P/SMD1615-4P/SMD3535-4P 等）的展开、面积估算与排除 5050。"""
    group_standards = [
        {"label": "SMD5050-4P", "count": 41},
        {"label": "SMD5050-6P", "count": 33},
        {"label": "SMD-4P,5.4x5mm", "count": 5},
        {"label": "SMD-4P,5x5mm", "count": 2},
        {"label": "SMD3535-4P", "count": 13},
        {"label": "SMD3528-4P", "count": 11},
        {"label": "SMD-4P,2x1.8mm", "count": 11},
        {"label": "SMD-4P,1.6x1.5mm", "count": 7},
        {"label": "SMD2020-4P", "count": 4},
        {"label": "SMD,2x2mm", "count": 3},
        {"label": "2020", "count": 2},
        {"label": "SMD1615-4P", "count": 2},
        {"label": "SMD1010-4P", "count": 2},
        {"label": "SMD-4P,1x1mm", "count": 3},
        {"label": "SMD", "count": 33},
        {"label": "插件,D=5mm", "count": 1},
    ]

    expanded = expand_package_standards(["2020", "1615", "3535", "1010", "0807"], group_standards, max_expanded=24)
    assert "SMD2020-4P" in expanded
    assert "SMD,2x2mm" in expanded
    assert "2020" in expanded
    assert "SMD-4P,1.6x1.5mm" in expanded
    assert "SMD1615-4P" in expanded
    assert "SMD3535-4P" in expanded
    assert "SMD-4P,1x1mm" in expanded
    assert "SMD1010-4P" in expanded
    assert "SMD-4P,2x1.8mm" in expanded
    assert "SMD5050-4P" not in expanded

    assert estimate_package_footprint_mm2("SMD1010-4P") == 1.0
    assert estimate_package_footprint_mm2("SMD1615-4P") == 2.4
    assert estimate_package_footprint_mm2("SMD2020-4P") == 4.0
    assert estimate_package_footprint_mm2("SMD3535-4P") == 12.25
    assert estimate_package_footprint_mm2("SMD5050-4P") == 25.0
    assert estimate_package_footprint_mm2("2020") == 4.0

    excluded_stds = expand_excluded_package_standards(["5050", "插件"], group_standards)
    assert {"SMD5050-4P", "SMD5050-6P", "SMD-4P,5X5MM", "SMD-4P,5.4X5MM", "插件,D=5MM"}.issubset(
        excluded_stds
    )
    assert "SMD2020-4P" not in excluded_stds
    assert "SMD3535-4P" not in excluded_stds

    generic_5050 = ComponentCandidate(
        product_code="C48586675",
        brand_name="XINGLIGHT(成兴光)",
        model="XL-5050RGBW-2812B-HM",
        name="5050幻彩雾状黑面",
        package="SMD",
    )
    small_1615 = ComponentCandidate(
        product_code="C41413180",
        brand_name="XINGLIGHT(成兴光)",
        model="XL-1615RGBC-2812B-S",
        package="SMD-4P,1.6x1.5mm",
    )
    assert matches_excluded_packages(generic_5050, ["5050"], excluded_stds) is True
    assert matches_excluded_packages(small_1615, ["5050"], excluded_stds) is False


def test_build_param_expression_compound_slash_units() -> None:
    """验证含斜杠的复合工程单位（如 800Kbit/s、1.6Mbit/s）能按 normUnit 正确换算。"""
    raw_params = [
        {
            "parameterName": "数据速率",
            "parameterCode": "param_30448_n",
            "parameterType": "param_detail",
            "unitConversionList": [],
            "normUnit": "bit/s",
            "minNumAndMaxNum": "800000~1600000",
        }
    ]
    expr = build_param_expression({"数据速率": ">=800Kbit/s"}, raw_params)
    assert expr == "800000~1600000@param_30448_n#range"
