"""Pricing engine for storefront dropshipping with full unit-economics modeling.

Inputs:
    - supplier_price_inr
    - shipping_cost_inr (shipping to customer)
    - payment_gateway_fee_pct (default ~2.0%)
    - cod_handling_cost_inr
    - expected_return_rate (category return + RTO probability, 0.0 <= r < 1.0)
    - expected_ad_cost_inr (per order)
    - reverse_shipping_cost_inr (cost incurred on returned/RTO orders)
    - optional manual competitor price range (competitor_min_inr, competitor_max_inr)

Outputs:
    - recommended_selling_price_inr (snapped to psychological ₹x49 / ₹x99 points)
    - gross margin (INR and %)
    - expected profit after payment fees, COD handling, ad cost, and return losses
    - recommend_listing (False whenever expected profit < min_expected_profit_inr)
    - bundle_suggestions (2-pack and 3-pack combos with real shipping/COD/ad savings)
"""

from __future__ import annotations

import math

from pydantic import BaseModel, Field, model_validator

from config import get_settings


class PricingInput(BaseModel):
    """Inputs for computing a recommended dropshipping storefront price."""

    supplier_price_inr: float = Field(gt=0.0)
    shipping_cost_inr: float | None = Field(default=None, ge=0.0)
    payment_gateway_fee_pct: float | None = Field(default=None, ge=0.0, lt=50.0)
    cod_handling_cost_inr: float | None = Field(default=None, ge=0.0)
    expected_return_rate: float = Field(default=0.15, ge=0.0, lt=0.95)
    expected_ad_cost_inr: float | None = Field(default=None, ge=0.0)
    reverse_shipping_cost_inr: float | None = Field(default=None, ge=0.0)
    competitor_min_inr: float | None = Field(default=None, gt=0.0)
    competitor_max_inr: float | None = Field(default=None, gt=0.0)
    min_expected_profit_inr: float | None = Field(default=None, ge=0.0)
    target_expected_profit_inr: float | None = Field(default=None, ge=0.0)

    @model_validator(mode="after")
    def _validate_competitor_range(self) -> "PricingInput":
        if (
            self.competitor_min_inr is not None
            and self.competitor_max_inr is not None
            and self.competitor_max_inr < self.competitor_min_inr
        ):
            raise ValueError(
                "competitor_max_inr cannot be less than competitor_min_inr."
            )
        return self


class ProfitBreakdown(BaseModel):
    """Exact unit-economics breakdown at a given selling price."""

    selling_price_inr: float
    supplier_price_inr: float
    shipping_cost_inr: float
    payment_fee_inr: float
    cod_handling_cost_inr: float
    expected_ad_cost_inr: float
    expected_return_loss_inr: float
    expected_return_rate: float
    gross_margin_inr: float
    gross_margin_pct: float
    expected_profit_inr: float


class BundleSuggestion(BaseModel):
    """Multi-unit bundle suggestion that spreads fixed shipping/COD/ad costs."""

    quantity: int
    label: str
    bundle_price_inr: float
    unit_price_inr: float
    savings_vs_individual_inr: float
    expected_profit_inr: float
    recommend_bundle: bool


class PricingRecommendation(BaseModel):
    """Complete pricing output including listing guard and bundle suggestions."""

    recommended_selling_price_inr: float
    raw_target_price_inr: float
    break_even_price_inr: float
    min_viable_price_inr: float
    min_expected_profit_inr: float
    recommend_listing: bool
    rejection_reason: str | None = None
    margin_inr: float
    margin_pct: float
    expected_profit_inr: float
    breakdown: ProfitBreakdown
    competitor_min_inr: float | None = None
    competitor_max_inr: float | None = None
    competitor_positioning: str = "no_competitor_data"
    bundle_suggestions: list[BundleSuggestion] = Field(default_factory=list)


def _resolve_defaults(
    *,
    shipping_cost_inr: float | None = None,
    payment_gateway_fee_pct: float | None = None,
    cod_handling_cost_inr: float | None = None,
    expected_ad_cost_inr: float | None = None,
    reverse_shipping_cost_inr: float | None = None,
    min_expected_profit_inr: float | None = None,
) -> tuple[float, float, float, float, float, float]:
    settings = get_settings()
    return (
        settings.dropship_default_shipping_inr
        if shipping_cost_inr is None
        else float(shipping_cost_inr),
        settings.dropship_payment_fee_pct
        if payment_gateway_fee_pct is None
        else float(payment_gateway_fee_pct),
        settings.dropship_cod_handling_cost_inr
        if cod_handling_cost_inr is None
        else float(cod_handling_cost_inr),
        settings.dropship_default_ad_cost_inr
        if expected_ad_cost_inr is None
        else float(expected_ad_cost_inr),
        settings.dropship_reverse_shipping_inr
        if reverse_shipping_cost_inr is None
        else float(reverse_shipping_cost_inr),
        settings.dropship_min_expected_profit_inr
        if min_expected_profit_inr is None
        else float(min_expected_profit_inr),
    )


