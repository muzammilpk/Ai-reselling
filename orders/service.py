"""Storefront order management, manual supplier fulfillment, shipments, and returns.

Safety policy:
    This module NEVER automates purchases on Meesho or any supplier platform.
    When a customer places an order on your storefront, it generates a manual
    supplier-order task with a copy-ready fulfillment package, runs a pre-placement
    price/stock re-check against the latest recorded supplier data, and lets you
    enter the supplier order ID and tracking number after placing it manually.
"""

from __future__ import annotations

import json
import uuid
from datetime import date, datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal

from pydantic import BaseModel, Field, model_validator
from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from config import get_settings
from models.customer import Customer
from models.dropshipping import (
    AIDecisionLog,
    Listing,
    OrderItem,
    ReturnRecord,
    Shipment,
    Supplier,
    SupplierOrder,
)
from models.order import Order
from models.product import Product
from services.suppliers import get_supplier_adapter

_TWO_DP = Decimal("0.01")

PaymentMode = Literal["cod", "prepaid"]
ShipmentStatus = Literal[
    "pending", "in_transit", "out_for_delivery", "delivered", "rto", "failed"
]
ReturnType = Literal["customer_return", "rto", "damaged", "wrong_item"]
ReturnStatus = Literal[
    "requested", "approved", "in_transit", "received", "refunded", "rejected"
]
LossBearer = Literal["seller", "supplier", "courier", "customer", "shared"]

_DEFAULT_SELLER_LOSS_SHARE: dict[LossBearer, float] = {
    "seller": 100.0,
    "supplier": 0.0,
    "courier": 0.0,
    "customer": 0.0,
    "shared": 50.0,
}


class CreateCustomerOrderRequest(BaseModel):
    """Storefront customer order input."""

    product_id: int
    quantity: int = Field(default=1, ge=1)
    variant_size: str | None = None
    unit_price_inr: Decimal | None = Field(default=None, gt=Decimal("0"))
    shipping_charge_inr: Decimal | None = Field(default=None, ge=Decimal("0"))
    customer_payment_inr: Decimal | None = Field(default=None, ge=Decimal("0"))
    payment_mode: PaymentMode = "cod"
    payment_fee_pct: float | None = Field(default=None, ge=0.0, lt=50.0)
    cod_handling_cost_inr: Decimal | None = Field(default=None, ge=Decimal("0"))
    ad_cost_inr: Decimal | None = Field(default=None, ge=Decimal("0"))
    supplier_code: str = "meesho"

    # Customer details (provide customer_id OR customer fields)
    customer_id: int | None = None
    customer_name: str | None = None
    customer_phone: str | None = None
    address_line: str | None = None
    city: str | None = None
    state: str | None = None
    pincode: str | None = None

    @model_validator(mode="after")
    def _check_customer_info(self) -> "CreateCustomerOrderRequest":
        if self.customer_id is None and not (
            self.customer_phone and self.customer_phone.strip()
        ):
            raise ValueError("Provide either customer_id or customer_phone.")
        return self


class SupplierOrderPackage(BaseModel):
    """Copy-ready manual order package for placing on the supplier platform."""

    supplier_code: str
    product_link: str | None = None
    product_title: str
    variant_size: str | None = None
    quantity: int
    customer_name: str
    customer_phone: str
    full_address: str
    pincode: str
    copy_text: str
    manual_placement_only: bool = True


class PrePlacementCheckResult(BaseModel):
    """Latest supplier price & stock re-check before manually placing an order."""

    order_id: int
    supplier_code: str
    safe_to_place: bool
    margin_dropped: bool
    negative_margin: bool
    original_supplier_unit_price_inr: str
    latest_supplier_unit_price_inr: str
    original_margin_inr: str
    latest_margin_inr: str
    stock_status: str
    estimated_delivery_days: int | None = None
    warnings: list[str] = Field(default_factory=list)


