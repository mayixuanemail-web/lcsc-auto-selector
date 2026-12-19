"""立创商城选型、优惠券与凑单优化的核心数据模型。"""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, Field, model_validator


def normalize_brand_tokens(name: str) -> set[str]:
    """提取品牌英文名、中文括号名及完整标准化名称，用于跨接口品牌匹配。"""
    raw = (name or "").strip()
    if not raw:
        return set()
    lowered = raw.lower()
    tokens = {lowered, re.sub(r"\s+", "", lowered)}
    # 拆分形如 "UMW(友台半导体)" 或 "DDY(德立)/MYX(铭易轩)"
    for part in re.split(r"[/、,，]", lowered):
        part = part.strip()
        if not part:
            continue
        tokens.add(part)
        m = re.match(r"^([^\(（]+)[\(（]([^\)）]+)[\)）]$", part)
        if m:
            en, zh = m.group(1).strip(), m.group(2).strip()
            if en:
                tokens.add(en)
                tokens.add(re.sub(r"\s+", "", en))
            if zh:
                tokens.add(zh)
                tokens.add(re.sub(r"\s+", "", zh))
    return {t for t in tokens if t}


class PriceTier(BaseModel):
    """元器件阶梯单价（数量单位均为最小销售个体，如“个/颗”）。"""

    min_qty: int = Field(..., ge=1, description="该阶梯的最小起订数量（颗/个）")
    max_qty: int | None = Field(default=None, ge=1, description="该阶梯的最大数量（None 表示无上限）")
    unit_price: float = Field(..., gt=0, description="单颗价格（人民币元）")


class CouponInfo(BaseModel):
    """立创商城品牌样品券 / 满减优惠券。"""

    coupon_id: str = Field(..., description="优惠券唯一数字 ID")
    coupon_uuid: str = Field(default="", description="领券接口使用的优惠券 UUID")
    brand_id: str = Field(default="", description="适用品牌 ID")
    brand_name: str = Field(..., description="适用品牌名称")
    title: str = Field(default="", description="优惠券名称")
    activity_name: str = Field(default="", description="所属活动名称")
    threshold: float = Field(..., ge=0, description="满减门槛金额（元）")
    discount: float = Field(..., gt=0, description="立减金额（元）")
    min_net_pay: float = Field(default=0.0, ge=0, description="满门槛后的最低实付金额（元）")
    discount_rate: float = Field(
        default=0.0, ge=0.0, le=1.0, description="最高理论折扣力度（discount / threshold）"
    )
    customer_type: str = Field(
        default="all", description="适用客户类型，如 all、plus、student_auth、panel_new"
    )
    use_channel: str = Field(default="all", description="可用渠道，如 all、app")
    restriction_tag: str = Field(
        default="", description="限制标签，如 商城新人、品牌新人、学生认证、PLUS专享、指定类目"
    )
    catalog_ids: str = Field(
        default="", description="限定可用分类 ID（空或 -2 表示元器件全目录，-1 表示 MRO）"
    )
    limit_catalog_ids: str = Field(default="", description="排除不可用分类 ID")
    applicable_product_codes: str = Field(default="", description="白名单指定商品编号")
    limit_product_codes: str = Field(default="", description="黑名单排除商品编号")
    is_new_user_only: bool = Field(default=False, description="是否仅限新人或品牌首单")
    is_claimed: bool = Field(default=False, description="当前账号是否已领取")
    is_sold_out: bool = Field(default=False, description="是否已领完或失效")
    receive_count: int = Field(default=0, ge=0, description="已领取人数")
    remaining_ratio: float | None = Field(
        default=None, ge=0.0, le=1.0, description="剩余可领比例（若接口提供总量）"
    )
    valid_until: str = Field(default="", description="优惠券有效期截止时间")
    target_url: str = Field(default="", description="优惠券对应品牌/专题链接")

    @model_validator(mode="after")
    def _compute_derived_metrics(self) -> CouponInfo:
        self.min_net_pay = round(max(0.0, self.threshold - self.discount), 2)
        if self.discount_rate == 0.0 and self.discount > 0:
            if self.threshold > 0:
                self.discount_rate = min(1.0, round(self.discount / self.threshold, 4))
            else:
                self.discount_rate = 1.0
        return self

    def applies_to_component(
        self,
        *,
        brand_id: str | int | None = None,
        brand_name: str = "",
        catalog_id: int | None = None,
        product_code: str = "",
        is_mro: bool = False,
        is_coupon_unavailable: bool = False,
    ) -> bool:
        """判断该优惠券是否可用于指定元器件 SKU。"""
        if is_coupon_unavailable or self.is_sold_out:
            return False

        # 1. 品牌匹配
        cand_bid = str(brand_id).strip() if brand_id not in (None, "") else ""
        cpn_bids = {b.strip() for b in self.brand_id.split(",") if b.strip()}
        if cand_bid and cpn_bids:
            if cand_bid not in cpn_bids:
                return False
        elif (
            self.brand_name
            and brand_name
            and not (normalize_brand_tokens(self.brand_name) & normalize_brand_tokens(brand_name))
        ):
            return False

        # 2. 商品编号白名单 / 黑名单检查
        pcode = (product_code or "").strip().upper()
        if pcode:
            if self.applicable_product_codes:
                allowed = {
                    c.strip().upper()
                    for c in self.applicable_product_codes.split(",")
                    if c.strip()
                }
                if allowed and pcode not in allowed:
                    return False
            if self.limit_product_codes:
                blocked = {
                    c.strip().upper() for c in self.limit_product_codes.split(",") if c.strip()
                }
                if pcode in blocked:
                    return False

        # 3. 目录范围检查
        cats = (self.catalog_ids or "").strip()
        if cats == "-1" and not is_mro:
            return False
        if cats == "-2" and is_mro:
            return False
        if cats and cats not in ("-1", "-2") and catalog_id is not None:
            allowed_cats = {c.strip() for c in cats.split(",") if c.strip()}
            if allowed_cats and str(catalog_id) not in allowed_cats:
                return False

        limit_cats = (self.limit_catalog_ids or "").strip()
        if limit_cats == "-1" and is_mro:
            return False
        if limit_cats == "-2" and not is_mro:
            return False
        if limit_cats and limit_cats not in ("-1", "-2") and catalog_id is not None:
            blocked_cats = {c.strip() for c in limit_cats.split(",") if c.strip()}
            if str(catalog_id) in blocked_cats:
                return False

        return True