def calculate_expected_profit_breakdown(
    *,
    selling_price_inr: float,
    supplier_price_inr: float,
    shipping_cost_inr: float | None = None,
    payment_gateway_fee_pct: float | None = None,
    cod_handling_cost_inr: float | None = None,
    expected_return_rate: float = 0.15,
    expected_ad_cost_inr: float | None = None,
    reverse_shipping_cost_inr: float | None = None,
) -> ProfitBreakdown:
    """Evaluate exact gross margin and expected net profit after all costs & losses.

    Formula:
        expected_profit = (1 - r) * (P * (1 - fee_rate) - supplier - shipping - cod)
                          - ad_cost - r * reverse_shipping
    """
    ship, fee_pct, cod, ad_cost, rev_ship, _ = _resolve_defaults(
        shipping_cost_inr=shipping_cost_inr,
        payment_gateway_fee_pct=payment_gateway_fee_pct,
        cod_handling_cost_inr=cod_handling_cost_inr,
        expected_ad_cost_inr=expected_ad_cost_inr,
        reverse_shipping_cost_inr=reverse_shipping_cost_inr,
    )
    r = max(0.0, min(0.95, float(expected_return_rate)))
    payment_fee = selling_price_inr * (fee_pct / 100.0)
    gross_margin_inr = selling_price_inr - supplier_price_inr - ship
    gross_margin_pct = (
        (gross_margin_inr / selling_price_inr) * 100.0 if selling_price_inr > 0 else 0.0
    )
    net_on_delivery = (
        selling_price_inr - supplier_price_inr - ship - payment_fee - cod
    )
    expected_return_loss = r * rev_ship
    expected_profit = (1.0 - r) * net_on_delivery - ad_cost - expected_return_loss

    return ProfitBreakdown(
        selling_price_inr=round(selling_price_inr, 2),
        supplier_price_inr=round(supplier_price_inr, 2),
        shipping_cost_inr=round(ship, 2),
        payment_fee_inr=round(payment_fee, 2),
        cod_handling_cost_inr=round(cod, 2),
        expected_ad_cost_inr=round(ad_cost, 2),
        expected_return_loss_inr=round(expected_return_loss, 2),
        expected_return_rate=round(r, 4),
        gross_margin_inr=round(gross_margin_inr, 2),
        gross_margin_pct=round(gross_margin_pct, 2),
        expected_profit_inr=round(expected_profit, 2),
    )


def solve_price_for_expected_profit(
    *,
    target_profit_inr: float,
    supplier_price_inr: float,
    shipping_cost_inr: float,
    payment_gateway_fee_pct: float,
    cod_handling_cost_inr: float,
    expected_return_rate: float,
    expected_ad_cost_inr: float,
    reverse_shipping_cost_inr: float,
) -> float:
    """Invert the expected-profit equation to find the exact price needed."""
    r = max(0.0, min(0.95, float(expected_return_rate)))
    fee_rate = payment_gateway_fee_pct / 100.0
    fixed_delivery_cost = supplier_price_inr + shipping_cost_inr + cod_handling_cost_inr
    numerator = (
        target_profit_inr + expected_ad_cost_inr + r * reverse_shipping_cost_inr
    ) / (1.0 - r) + fixed_delivery_cost
    return round(numerator / (1.0 - fee_rate), 2)


def snap_to_psychological_price(raw_price_inr: float) -> float:
    """Round UP to the nearest Indian psychological retail price (e.g., ₹249, ₹499, ₹599)."""
    if raw_price_inr <= 0:
        return 99.0
    if raw_price_inr < 2000.0:
        # Step ladder ending in 49 or 99 (49, 99, 149, 199, ..., 499, 549, 599, ...).
        remainder = raw_price_inr % 50.0
        if remainder <= 49.0:
            candidate = math.floor(raw_price_inr / 50.0) * 50.0 + 49.0
        else:
            candidate = (math.floor(raw_price_inr / 50.0) + 1) * 50.0 + 49.0
        return float(max(99.0, candidate))
    # For ₹2,000+, snap UP to nearest ₹x99.
    hundreds = math.floor(raw_price_inr / 100.0) * 100.0
    candidate = hundreds + 99.0
    if candidate < raw_price_inr:
        candidate += 100.0
    return float(candidate)