class MarkSupplierOrderPlacedRequest(BaseModel):
    """Manual fulfillment entry after placing the order on the supplier site."""

    supplier_order_id: str = Field(min_length=1)
    tracking_number: str | None = None
    carrier: str | None = None
    estimated_delivery_date: date | None = None
    actual_supplier_cost_inr: Decimal | None = Field(default=None, gt=Decimal("0"))
    actual_shipping_cost_inr: Decimal | None = Field(default=None, ge=Decimal("0"))


class ShipmentUpdateRequest(BaseModel):
    """Update carrier/tracking and shipment status."""

    status: ShipmentStatus
    tracking_number: str | None = None
    carrier: str | None = None
    estimated_delivery_date: date | None = None


class RecordReturnRequest(BaseModel):
    """Record a customer return, RTO, damaged, or wrong-item claim."""

    return_type: ReturnType = "customer_return"
    reason: str = Field(min_length=1)
    status: ReturnStatus = "requested"
    refund_amount_inr: Decimal = Field(default=Decimal("0.00"), ge=Decimal("0"))
    reverse_shipping_cost_inr: Decimal = Field(default=Decimal("0.00"), ge=Decimal("0"))
    loss_bearer: LossBearer = "seller"
    seller_loss_share_pct: float | None = Field(default=None, ge=0.0, le=100.0)


class ShipmentRead(BaseModel):
    id: int
    status: str
    carrier: str | None = None
    tracking_number: str | None = None
    estimated_delivery_date: date | None = None
    shipped_at: str | None = None
    delivered_at: str | None = None


class ReturnRead(BaseModel):
    id: int
    return_type: str
    reason: str | None = None
    status: str
    refund_amount_inr: str
    reverse_shipping_cost_inr: str
    loss_bearer: str
    seller_loss_share_pct: float
    seller_loss_inr: str


class TrueProfitBreakdown(BaseModel):
    """Realized profit per order after supplier cost, fees, ad cost, and seller return loss."""

    order_id: int
    order_number: str
    customer_payment_inr: str
    supplier_cost_inr: str
    payment_fee_inr: str
    cod_handling_cost_inr: str
    ad_cost_inr: str
    gross_return_amount_inr: str
    return_loss_borne_by_seller_inr: str
    true_profit_inr: str


class SupplierOrderTaskRead(BaseModel):
    id: int
    supplier_code: str
    status: str
    external_order_id: str | None = None
    supplier_cost_inr: str
    shipping_cost_inr: str
    placed_at: str | None = None
    manual_placement_only: bool = True


class OrderWorkflowResponse(BaseModel):
    """Full order fulfillment view with supplier task, copy package, warnings, and true profit."""

    id: int
    order_number: str
    status: str
    payment_mode: str
    product_id: int
    product_title: str
    variant_size: str | None = None
    quantity: int
    unit_price_inr: str
    customer_payment_inr: str
    supplier_order_task: SupplierOrderTaskRead | None = None
    copy_ready_package: SupplierOrderPackage
    pre_placement_check: PrePlacementCheckResult
    shipment: ShipmentRead | None = None
    returns: list[ReturnRead] = Field(default_factory=list)
    true_profit: TrueProfitBreakdown


def _q2(val: Decimal | float) -> Decimal:
    return Decimal(str(val)).quantize(_TWO_DP, rounding=ROUND_HALF_UP)


def _format_full_address(
    address_line: str | None,
    city: str | None,
    state: str | None,
    pincode: str | None,
) -> str:
    parts = [p.strip() for p in (address_line, city, state) if p and p.strip()]
    base = ", ".join(parts)
    pin = (pincode or "").strip()
    if pin and pin not in base:
        return f"{base} - {pin}" if base else pin
    return base


def _ensure_supplier(db: Session, supplier_code: str) -> Supplier:
    code = supplier_code.strip().lower()
    adapter = get_supplier_adapter(code)
    supplier = db.execute(
        select(Supplier).where(Supplier.code == code)
    ).scalars().first()
    if supplier is not None:
        return supplier
    supplier = Supplier(
        code=adapter.supplier_code,
        name=adapter.supplier_name,
        adapter_type=adapter.adapter_type,
        is_active=True,
    )
    db.add(supplier)
    db.flush()
    return supplier