class ComponentCandidate(BaseModel):
    """立创商城候选元器件 SKU。"""

    product_code: str = Field(..., description="立创商品编号，如 C123456")
    product_id: int | None = Field(default=None, description="立创商品数字 ID（用于详情页 URL）")
    product_sign_id: str = Field(default="", description="商品详情接口签名 ID")
    brand_id: str = Field(default="", description="厂家/品牌 ID")
    brand_name: str = Field(..., description="厂家/品牌名称")
    model: str = Field(..., description="器件型号")
    name: str = Field(default="", description="商品简称或参数摘要")
    catalog_id: int | None = Field(default=None, description="所属分类 ID")
    catalog_name: str = Field(default="", description="所属分类名称")
    package: str = Field(default="", description="封装规格，如 TO-252、DFN-8(5x6)")
    stock: int = Field(default=0, ge=0, description="当前总现货库存（颗/个）")
    gd_stock: int = Field(default=0, ge=0, description="广东仓现货库存")
    js_stock: int = Field(default=0, ge=0, description="江苏仓现货库存")
    min_order_qty: int = Field(default=1, ge=1, description="最小起订量（颗/个）")
    step_qty: int = Field(default=1, ge=1, description="加购递增步长（颗/个）")
    is_coupon_unavailable: bool = Field(default=False, description="该商品是否不可用优惠券")
    item_url: str = Field(default="", description="立创商城商品详情页链接")
    datasheet_url: str = Field(default="", description="数据手册 PDF 链接")
    price_tiers: list[PriceTier] = Field(default_factory=list, description="阶梯价列表")
    specs: dict[str, str] = Field(
        default_factory=dict, description="关键电气参数键值对，供 LLM 横向评审"
    )
    available_coupons: list[CouponInfo] = Field(
        default_factory=list, description="该品牌/商品匹配的可用优惠券"
    )


class CatalogParameter(BaseModel):
    """立创商城某品类支持的结构化筛选参数定义。"""

    name: str = Field(..., description="参数中文名称，如 漏源电压(Vdss)")
    name_en: str = Field(default="", description="参数英文名称")
    code: str = Field(..., description="立创参数编码，如 param_11380_n")
    unit: str | None = Field(default=None, description="标准单位，如 V、A、Ω")
    supports_range: bool = Field(default=False, description="是否支持 min~max 范围筛选")
    range_bounds: str = Field(default="", description="参数数值范围，如 -650~4700")
    sample_values: list[str] = Field(default_factory=list, description="典型离散取值示例")