def _snap_down_psychological_price(cap_price_inr: float) -> float | None:
    """Return the highest ₹x49 / ₹x99 price <= ``cap_price_inr``."""
    if cap_price_inr < 99.0:
        return None
    if cap_price_inr < 2000.0:
        base = math.floor(cap_price_inr / 50.0) * 50.0 + 49.0
        if base > cap_price_inr:
            base -= 50.0
        return float(base) if base >= 99.0 else None
    base = math.floor(cap_price_inr / 100.0) * 100.0 + 99.0
    if base > cap_price_inr:
        base -= 100.0
    return float(base) if base >= 99.0 else None


def build_bundle_suggestions(
    *,
    single_price_inr: float,
    supplier_price_inr: float,
    shipping_cost_inr: float,
    payment_gateway_fee_pct: float,
    cod_handling_cost_inr: float,
    expected_return_rate: float,
    expected_ad_cost_inr: float,
    reverse_shipping_cost_inr: float,
    min_expected_profit_inr: float,
) -> list[BundleSuggestion]:
    """Generate honest 2-pack and 3-pack bundles amortizing shipping, COD, and ad cost."""
    suggestions: list[BundleSuggestion] = []
    bundle_configs = (
        (2, "Pack of 2", 1.15, 0.94),
        (3, "Pack of 3", 1.30, 0.90),
    )
    for qty, label, ship_mult, target_discount_factor in bundle_configs:
        individual_total = single_price_inr * qty
        raw_bundle = individual_total * target_discount_factor
        # Snap to psychological point slightly below individual total so savings are real.
        snapped = _snap_down_psychological_price(raw_bundle)
        if snapped is None or snapped >= individual_total:
            snapped = snap_to_psychological_price(raw_bundle)
        if snapped >= individual_total:
            continue

        bd = calculate_expected_profit_breakdown(
            selling_price_inr=snapped,
            supplier_price_inr=supplier_price_inr * qty,
            shipping_cost_inr=shipping_cost_inr * ship_mult,
            payment_gateway_fee_pct=payment_gateway_fee_pct,
            cod_handling_cost_inr=cod_handling_cost_inr,
            expected_return_rate=expected_return_rate,
            expected_ad_cost_inr=expected_ad_cost_inr,
            reverse_shipping_cost_inr=reverse_shipping_cost_inr * ship_mult,
        )
        suggestions.append(
            BundleSuggestion(
                quantity=qty,
                label=label,
                bundle_price_inr=snapped,
                unit_price_inr=round(snapped / qty, 2),
                savings_vs_individual_inr=round(individual_total - snapped, 2),
                expected_profit_inr=bd.expected_profit_inr,
                recommend_bundle=bd.expected_profit_inr >= min_expected_profit_inr,
            )
        )
    return suggestions