def _resolve_customer(db: Session, payload: CreateCustomerOrderRequest) -> Customer:
    if payload.customer_id is not None:
        customer = db.get(Customer, payload.customer_id)
        if customer is None:
            raise LookupError(f"Customer {payload.customer_id} not found.")
        return customer

    phone = (payload.customer_phone or "").strip()
    existing = db.execute(
        select(Customer).where(Customer.phone == phone)
    ).scalars().first()
    if existing is not None:
        if payload.customer_name and not existing.name:
            existing.name = payload.customer_name.strip()
        if payload.address_line:
            existing.address_line = payload.address_line.strip()
        if payload.city:
            existing.city = payload.city.strip()
        if payload.state:
            existing.state = payload.state.strip()
        if payload.pincode:
            existing.pincode = payload.pincode.strip()
        return existing

    customer = Customer(
        name=(payload.customer_name or "").strip() or None,
        phone=phone,
        channel="storefront",
        address_line=(payload.address_line or "").strip() or None,
        city=(payload.city or "").strip() or None,
        state=(payload.state or "").strip() or None,
        pincode=(payload.pincode or "").strip() or None,
    )
    db.add(customer)
    db.flush()
    return customer


def build_copy_ready_package(
    *,
    order: Order,
    product: Product,
    customer: Customer,
    supplier_code: str,
    listing: Listing | None = None,
) -> SupplierOrderPackage:
    """Build a copy-paste-ready fulfillment block for manual supplier ordering."""
    product_link = product.meesho_url or (listing.storefront_url if listing else None)
    name = customer.name or "N/A"
    phone = customer.phone or "N/A"
    pincode = customer.pincode or "N/A"
    full_address = (
        order.shipping_address
        or _format_full_address(
            customer.address_line, customer.city, customer.state, customer.pincode
        )
        or "N/A"
    )
    variant_label = order.variant_size or "Standard"
    copy_lines = [
        f"SUPPLIER ORDER TASK ({supplier_code.upper()} - MANUAL ONLY)",
        f"Order #: {order.order_number}",
        f"Product: {product.title}",
        f"Product Link: {product_link or 'N/A'}",
        f"Variant/Size: {variant_label}",
        f"Quantity: {order.quantity}",
        f"Customer: {name}",
        f"Phone: {phone}",
        f"Address: {full_address}",
        f"Pincode: {pincode}",
    ]
    return SupplierOrderPackage(
        supplier_code=supplier_code,
        product_link=product_link,
        product_title=product.title,
        variant_size=order.variant_size,
        quantity=order.quantity,
        customer_name=name,
        customer_phone=phone,
        full_address=full_address,
        pincode=pincode,
        copy_text="\n".join(copy_lines),
        manual_placement_only=True,
    )


def _get_supplier_order_for_order(db: Session, order_id: int) -> SupplierOrder | None:
    return db.execute(
        select(SupplierOrder)
        .where(SupplierOrder.order_id == order_id)
        .order_by(desc(SupplierOrder.id))
        .limit(1)
    ).scalars().first()


def _get_shipment_for_order(db: Session, order_id: int) -> Shipment | None:
    return db.execute(
        select(Shipment)
        .where(Shipment.order_id == order_id)
        .order_by(desc(Shipment.id))
        .limit(1)
    ).scalars().first()


