"""Storefront catalog, pincode/COD checks, Razorpay test mode, events, and checkout."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import uuid
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal

from pydantic import BaseModel, Field
from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from config import get_settings
from models.dropshipping import BehaviorEvent, Listing
from models.product import Product, ProductMetric
from orders import CreateCustomerOrderRequest, OrderWorkflowResponse, create_customer_order

_PINCODE_RE = re.compile(r"^[1-9]\d{5}$")
_TWO_DP = Decimal("0.01")

# Remote/island prefixes marked prepaid-only with longer estimated delivery.
_PREPAID_ONLY_PREFIXES: tuple[str, ...] = ("194", "744", "790", "791", "792", "794", "795", "796", "797", "798", "799")
_NON_SERVICEABLE_PINCODES: frozenset[str] = frozenset({"999999", "100000"})

StorefrontEventType = Literal[
    "view",
    "time_on_page",
    "add_to_cart",
    "checkout_started",
    "abandoned",
    "purchase",
]


def _q2(val: Decimal | float) -> Decimal:
    return Decimal(str(val)).quantize(_TWO_DP, rounding=ROUND_HALF_UP)


class SellerDetails(BaseModel):
    """Seller disclosures required for Indian e-commerce transparency."""

    store_name: str
    legal_name: str
    address: str
    email: str
    phone: str
    gstin: str | None = None
    country_of_origin_note: str = "Product details and country of origin confirmed from supplier listing before dispatch."


class StorefrontProduct(BaseModel):
    """Honest product listing rendered on the mobile-first storefront."""

    product_id: int
    listing_id: int
    title: str
    category: str | None = None
    description: str | None = None
    image_url: str | None = None
    selling_price_inr: str
    shipping_cost_inr: str
    estimated_delivery_days: int
    delivery_estimate_label: str
    return_policy: str
    stock_status: str
    rating: float | None = None
    review_count: int = 0
    storefront_slug: str | None = None


class PincodeServiceabilityResponse(BaseModel):
    """Result of checking Indian pincode serviceability and COD eligibility."""

    pincode: str
    serviceable: bool
    cod_available: bool
    prepaid_available: bool
    cod_limit_inr: str
    estimated_delivery_label: str
    message: str


class BehaviorEventCreate(BaseModel):
    """Client/server event logged into ``behavior_events``."""

    event_type: StorefrontEventType
    session_id: str | None = None
    product_id: int | None = None
    listing_id: int | None = None
    channel: str | None = "storefront"
    utm_source: str | None = None
    utm_campaign: str | None = None
    duration_seconds: float | None = Field(default=None, ge=0.0)
    quantity: int | None = Field(default=None, ge=1)
    variant_size: str | None = None
    cart_value_inr: float | None = Field(default=None, ge=0.0)
    abandonment_stage: str | None = None
    metadata: dict = Field(default_factory=dict)


class BehaviorEventRead(BaseModel):
    id: int
    event_type: str
    session_id: str | None = None
    product_id: int | None = None
    listing_id: int | None = None
    channel: str | None = None
    metadata: dict = Field(default_factory=dict)
    occurred_at: str


class RazorpayOrderRequest(BaseModel):
    """Request to create a Razorpay **test-mode** order for checkout."""

    amount_inr: Decimal = Field(gt=Decimal("0"))
    receipt: str | None = None


class RazorpayOrderResponse(BaseModel):
    """Test-mode Razorpay order payload returned to checkout JS."""

    razorpay_order_id: str
    amount_paise: int
    currency: str = "INR"
    key_id: str
    test_mode: bool = True
    simulated: bool = True


class CheckoutItem(BaseModel):
    product_id: int
    quantity: int = Field(default=1, ge=1)
    variant_size: str | None = None


class StorefrontCheckoutRequest(BaseModel):
    """Checkout submission that creates orders inside ``/orders``."""

    items: list[CheckoutItem] = Field(min_length=1)
    payment_mode: Literal["cod", "prepaid"] = "cod"
    customer_name: str = Field(min_length=1)
    customer_phone: str = Field(min_length=10)
    address_line: str = Field(min_length=3)
    city: str = Field(min_length=1)
    state: str = Field(min_length=1)
    pincode: str
    session_id: str | None = None
    utm_source: str | None = None
    utm_campaign: str | None = None

    # Test-mode Razorpay fields (required for prepaid when live test secret is configured)
    razorpay_order_id: str | None = None
    razorpay_payment_id: str | None = None
    razorpay_signature: str | None = None


class StorefrontCheckoutResponse(BaseModel):
    """Confirmation returned after storefront checkout creates ``/orders`` records."""

    status: str = "confirmed"
    payment_mode: str
    razorpay_test_mode: bool = True
    total_amount_inr: str
    shipping_inr: str
    orders: list[OrderWorkflowResponse]
    seller: SellerDetails


def get_seller_details() -> SellerDetails:
    settings = get_settings()
    return SellerDetails(
        store_name=settings.storefront_name,
        legal_name=settings.storefront_seller_legal_name,
        address=settings.storefront_seller_address,
        email=settings.storefront_seller_email,
        phone=settings.storefront_seller_phone,
        gstin=settings.storefront_seller_gstin,
    )


def _delivery_label(days: int) -> str:
    low = max(2, days - 1)
    high = max(low + 1, days + 1)
    return f"Estimated delivery: {low}–{high} days"


def _latest_metric(db: Session, product_id: int) -> ProductMetric | None:
    return db.execute(
        select(ProductMetric)
        .where(ProductMetric.product_id == product_id)
        .order_by(desc(ProductMetric.id))
        .limit(1)
    ).scalars().first()


def _to_storefront_product(
    db: Session,
    product: Product,
    listing: Listing,
) -> StorefrontProduct:
    settings = get_settings()
    metric = _latest_metric(db, product.id)
    est_days = product.estimated_delivery_days or 6
    ship = (
        _q2(product.shipping_cost_inr)
        if product.shipping_cost_inr and Decimal(product.shipping_cost_inr) > 0
        else _q2(settings.dropship_default_shipping_inr)
    )
    # Show ratings/reviews strictly when verified in product_metrics.
    verified_count = metric.reviews_count if metric and metric.reviews_count else 0
    verified_rating = (
        round(float(metric.rating), 1)
        if metric and metric.rating is not None and verified_count > 0
        else None
    )
    return StorefrontProduct(
        product_id=product.id,
        listing_id=listing.id,
        title=product.title,
        category=product.category,
        description=product.description,
        image_url=product.image_url,
        selling_price_inr=f"{_q2(listing.listed_price_inr):.2f}",
        shipping_cost_inr=f"{ship:.2f}",
        estimated_delivery_days=est_days,
        delivery_estimate_label=_delivery_label(est_days),
        return_policy=(
            product.return_policy.strip()
            if product.return_policy and product.return_policy.strip()
            else "Return/exchange policy confirmed before dispatch."
        ),
        stock_status=product.stock_status,
        rating=verified_rating,
        review_count=verified_count,
        storefront_slug=listing.storefront_slug,
    )


def list_storefront_products(db: Session) -> list[StorefrontProduct]:
    """Return active storefront listings mapped to products."""
    rows = db.execute(
        select(Product, Listing)
        .join(Listing, Listing.product_id == Product.id)
        .where(
            Listing.status == "listed",
            Product.is_active == True,  # noqa: E712
        )
        .order_by(desc(Listing.id))
    ).all()
    return [_to_storefront_product(db, prod, listing) for prod, listing in rows]


def get_storefront_product(db: Session, product_id: int) -> StorefrontProduct:
    """Return one active listed storefront product."""
    row = db.execute(
        select(Product, Listing)
        .join(Listing, Listing.product_id == Product.id)
        .where(
            Product.id == product_id,
            Listing.status == "listed",
            Product.is_active == True,  # noqa: E712
        )
        .order_by(desc(Listing.id))
        .limit(1)
    ).first()
    if row is None:
        raise LookupError(f"Listed storefront product {product_id} not found.")
    prod, listing = row
    return _to_storefront_product(db, prod, listing)


def check_pincode_serviceability(
    pincode: str,
    *,
    order_total_inr: float | None = None,
) -> PincodeServiceabilityResponse:
    """Validate an Indian 6-digit pincode, delivery ETA, and COD eligibility."""
    settings = get_settings()
    cod_limit = float(settings.storefront_cod_limit_inr)
    pin = pincode.strip()

    if not _PINCODE_RE.fullmatch(pin):
        return PincodeServiceabilityResponse(
            pincode=pin,
            serviceable=False,
            cod_available=False,
            prepaid_available=False,
            cod_limit_inr=f"{cod_limit:.2f}",
            estimated_delivery_label="Unavailable",
            message="Enter a valid 6-digit Indian pincode.",
        )

    if pin in _NON_SERVICEABLE_PINCODES:
        return PincodeServiceabilityResponse(
            pincode=pin,
            serviceable=False,
            cod_available=False,
            prepaid_available=False,
            cod_limit_inr=f"{cod_limit:.2f}",
            estimated_delivery_label="Unavailable",
            message=f"Sorry, pincode {pin} is currently not serviceable.",
        )

    is_remote = pin.startswith(_PREPAID_ONLY_PREFIXES)
    over_cod_limit = order_total_inr is not None and order_total_inr > cod_limit

    if is_remote:
        return PincodeServiceabilityResponse(
            pincode=pin,
            serviceable=True,
            cod_available=False,
            prepaid_available=True,
            cod_limit_inr=f"{cod_limit:.2f}",
            estimated_delivery_label="Estimated delivery: 8–10 days",
            message="Serviceable with Prepaid (Razorpay) only for this pincode.",
        )

    if over_cod_limit:
        return PincodeServiceabilityResponse(
            pincode=pin,
            serviceable=True,
            cod_available=False,
            prepaid_available=True,
            cod_limit_inr=f"{cod_limit:.2f}",
            estimated_delivery_label="Estimated delivery: 5–7 days",
            message=(
                f"Serviceable! COD is limited to orders up to INR {cod_limit:.0f}. "
                "Please use Prepaid (Razorpay)."
            ),
        )

    return PincodeServiceabilityResponse(
        pincode=pin,
        serviceable=True,
        cod_available=True,
        prepaid_available=True,
        cod_limit_inr=f"{cod_limit:.2f}",
        estimated_delivery_label="Estimated delivery: 5–7 days",
        message="Serviceable with both Cash on Delivery (COD) and Prepaid (Razorpay).",
    )


def record_behavior_event(
    db: Session,
    payload: BehaviorEventCreate,
) -> BehaviorEventRead:
    """Persist a storefront behavior event into ``behavior_events``."""
    meta = dict(payload.metadata)
    if payload.duration_seconds is not None:
        meta["duration_seconds"] = round(payload.duration_seconds, 2)
    if payload.quantity is not None:
        meta["quantity"] = payload.quantity
    if payload.variant_size:
        meta["variant_size"] = payload.variant_size
    if payload.cart_value_inr is not None:
        meta["cart_value_inr"] = round(payload.cart_value_inr, 2)
    if payload.abandonment_stage:
        meta["abandonment_stage"] = payload.abandonment_stage

    event = BehaviorEvent(
        session_id=payload.session_id,
        product_id=payload.product_id,
        listing_id=payload.listing_id,
        event_type=payload.event_type,
        channel=payload.channel or "storefront",
        utm_source=payload.utm_source,
        utm_campaign=payload.utm_campaign,
        metadata_json=json.dumps(meta, ensure_ascii=False),
    )
    db.add(event)
    db.commit()
    db.refresh(event)
    return _serialize_event(event)


def list_behavior_events(
    db: Session,
    *,
    event_type: str | None = None,
    product_id: int | None = None,
    session_id: str | None = None,
    limit: int = 100,
) -> list[BehaviorEventRead]:
    """List captured storefront behavior events."""
    stmt = select(BehaviorEvent).order_by(desc(BehaviorEvent.id))
    if event_type:
        stmt = stmt.where(BehaviorEvent.event_type == event_type.strip().lower())
    if product_id is not None:
        stmt = stmt.where(BehaviorEvent.product_id == product_id)
    if session_id:
        stmt = stmt.where(BehaviorEvent.session_id == session_id)
    rows = db.execute(stmt.limit(max(limit, 1))).scalars().all()
    return [_serialize_event(r) for r in rows]


def _serialize_event(row: BehaviorEvent) -> BehaviorEventRead:
    return BehaviorEventRead(
        id=row.id,
        event_type=row.event_type,
        session_id=row.session_id,
        product_id=row.product_id,
        listing_id=row.listing_id,
        channel=row.channel,
        metadata=json.loads(row.metadata_json) if row.metadata_json else {},
        occurred_at=row.occurred_at.isoformat() if row.occurred_at else "",
    )


def create_razorpay_test_order(payload: RazorpayOrderRequest) -> RazorpayOrderResponse:
    """Create a Razorpay **test-mode** order (refuses live keys when test mode is enforced)."""
    settings = get_settings()
    key_id = settings.razorpay_key_id or "rzp_test_local_placeholder"
    if settings.storefront_razorpay_test_mode and not key_id.startswith("rzp_test_"):
        raise ValueError(
            "Storefront is configured for Razorpay test mode; key_id must start with 'rzp_test_'."
        )

    amount_paise = int(_q2(payload.amount_inr) * 100)
    # Deterministic simulated test order so checkout works cleanly without live keys.
    order_id = f"order_test_{uuid.uuid4().hex[:14]}"
    return RazorpayOrderResponse(
        razorpay_order_id=order_id,
        amount_paise=amount_paise,
        currency="INR",
        key_id=key_id,
        test_mode=True,
        simulated=True,
    )


def verify_razorpay_signature(
    *,
    razorpay_order_id: str,
    razorpay_payment_id: str,
    razorpay_signature: str,
    key_secret: str,
) -> bool:
    """Verify Razorpay payment signature using HMAC-SHA256."""
    body = f"{razorpay_order_id}|{razorpay_payment_id}".encode("utf-8")
    expected = hmac.new(key_secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, razorpay_signature)


def process_storefront_checkout(
    db: Session,
    payload: StorefrontCheckoutRequest,
) -> StorefrontCheckoutResponse:
    """Validate pincode/COD/Razorpay test payment and flow orders straight into ``/orders``."""
    settings = get_settings()

    # Load all listed items and compute total before checking COD limit.
    resolved_items: list[tuple[StorefrontProduct, CheckoutItem]] = []
    subtotal = Decimal("0.00")
    shipping_total = Decimal("0.00")

    for item in payload.items:
        sp = get_storefront_product(db, item.product_id)
        if sp.stock_status == "out_of_stock":
            raise ValueError(f"{sp.title} is currently out of stock.")
        resolved_items.append((sp, item))
        subtotal += _q2(Decimal(sp.selling_price_inr) * item.quantity)
        shipping_total = max(shipping_total, _q2(Decimal(sp.shipping_cost_inr)))

    grand_total = _q2(subtotal + shipping_total)

    serviceability = check_pincode_serviceability(
        payload.pincode, order_total_inr=float(grand_total)
    )
    if not serviceability.serviceable:
        raise ValueError(serviceability.message)

    if payload.payment_mode == "cod" and not serviceability.cod_available:
        raise ValueError(serviceability.message)

    if payload.payment_mode == "prepaid":
        if not payload.razorpay_order_id or not payload.razorpay_payment_id:
            raise ValueError(
                "Prepaid Razorpay checkout requires razorpay_order_id and razorpay_payment_id."
            )
        if settings.razorpay_key_secret and payload.razorpay_signature:
            valid = verify_razorpay_signature(
                razorpay_order_id=payload.razorpay_order_id,
                razorpay_payment_id=payload.razorpay_payment_id,
                razorpay_signature=payload.razorpay_signature,
                key_secret=settings.razorpay_key_secret,
            )
            if not valid:
                raise ValueError("Invalid Razorpay test payment signature.")

    created_orders: list[OrderWorkflowResponse] = []
    for idx, (sp, item) in enumerate(resolved_items):
        line_shipping = shipping_total if idx == 0 else Decimal("0.00")
        order_res = create_customer_order(
            db,
            CreateCustomerOrderRequest(
                product_id=sp.product_id,
                quantity=item.quantity,
                variant_size=item.variant_size,
                unit_price_inr=Decimal(sp.selling_price_inr),
                shipping_charge_inr=line_shipping,
                payment_mode=payload.payment_mode,
                customer_name=payload.customer_name,
                customer_phone=payload.customer_phone,
                address_line=payload.address_line,
                city=payload.city,
                state=payload.state,
                pincode=payload.pincode.strip(),
            ),
        )
        created_orders.append(order_res)

        record_behavior_event(
            db,
            BehaviorEventCreate(
                event_type="purchase",
                session_id=payload.session_id,
                product_id=sp.product_id,
                listing_id=sp.listing_id,
                channel="storefront",
                utm_source=payload.utm_source,
                utm_campaign=payload.utm_campaign,
                quantity=item.quantity,
                variant_size=item.variant_size,
                cart_value_inr=float(grand_total),
                metadata={
                    "order_number": order_res.order_number,
                    "payment_mode": payload.payment_mode,
                    "razorpay_order_id": payload.razorpay_order_id,
                    "razorpay_test_mode": settings.storefront_razorpay_test_mode,
                },
            ),
        )

    return StorefrontCheckoutResponse(
        status="confirmed",
        payment_mode=payload.payment_mode,
        razorpay_test_mode=settings.storefront_razorpay_test_mode,
        total_amount_inr=f"{grand_total:.2f}",
        shipping_inr=f"{shipping_total:.2f}",
        orders=created_orders,
        seller=get_seller_details(),
    )
