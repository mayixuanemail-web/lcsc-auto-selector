"""项目环境变量与选型/凑单策略配置加载模块。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class SearchPreferences(BaseModel):
    """检索偏好配置。"""

    in_stock_only: bool = True
    prefer_sample_coupon_brands: bool = True
    preferred_warehouses: list[str] = Field(default_factory=lambda: ["广东仓", "江苏仓"])
    excluded_brands: list[str] = Field(default_factory=list)


class CouponStrategy(BaseModel):
    """优惠券与凑单策略配置。"""

    auto_claim_coupons: bool = True
    allow_quantity_bump_for_threshold: bool = True
    max_budget_overflow_ratio: float = Field(default=0.25, ge=0.0)
    max_extra_spend: float = Field(
        default=8.0,
        ge=0.0,
        description="小批量打样时允许为触发满减样品券额外增加的绝对实付金额上限（元）",
    )
    compare_against_no_coupon_lowest_price: bool = True


class CartBehavior(BaseModel):
    """购物车行为边界配置。"""

    require_confirmation_before_add: bool = True


class RulesConfig(BaseModel):
    """聚合选型规则配置（对应 config/rules.example.json）。"""

    search_preferences: SearchPreferences = Field(default_factory=SearchPreferences)
    coupon_strategy: CouponStrategy = Field(default_factory=CouponStrategy)
    cart_behavior: CartBehavior = Field(default_factory=CartBehavior)


class LCSCSettings(BaseSettings):
    """LCSC Auto Selector 运行时环境变量配置。"""

    model_config = SettingsConfigDict(
        env_prefix="LCSC_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    browser_data_dir: Path = Field(default=Path("./.browser_data"))
    default_account: str = Field(default="default")
    headless: bool = Field(default=False)
    request_delay_sec: float = Field(default=1.0, ge=0.0)
    preferred_warehouses: str = Field(default="广东仓,江苏仓")
    rules_file: Path | None = Field(default=None)
    coupon_cache_ttl_sec: int = Field(default=300, ge=0)
    mcp_transport: str = Field(default="stdio")
    mcp_host: str = Field(default="127.0.0.1")
    mcp_port: int = Field(default=8765, ge=1, le=65535)
    mcp_auth_token: str = Field(default="")
    mcp_public_url: str = Field(default="")
    mcp_allowed_hosts: str = Field(default="")
    audit_log_file: str = Field(default="./logs/mcp_audit.jsonl")

    @property
    def mcp_allowed_host_list(self) -> list[str]:
        return [h.strip() for h in self.mcp_allowed_hosts.split(",") if h.strip()]

    @property
    def preferred_warehouse_list(self) -> list[str]:
        return [w.strip() for w in self.preferred_warehouses.split(",") if w.strip()]

    def load_rules(self) -> RulesConfig:
        """加载本地规则配置文件（优先 LCSC_RULES_FILE -> config/local.json -> config/rules.json）。"""
        candidates: list[Path] = []
        if self.rules_file:
            candidates.append(self.rules_file)
        candidates.extend([Path("config/local.json"), Path("config/rules.json")])

        raw_data: dict[str, Any] = {}
        for path in candidates:
            if path.is_file():
                try:
                    raw_data = json.loads(path.read_text(encoding="utf-8"))
                    break
                except (OSError, json.JSONDecodeError):
                    continue

        rules = RulesConfig.model_validate(raw_data) if raw_data else RulesConfig()
        if self.preferred_warehouse_list and not raw_data.get("search_preferences", {}).get(
            "preferred_warehouses"
        ):
            rules.search_preferences.preferred_warehouses = self.preferred_warehouse_list
        return rules


def get_settings() -> LCSCSettings:
    """获取当前环境配置实例。"""
    return LCSCSettings()