def pre_placement_check(
    db: Session,
    order_id: int,
    *,
    log_warning: bool = False,
) -> PrePlacementCheckResult:
    """Re-check latest supplier price & stock before manually placing the order."""
    order = db.get(Order, order_id)
    if order is None:
        raise LookupError(f"Order {order_id} not found.")

    sup_order = _get_supplier_order_for_order(db, order.id)
    supplier_code = "meesho"
    if sup_order is not None:
        supplier = db.get(Supplier, sup_order.supplier_id)
        if supplier is not None:
            supplier_code = supplier.code

    adapter = get_supplier_adapter(supplier_code)
    price_info = adapter.check_price(db, order.product_id)
    stock_info = adapter.check_stock(db, order.product_id)

    orig_unit_cost = _q2(order.cost_price_inr)
    latest_unit_cost = (
        _q2(price_info.current_price_inr)
        if price_info.current_price_inr is not None
        else orig_unit_cost
    )
    customer_payment = _q2(
        order.customer_payment_inr
        if order.customer_payment_inr is not None
        else order.total_amount_inr
    )
    fixed_order_costs = (
        _q2(order.shipping_charge_inr)
        + _q2(order.payment_fee_inr)
        + _q2(order.cod_handling_cost_inr)
        + _q2(order.ad_cost_inr)
    )
    orig_margin = _q2(customer_payment - (orig_unit_cost * order.quantity) - fixed_order_costs)
    latest_margin = _q2(
        customer_payment - (latest_unit_cost * order.quantity) - fixed_order_costs
    )

    warnings: list[str] = []
    margin_dropped = latest_margin < orig_margin
    negative_margin = latest_margin < Decimal("0.00")

    if stock_info.stock_status == "out_of_stock":
        warnings.append("Supplier stock is OUT OF STOCK. Do not place until restocked.")
    elif stock_info.stock_status == "low_stock":
        warnings.append("Supplier stock is LOW STOCK. Confirm availability before placing.")

    if margin_dropped:
        warnings.append(
            f"Supplier price rose from INR {orig_unit_cost:.2f} to INR {latest_unit_cost:.2f}; "
            f"net margin dropped from INR {orig_margin:.2f} to INR {latest_margin:.2f}."
        )
    if negative_margin:
        warnings.append(
            f"WARNING: Margin has turned NEGATIVE (INR {latest_margin:.2f}). "
            "Review or cancel before placing on supplier platform."
        )

    safe_to_place = (
        stock_info.stock_status != "out_of_stock" and not negative_margin
    )

    if log_warning and warnings:
        db.add(
            AIDecisionLog(
                module="orders",
                decision_type="pre_placement_warning",
                entity_type="order",
                entity_id=order.id,
                model_name=adapter.adapter_type,
                summary=" | ".join(warnings),
                output_json=json.dumps(
                    {
                        "original_margin_inr": f"{orig_margin:.2f}",
                        "latest_margin_inr": f"{latest_margin:.2f}",
                        "stock_status": stock_info.stock_status,
                        "safe_to_place": safe_to_place,
                    }
                ),
            )
        )
        db.commit()

    return PrePlacementCheckResult(
        order_id=order.id,
        supplier_code=supplier_code,
        safe_to_place=safe_to_place,
        margin_dropped=margin_dropped,
        negative_margin=negative_margin,
        original_supplier_unit_price_inr=f"{orig_unit_cost:.2f}",
        latest_supplier_unit_price_inr=f"{latest_unit_cost:.2f}",
        original_margin_inr=f"{orig_margin:.2f}",
        latest_margin_inr=f"{latest_margin:.2f}",
        stock_status=stock_info.stock_status,
        estimated_delivery_days=stock_info.estimated_delivery_days,
        warnings=warnings,
    )