def calculate_recommended_price(inputs: PricingInput) -> PricingRecommendation:
    """Compute recommended psychological price, profit after losses, listing rule, and bundles."""
    ship, fee_pct, cod, ad_cost, rev_ship, min_profit = _resolve_defaults(
        shipping_cost_inr=inputs.shipping_cost_inr,
        payment_gateway_fee_pct=inputs.payment_gateway_fee_pct,
        cod_handling_cost_inr=inputs.cod_handling_cost_inr,
        expected_ad_cost_inr=inputs.expected_ad_cost_inr,
        reverse_shipping_cost_inr=inputs.reverse_shipping_cost_inr,
        min_expected_profit_inr=inputs.min_expected_profit_inr,
    )
    target_profit = (
        inputs.target_expected_profit_inr
        if inputs.target_expected_profit_inr is not None
        else max(min_profit * 1.5, 100.0)
    )

    break_even_price = solve_price_for_expected_profit(
        target_profit_inr=0.0,
        supplier_price_inr=inputs.supplier_price_inr,
        shipping_cost_inr=ship,
        payment_gateway_fee_pct=fee_pct,
        cod_handling_cost_inr=cod,
        expected_return_rate=inputs.expected_return_rate,
        expected_ad_cost_inr=ad_cost,
        reverse_shipping_cost_inr=rev_ship,
    )
    min_viable_price = solve_price_for_expected_profit(
        target_profit_inr=min_profit,
        supplier_price_inr=inputs.supplier_price_inr,
        shipping_cost_inr=ship,
        payment_gateway_fee_pct=fee_pct,
        cod_handling_cost_inr=cod,
        expected_return_rate=inputs.expected_return_rate,
        expected_ad_cost_inr=ad_cost,
        reverse_shipping_cost_inr=rev_ship,
    )
    raw_target_price = solve_price_for_expected_profit(
        target_profit_inr=target_profit,
        supplier_price_inr=inputs.supplier_price_inr,
        shipping_cost_inr=ship,
        payment_gateway_fee_pct=fee_pct,
        cod_handling_cost_inr=cod,
        expected_return_rate=inputs.expected_return_rate,
        expected_ad_cost_inr=ad_cost,
        reverse_shipping_cost_inr=rev_ship,
    )

    recommended_price = snap_to_psychological_price(raw_target_price)
    positioning = "target_profit"
    rejection_reason: str | None = None

    comp_min = inputs.competitor_min_inr
    comp_max = inputs.competitor_max_inr

    if comp_max is not None:
        if comp_max < min_viable_price:
            # Market ceiling is below our minimum profitable price -> refuse to recommend listing.
            capped = _snap_down_psychological_price(comp_max)
            recommended_price = capped if capped is not None else round(comp_max, 2)
            positioning = "below_min_profit_competitor_cap"
            rejection_reason = (
                f"Competitor max price (INR {comp_max:.2f}) is below minimum viable price "
                f"(INR {min_viable_price:.2f}) needed for INR {min_profit:.2f} expected profit."
            )
        elif comp_max < recommended_price:
            # Try a competitive psychological price inside [min_viable_price, comp_max].
            capped = _snap_down_psychological_price(comp_max)
            if capped is not None and capped >= min_viable_price:
                recommended_price = capped
                positioning = "competitive_within_range"
            else:
                recommended_price = snap_to_psychological_price(min_viable_price)
                positioning = "competitive_floor"
        elif comp_min is not None and recommended_price < comp_min:
            # Avoid under-pricing dramatically below the competitor floor if market pays more.
            recommended_price = snap_to_psychological_price(comp_min)
            positioning = "matched_competitor_floor"
        else:
            positioning = "within_competitor_range"

    breakdown = calculate_expected_profit_breakdown(
        selling_price_inr=recommended_price,
        supplier_price_inr=inputs.supplier_price_inr,
        shipping_cost_inr=ship,
        payment_gateway_fee_pct=fee_pct,
        cod_handling_cost_inr=cod,
        expected_return_rate=inputs.expected_return_rate,
        expected_ad_cost_inr=ad_cost,
        reverse_shipping_cost_inr=rev_ship,
    )

    recommend_listing = breakdown.expected_profit_inr >= min_profit
    if not recommend_listing and rejection_reason is None:
        rejection_reason = (
            f"Expected profit (INR {breakdown.expected_profit_inr:.2f}) is below "
            f"minimum required profit (INR {min_profit:.2f})."
        )

    bundles = build_bundle_suggestions(
        single_price_inr=recommended_price,
        supplier_price_inr=inputs.supplier_price_inr,
        shipping_cost_inr=ship,
        payment_gateway_fee_pct=fee_pct,
        cod_handling_cost_inr=cod,
        expected_return_rate=inputs.expected_return_rate,
        expected_ad_cost_inr=ad_cost,
        reverse_shipping_cost_inr=rev_ship,
        min_expected_profit_inr=min_profit,
    )

    return PricingRecommendation(
        recommended_selling_price_inr=recommended_price,
        raw_target_price_inr=raw_target_price,
        break_even_price_inr=break_even_price,
        min_viable_price_inr=min_viable_price,
        min_expected_profit_inr=round(min_profit, 2),
        recommend_listing=recommend_listing,
        rejection_reason=rejection_reason,
        margin_inr=breakdown.gross_margin_inr,
        margin_pct=breakdown.gross_margin_pct,
        expected_profit_inr=breakdown.expected_profit_inr,
        breakdown=breakdown,
        competitor_min_inr=comp_min,
        competitor_max_inr=comp_max,
        competitor_positioning=positioning,
        bundle_suggestions=bundles,
    )
