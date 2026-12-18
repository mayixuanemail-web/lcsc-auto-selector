"""立创商城选型、优惠券与凑单优化的核心数据模型。"""

from __future__ import annotations

from pydantic import BaseModel, Field


class PriceTier(BaseModel):
    """元器件阶梯单价。"""

    min_qty: int = Field(..., ge=1, description="该阶梯的最小起订数量")
    unit_price: float = Field(..., gt=0, description="单颗价格（人民币元）")


class CouponInfo(BaseModel):
    """立创商城品牌样品券 / 满减优惠券。"""

    coupon_id: str = Field(..., description="优惠券唯一标识")
    brand_name: str = Field(..., description="适用品牌名称")
    title: str = Field(default="", description="优惠券名称")
    threshold: float = Field(..., ge=0, description="满减门槛金额（元）")
    discount: float = Field(..., gt=0, description="立减金额（元）")
    is_new_user_only: bool = Field(default=False, description="是否仅限新人")
    is_claimed: bool = Field(default=False, description="当前账号是否已领取")
    remaining_ratio: float | None = Field(
        default=None, ge=0.0, le=1.0, description="剩余可领比例（若接口提供）"
    )


class ComponentCandidate(BaseModel):
    """立创商城候选元器件 SKU。"""

    product_code: str = Field(..., description="立创商品编号，如 C123456")
    brand_name: str = Field(..., description="厂家/品牌名称")
    model: str = Field(..., description="器件型号")
    package: str = Field(default="", description="封装规格，如 TO-252、PDFN5x6")
    stock: int = Field(default=0, ge=0, description="当前现货库存")
    min_order_qty: int = Field(default=1, ge=1, description="最小起订量")
    step_qty: int = Field(default=1, ge=1, description="加购步长")
    price_tiers: list[PriceTier] = Field(default_factory=list, description="阶梯价列表")
    specs: dict[str, str] = Field(
        default_factory=dict, description="关键电气参数键值对，供 LLM 横向评审"
    )
    available_coupons: list[CouponInfo] = Field(
        default_factory=list, description="该品牌/商品匹配的可用优惠券"
    )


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
    note: str = Field(default="", description="凑单策略说明")