def compute_true_order_profit(db: Session, order_id: int) -> TrueProfitBreakdown:
    """Compute true realized profit after supplier cost, fees, ad cost, and seller return loss."""
    order = db.get(Order, order_id)
    if order is None:
        raise LookupError(f"Order {order_id} not found.")

    sup_order = _get_supplier_order_for_order(db, order.id)
    customer_payment = _q2(
        order.customer_payment_inr
        if order.customer_payment_inr is not None
        else order.total_amount_inr
    )

    if sup_order is not None:
        supplier_cost = _q2(sup_order.supplier_cost_inr) + _q2(
            sup_order.shipping_cost_inr
        )
    else:
        supplier_cost = _q2(order.cost_price_inr) * order.quantity + _q2(
            order.shipping_charge_inr
        )

    payment_fee = _q2(order.payment_fee_inr)
    cod_cost = _q2(order.cod_handling_cost_inr)
    ad_cost = _q2(order.ad_cost_inr)

    return_rows = db.execute(
        select(ReturnRecord).where(ReturnRecord.order_id == order.id)
    ).scalars().all()

    gross_return = Decimal("0.00")
    seller_return_loss = Decimal("0.00")
    for ret in return_rows:
        if ret.status == "rejected":
            continue
        row_total = _q2(ret.refund_amount_inr) + _q2(ret.reverse_shipping_cost_inr)
        gross_return += row_total
        share = Decimal(str(ret.seller_loss_share_pct)) / Decimal("100")
        seller_return_loss += _q2(row_total * share)

    true_profit = _q2(
        customer_payment
        - supplier_cost
        - payment_fee
        - cod_cost
        - ad_cost
        - seller_return_loss
    )
    return TrueProfitBreakdown(
        order_id=order.id,
        order_number=order.order_number,
        customer_payment_inr=f"{customer_payment:.2f}",
        supplier_cost_inr=f"{supplier_cost:.2f}",
        payment_fee_inr=f"{payment_fee:.2f}",
        cod_handling_cost_inr=f"{cod_cost:.2f}",
        ad_cost_inr=f"{ad_cost:.2f}",
        gross_return_amount_inr=f"{gross_return:.2f}",
        return_loss_borne_by_seller_inr=f"{seller_return_loss:.2f}",
        true_profit_inr=f"{true_profit:.2f}",
    )


def _serialize_order_workflow(db: Session, order: Order) -> OrderWorkflowResponse:
    product = db.get(Product, order.product_id)
    customer = db.get(Customer, order.customer_id)
    assert product is not None and customer is not None

    sup_order = _get_supplier_order_for_order(db, order.id)
    supplier_code = "meesho"
    sup_read: SupplierOrderTaskRead | None = None
    if sup_order is not None:
        supplier = db.get(Supplier, sup_order.supplier_id)
        supplier_code = supplier.code if supplier else "meesho"
        sup_read = SupplierOrderTaskRead(
            id=sup_order.id,
            supplier_code=supplier_code,
            status=sup_order.status,
            external_order_id=sup_order.external_order_id,
            supplier_cost_inr=f"{_q2(sup_order.supplier_cost_inr):.2f}",
            shipping_cost_inr=f"{_q2(sup_order.shipping_cost_inr):.2f}",
            placed_at=sup_order.placed_at.isoformat() if sup_order.placed_at else None,
            manual_placement_only=True,
        )

    listing = db.execute(
        select(Listing).where(
            Listing.product_id == product.id,
            Listing.status == "listed",
        )
    ).scalars().first()

    copy_pkg = build_copy_ready_package(
        order=order,
        product=product,
        customer=customer,
        supplier_code=supplier_code,
        listing=listing,
    )
    check = pre_placement_check(db, order.id, log_warning=False)

    shipment = _get_shipment_for_order(db, order.id)
    ship_read = (
        ShipmentRead(
            id=shipment.id,
            status=shipment.status,
            carrier=shipment.carrier,
            tracking_number=shipment.tracking_number,
            estimated_delivery_date=shipment.estimated_delivery_date,
            shipped_at=shipment.shipped_at.isoformat() if shipment.shipped_at else None,
            delivered_at=(
                shipment.delivered_at.isoformat() if shipment.delivered_at else None
            ),
        )
        if shipment
        else None
    )

    ret_rows = db.execute(
        select(ReturnRecord)
        .where(ReturnRecord.order_id == order.id)
        .order_by(ReturnRecord.id)
    ).scalars().all()
    ret_reads: list[ReturnRead] = []
    for r in ret_rows:
        total_ret = _q2(r.refund_amount_inr) + _q2(r.reverse_shipping_cost_inr)
        s_loss = (
            _q2(total_ret * (Decimal(str(r.seller_loss_share_pct)) / Decimal("100")))
            if r.status != "rejected"
            else Decimal("0.00")
        )
        ret_reads.append(
            ReturnRead(
                id=r.id,
                return_type=r.return_type,
                reason=r.reason,
                status=r.status,
                refund_amount_inr=f"{_q2(r.refund_amount_inr):.2f}",
                reverse_shipping_cost_inr=f"{_q2(r.reverse_shipping_cost_inr):.2f}",
                loss_bearer=r.loss_bearer,
                seller_loss_share_pct=r.seller_loss_share_pct,
                seller_loss_inr=f"{s_loss:.2f}",
            )
        )

    profit = compute_true_order_profit(db, order.id)
    cust_payment = _q2(
        order.customer_payment_inr
        if order.customer_payment_inr is not None
        else order.total_amount_inr
    )

    return OrderWorkflowResponse(
        id=order.id,
        order_number=order.order_number,
        status=order.status,
        payment_mode=order.payment_mode,
        product_id=product.id,
        product_title=product.title,
        variant_size=order.variant_size,
        quantity=order.quantity,
        unit_price_inr=f"{_q2(order.unit_price_inr):.2f}",
        customer_payment_inr=f"{cust_payment:.2f}",
        supplier_order_task=sup_read,
        copy_ready_package=copy_pkg,
        pre_placement_check=check,
        shipment=ship_read,
        returns=ret_reads,
        true_profit=profit,
    )