class PurchasePlan(BaseModel):
    """单个 SKU 的最优凑单与用券精算结果。"""

    product_code: str
    brand_name: str
    model: str
    package: str
    recommended_qty: int = Field(..., ge=1, description="建议购买数量")
    unit_price_before_coupon: float = Field(..., ge=0, description="券前阶梯单价")
    subtotal_before_coupon: float = Field(..., ge=0, description="券前商品总价")
    applied_coupon: CouponInfo | None = Field(default=None, description="选用的优惠券")
    discount_amount: float = Field(default=0.0, ge=0, description="实际抵扣金额")
    final_total: float = Field(..., ge=0, description="券后预估实付总价")
    effective_unit_price: float = Field(..., ge=0, description="折合单颗实付成本")
    no_coupon_qty: int = Field(default=1, ge=1, description="无券基准购买数量")
    no_coupon_total: float = Field(default=0.0, ge=0, description="无券基准总价")
    no_coupon_unit_price: float = Field(default=0.0, ge=0, description="无券基准单价")
    beats_no_coupon: bool = Field(default=False, description="是否优于该商品无券基准方案")
    item_url: str = Field(default="", description="商品详情页链接")
    specs: dict[str, str] = Field(default_factory=dict, description="附带核心电气参数摘要")
    filler_items: list[dict[str, Any]] = Field(
        default_factory=list,
        description="同品牌跨 SKU 凑门槛搭配品清单（如有），每项含 product_code、brand_name、model、qty、unit_price、subtotal",
    )
    note: str = Field(default="", description="凑单策略说明")


class MultiBrandPortfolioPlan(BaseModel):
    """跨厂家分单凑券组合采购方案（每个品牌最多使用 1 张品牌样品券）。"""

    selected_plans: list[PurchasePlan] = Field(
        default_factory=list, description="入选的各厂家采购子方案"
    )
    total_qty: int = Field(default=0, ge=0, description="组合总采购数量（颗/个）")
    total_before_coupon: float = Field(default=0.0, ge=0, description="组合券前商品总金额（元）")
    total_discount: float = Field(default=0.0, ge=0, description="组合累计优惠抵扣金额（元）")
    total_final_pay: float = Field(default=0.0, ge=0, description="组合券后预估实付总额（元）")
    blended_unit_price: float = Field(default=0.0, ge=0, description="组合综合单颗成本（元/颗）")
    coupon_ids_to_claim: list[str] = Field(
        default_factory=list, description="建议一键领取的优惠券 ID/UUID 列表"
    )
    cart_items: list[dict[str, Any]] = Field(
        default_factory=list, description="可直接传给 add_to_cart 的加购清单"
    )
    best_no_coupon_baseline: dict[str, Any] | None = Field(
        default=None, description="同数量下全场最低价无券单品对比基准"
    )
    summary_note: str = Field(default="", description="多厂家凑单组合策略总结")


class AccountProfile(BaseModel):
    """立创商城多账号配置与登录态元数据（绝不存储账号密码，仅管理隔离的浏览器目录）。"""

    account_id: str = Field(..., description="账号唯一标识（字母、数字、下划线或连字符，如 default、work、alt1）")
    label: str = Field(default="", description="人类可读备注名（如 主力号、公司采购号）")
    notes: str = Field(default="", description="账号备注（如 PLUS会员、仅用于打样）")
    browser_data_dir: str = Field(..., description="该账号对应的独立持久化浏览器目录路径")
    is_active: bool = Field(default=False, description="是否为当前默认激活账号")
    is_default_builtin: bool = Field(default=False, description="是否为内置默认账号（受保护不可删除）")
    created_at: str = Field(default="", description="账号配置创建时间（ISO 8601）")
    last_checked_at: str = Field(default="", description="最近一次检查登录态的时间（ISO 8601）")
    last_login_status: str = Field(
        default="unknown",
        description="最近一次已知的登录态：logged_in / not_logged_in / needs_manual_verification / unknown",
    )
    lcsc_account_name: str = Field(default="", description="检测到的立创账号名或客户编号（若有）")
