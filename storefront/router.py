"""FastAPI router for the mobile-first /storefront HTML pages and JSON APIs."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

from config import get_settings
from data.database import get_db
from storefront.service import (
    BehaviorEventCreate,
    BehaviorEventRead,
    PincodeServiceabilityResponse,
    RazorpayOrderRequest,
    RazorpayOrderResponse,
    StorefrontCheckoutRequest,
    StorefrontCheckoutResponse,
    StorefrontProduct,
    check_pincode_serviceability,
    create_razorpay_test_order,
    get_seller_details,
    get_storefront_product,
    list_behavior_events,
    list_storefront_products,
    process_storefront_checkout,
    record_behavior_event,
)
from storefront.templates import (
    render_cart_page,
    render_checkout_page,
    render_confirmation_page,
    render_listing_page,
    render_product_page,
)

router = APIRouter(prefix="/storefront", tags=["storefront"])


# --- Mobile-first HTML pages ---

@router.get("", response_class=HTMLResponse, include_in_schema=False)
def storefront_home(db: Session = Depends(get_db)) -> HTMLResponse:
    settings = get_settings()
    products = list_storefront_products(db)
    return HTMLResponse(
        render_listing_page(products, get_seller_details(), settings.meta_pixel_id)
    )


@router.get("/products/{product_id}", response_class=HTMLResponse, include_in_schema=False)
def storefront_product_detail(
    product_id: int,
    db: Session = Depends(get_db),
) -> HTMLResponse:
    settings = get_settings()
    try:
        product = get_storefront_product(db, product_id)
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return HTMLResponse(
        render_product_page(product, get_seller_details(), settings.meta_pixel_id)
    )


@router.get("/cart", response_class=HTMLResponse, include_in_schema=False)
def storefront_cart() -> HTMLResponse:
    settings = get_settings()
    return HTMLResponse(render_cart_page(get_seller_details(), settings.meta_pixel_id))


@router.get("/checkout", response_class=HTMLResponse, include_in_schema=False)
def storefront_checkout_page() -> HTMLResponse:
    settings = get_settings()
    return HTMLResponse(
        render_checkout_page(
            get_seller_details(),
            settings.meta_pixel_id,
            cod_limit_inr=settings.storefront_cod_limit_inr,
            razorpay_test_mode=settings.storefront_razorpay_test_mode,
        )
    )


@router.get("/order-confirmed", response_class=HTMLResponse, include_in_schema=False)
def storefront_order_confirmed(orders: str = Query(default="")) -> HTMLResponse:
    settings = get_settings()
    return HTMLResponse(
        render_confirmation_page(orders, get_seller_details(), settings.meta_pixel_id)
    )


# --- JSON APIs ---

@router.get("/api/products", response_model=list[StorefrontProduct])
def api_list_products(db: Session = Depends(get_db)) -> list[StorefrontProduct]:
    return list_storefront_products(db)


@router.get("/api/products/{product_id}", response_model=StorefrontProduct)
def api_get_product(
    product_id: int,
    db: Session = Depends(get_db),
) -> StorefrontProduct:
    try:
        return get_storefront_product(db, product_id)
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get("/api/pincode/{pincode}", response_model=PincodeServiceabilityResponse)
def api_check_pincode(
    pincode: str,
    order_total_inr: float | None = Query(default=None, ge=0.0),
) -> PincodeServiceabilityResponse:
    return check_pincode_serviceability(pincode, order_total_inr=order_total_inr)


@router.post(
    "/api/events",
    response_model=BehaviorEventRead,
    status_code=status.HTTP_201_CREATED,
)
def api_record_event(
    payload: BehaviorEventCreate,
    db: Session = Depends(get_db),
) -> BehaviorEventRead:
    return record_behavior_event(db, payload)


@router.get("/api/events", response_model=list[BehaviorEventRead])
def api_list_events(
    event_type: str | None = Query(default=None),
    product_id: int | None = Query(default=None),
    session_id: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    db: Session = Depends(get_db),
) -> list[BehaviorEventRead]:
    return list_behavior_events(
        db,
        event_type=event_type,
        product_id=product_id,
        session_id=session_id,
        limit=limit,
    )


@router.post("/api/payments/razorpay/order", response_model=RazorpayOrderResponse)
def api_create_razorpay_order(payload: RazorpayOrderRequest) -> RazorpayOrderResponse:
    try:
        return create_razorpay_test_order(payload)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post(
    "/api/checkout",
    response_model=StorefrontCheckoutResponse,
    status_code=status.HTTP_201_CREATED,
)
def api_checkout(
    payload: StorefrontCheckoutRequest,
    db: Session = Depends(get_db),
) -> StorefrontCheckoutResponse:
    try:
        return process_storefront_checkout(db, payload)
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