def create_customer_order(
    db: Session,
    payload: CreateCustomerOrderRequest,
) -> OrderWorkflowResponse:
    """Create a storefront order, manual supplier-order task, and initial shipment."""
    settings = get_settings()
    product = db.get(Product, payload.product_id)
    if product is None:
        raise LookupError(f"Product {payload.product_id} not found.")

    supplier = _ensure_supplier(db, payload.supplier_code)
    customer = _resolve_customer(db, payload)

    unit_price = _q2(
        payload.unit_price_inr
        if payload.unit_price_inr is not None
        else product.selling_price_inr
    )
    unit_cost = _q2(product.cost_price_inr)
    shipping_charge = _q2(
        payload.shipping_charge_inr
        if payload.shipping_charge_inr is not None
        else (
            product.shipping_cost_inr
            if product.shipping_cost_inr and Decimal(product.shipping_cost_inr) > 0
            else settings.dropship_default_shipping_inr
        )
    )
    subtotal = _q2(unit_price * payload.quantity)
    total_amount = _q2(subtotal + shipping_charge)
    customer_payment = _q2(
        payload.customer_payment_inr
        if payload.customer_payment_inr is not None
        else total_amount
    )
    fee_pct = (
        payload.payment_fee_pct
        if payload.payment_fee_pct is not None
        else settings.dropship_payment_fee_pct
    )
    payment_fee = _q2(customer_payment * (Decimal(str(fee_pct)) / Decimal("100")))
    cod_cost = (
        _q2(
            payload.cod_handling_cost_inr
            if payload.cod_handling_cost_inr is not None
            else settings.dropship_cod_handling_cost_inr
        )
        if payload.payment_mode == "cod"
        else Decimal("0.00")
    )
    ad_cost = _q2(
        payload.ad_cost_inr
        if payload.ad_cost_inr is not None
        else settings.dropship_default_ad_cost_inr
    )
    supplier_total_cost = _q2(unit_cost * payload.quantity)
    net_margin = _q2(
        customer_payment
        - supplier_total_cost
        - shipping_charge
        - payment_fee
        - cod_cost
        - ad_cost
    )

    full_address = _format_full_address(
        payload.address_line or customer.address_line,
        payload.city or customer.city,
        payload.state or customer.state,
        payload.pincode or customer.pincode,
    )
    order_number = f"ORD-{uuid.uuid4().hex[:10].upper()}"

    order = Order(
        order_number=order_number,
        customer_id=customer.id,
        product_id=product.id,
        quantity=payload.quantity,
        variant_size=(payload.variant_size or "").strip() or None,
        unit_price_inr=unit_price,
        cost_price_inr=unit_cost,
        shipping_charge_inr=shipping_charge,
        payment_fee_inr=payment_fee,
        cod_handling_cost_inr=cod_cost,
        ad_cost_inr=ad_cost,
        customer_payment_inr=customer_payment,
        total_amount_inr=total_amount,
        margin_inr=net_margin,
        payment_mode=payload.payment_mode,
        status="pending",
        shipping_address=full_address or None,
    )
    db.add(order)
    db.flush()

    listing = db.execute(
        select(Listing).where(
            Listing.product_id == product.id,
            Listing.status == "listed",
        )
    ).scalars().first()

    db.add(
        OrderItem(
            order_id=order.id,
            product_id=product.id,
            listing_id=listing.id if listing else None,
            quantity=payload.quantity,
            unit_price_inr=unit_price,
            supplier_cost_inr=unit_cost,
            line_total_inr=subtotal,
            line_margin_inr=_q2(subtotal - supplier_total_cost),
        )
    )
    sup_order = SupplierOrder(
        order_id=order.id,
        supplier_id=supplier.id,
        supplier_cost_inr=supplier_total_cost,
        shipping_cost_inr=shipping_charge,
        status="pending_placement",
        customer_shipping_address=full_address or "N/A",
    )
    db.add(sup_order)
    db.flush()

    db.add(
        Shipment(
            order_id=order.id,
            supplier_order_id=sup_order.id,
            status="pending",
        )
    )
    db.commit()
    db.refresh(order)

    # Run and audit any pre-placement warnings immediately.
    pre_placement_check(db, order.id, log_warning=True)
    return _serialize_order_workflow(db, order)


def mark_supplier_order_placed(
    db: Session,
    order_id: int,
    payload: MarkSupplierOrderPlacedRequest,
) -> OrderWorkflowResponse:
    """Record the supplier order ID & tracking after manual placement on the supplier site."""
    order = db.get(Order, order_id)
    if order is None:
        raise LookupError(f"Order {order_id} not found.")
    sup_order = _get_supplier_order_for_order(db, order.id)
    if sup_order is None:
        raise LookupError(f"Supplier order task for order {order_id} not found.")

    sup_order.external_order_id = payload.supplier_order_id.strip()
    sup_order.status = "placed"
    sup_order.placed_at = datetime.now(timezone.utc)
    if payload.actual_supplier_cost_inr is not None:
        sup_order.supplier_cost_inr = _q2(payload.actual_supplier_cost_inr)
    if payload.actual_shipping_cost_inr is not None:
        sup_order.shipping_cost_inr = _q2(payload.actual_shipping_cost_inr)

    supplier = db.get(Supplier, sup_order.supplier_id)
    if supplier and supplier.code == "meesho":
        order.meesho_order_id = payload.supplier_order_id.strip()
    order.status = "placed_on_meesho" if (supplier and supplier.code == "meesho") else "confirmed"

    shipment = _get_shipment_for_order(db, order.id)
    if shipment is None:
        shipment = Shipment(order_id=order.id, supplier_order_id=sup_order.id)
        db.add(shipment)

    if payload.tracking_number:
        clean_tracking = payload.tracking_number.strip()
        shipment.tracking_number = clean_tracking
        order.tracking_number = clean_tracking
    if payload.carrier:
        shipment.carrier = payload.carrier.strip()
    if payload.estimated_delivery_date:
        shipment.estimated_delivery_date = payload.estimated_delivery_date

    db.commit()
    db.refresh(order)
    return _serialize_order_workflow(db, order)


def update_shipment_status(
    db: Session,
    order_id: int,
    payload: ShipmentUpdateRequest,
) -> OrderWorkflowResponse:
    """Update shipment tracking info and sync order / supplier order status."""
    order = db.get(Order, order_id)
    if order is None:
        raise LookupError(f"Order {order_id} not found.")
    sup_order = _get_supplier_order_for_order(db, order.id)
    shipment = _get_shipment_for_order(db, order.id)
    if shipment is None:
        shipment = Shipment(
            order_id=order.id,
            supplier_order_id=sup_order.id if sup_order else None,
        )
        db.add(shipment)

    now_utc = datetime.now(timezone.utc)
    shipment.status = payload.status
    if payload.tracking_number:
        clean_tracking = payload.tracking_number.strip()
        shipment.tracking_number = clean_tracking
        order.tracking_number = clean_tracking
    if payload.carrier:
        shipment.carrier = payload.carrier.strip()
    if payload.estimated_delivery_date:
        shipment.estimated_delivery_date = payload.estimated_delivery_date

    if payload.status in ("in_transit", "out_for_delivery"):
        if shipment.shipped_at is None:
            shipment.shipped_at = now_utc
        order.status = "shipped"
        if sup_order is not None:
            sup_order.status = "shipped"
    elif payload.status == "delivered":
        if shipment.shipped_at is None:
            shipment.shipped_at = now_utc
        shipment.delivered_at = now_utc
        order.status = "delivered"
        if sup_order is not None:
            sup_order.status = "delivered"
    elif payload.status == "rto":
        order.status = "rto"
        if sup_order is not None:
            sup_order.status = "rto"

    db.commit()
    db.refresh(order)
    return _serialize_order_workflow(db, order)


def record_order_return(
    db: Session,
    order_id: int,
    payload: RecordReturnRequest,
) -> OrderWorkflowResponse:
    """Record a return/RTO with reason, refund amount, and who bears the loss."""
    order = db.get(Order, order_id)
    if order is None:
        raise LookupError(f"Order {order_id} not found.")
    sup_order = _get_supplier_order_for_order(db, order.id)

    seller_share = (
        payload.seller_loss_share_pct
        if payload.seller_loss_share_pct is not None
        else _DEFAULT_SELLER_LOSS_SHARE[payload.loss_bearer]
    )

    ret = ReturnRecord(
        order_id=order.id,
        supplier_order_id=sup_order.id if sup_order else None,
        return_type=payload.return_type,
        reason=payload.reason.strip(),
        status=payload.status,
        refund_amount_inr=_q2(payload.refund_amount_inr),
        reverse_shipping_cost_inr=_q2(payload.reverse_shipping_cost_inr),
        loss_bearer=payload.loss_bearer,
        seller_loss_share_pct=seller_share,
        resolved_at=(
            datetime.now(timezone.utc)
            if payload.status in ("refunded", "rejected")
            else None
        ),
    )
    db.add(ret)

    if payload.status != "rejected":
        new_status = "rto" if payload.return_type == "rto" else "returned"
        order.status = new_status
        if sup_order is not None:
            sup_order.status = new_status

    db.commit()
    db.refresh(order)
    return _serialize_order_workflow(db, order)


def get_order_detail(db: Session, order_id: int) -> OrderWorkflowResponse:
    """Retrieve complete order fulfillment state and true profit breakdown."""
    order = db.get(Order, order_id)
    if order is None:
        raise LookupError(f"Order {order_id} not found.")
    return _serialize_order_workflow(db, order)


def list_orders(
    db: Session,
    *,
    status_filter: str | None = None,
    limit: int = 50,
) -> list[OrderWorkflowResponse]:
    """List storefront orders with optional status filter."""
    stmt = select(Order).order_by(desc(Order.ordered_at), desc(Order.id))
    if status_filter:
        stmt = stmt.where(Order.status == status_filter.strip().lower())
    rows = db.execute(stmt.limit(max(limit, 1))).scalars().all()
    return [_serialize_order_workflow(db, order) for order in rows]
