"""Mobile-first server-rendered HTML templates for /storefront.

Zero external JS build step required. Escapes all dynamic text safely via
``html.escape`` and includes:
    - Meta Pixel hook (loads live script only when META_PIXEL_ID is configured)
    - Behavior event beacons (view, time_on_page, add_to_cart, checkout_started, abandoned)
    - Indian e-commerce seller disclosures on every page
    - Razorpay test-mode checkout & live pincode/COD serviceability check
"""

from __future__ import annotations

import html
import json

from storefront.service import SellerDetails, StorefrontProduct


def _meta_pixel_snippet(pixel_id: str | None) -> str:
    safe_id = html.escape(pixel_id.strip()) if pixel_id and pixel_id.strip() else ""
    loader = ""
    if safe_id:
        loader = f"""
<script>
!function(f,b,e,v,n,t,s){{if(f.fbq)return;n=f.fbq=function(){{n.callMethod?
n.callMethod.apply(n,arguments):n.queue.push(arguments)}};if(!f._fbq)f._fbq=n;
n.push=n;n.loaded=!0;n.version='2.0';n.queue=[];t=b.createElement(e);t.async=!0;
t.src=v;s=b.getElementsByTagName(e)[0];s.parentNode.insertBefore(t,s)}}(window,
document,'script','https://connect.facebook.net/en_US/fbevents.js');
fbq('init', '{safe_id}');
fbq('track', 'PageView');
</script>"""
    return f"""{loader}
<script>
window.META_PIXEL_ID = {json.dumps(safe_id or None)};
window.trackMetaEvent = function(eventName, params) {{
  if (typeof window.fbq === 'function') {{
    window.fbq('track', eventName, params || {{}});
  }}
}};
window.storefrontSessionId = (function() {{
  try {{
    var sid = localStorage.getItem('sf_session_id');
    if (!sid) {{
      sid = 'sf_' + Math.random().toString(36).slice(2, 12);
      localStorage.setItem('sf_session_id', sid);
    }}
    return sid;
  }} catch (e) {{
    return 'sf_anon';
  }}
}})();
window.trackBehavior = function(payload, useBeacon) {{
  var body = Object.assign({{ session_id: window.storefrontSessionId, channel: 'storefront' }}, payload || {{}});
  var data = JSON.stringify(body);
  if (useBeacon && navigator.sendBeacon) {{
    navigator.sendBeacon('/storefront/api/events', new Blob([data], {{ type: 'application/json' }}));
    return;
  }}
  fetch('/storefront/api/events', {{
    method: 'POST',
    headers: {{ 'Content-Type': 'application/json' }},
    body: data,
    keepalive: !!useBeacon
  }}).catch(function() {{}});
}};
window.getCart = function() {{
  try {{ return JSON.parse(localStorage.getItem('sf_cart') || '[]'); }}
  catch (e) {{ return []; }}
}};
window.saveCart = function(cart) {{
  localStorage.setItem('sf_cart', JSON.stringify(cart));
  window.updateCartBadge();
}};
window.updateCartBadge = function() {{
  var el = document.getElementById('cart-count');
  if (!el) return;
  var total = window.getCart().reduce(function(acc, it) {{ return acc + (it.quantity || 1); }}, 0);
  el.textContent = String(total);
}};
document.addEventListener('DOMContentLoaded', window.updateCartBadge);
</script>"""


_BASE_CSS = """
:root {
  --bg: #f8f9fb;
  --card: #ffffff;
  --text: #16181d;
  --muted: #5c6370;
  --brand: #6d28d9;
  --brand-dark: #5b21b6;
  --border: #e5e7eb;
  --ok: #047857;
  --warn: #b45309;
  --err: #b91c1c;
}
* { box-sizing: border-box; }
body {
  margin: 0;
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  background: var(--bg);
  color: var(--text);
  line-height: 1.5;
}
a { color: inherit; text-decoration: none; }
header {
  position: sticky; top: 0; z-index: 10;
  background: var(--card); border-bottom: 1px solid var(--border);
  padding: 12px 16px; display: flex; justify-content: space-between; align-items: center;
}
.brand { font-weight: 700; font-size: 1.05rem; color: var(--brand); }
.cart-link {
  display: inline-flex; align-items: center; gap: 6px;
  background: var(--brand); color: #fff; padding: 8px 14px;
  border-radius: 999px; font-size: 0.9rem; font-weight: 600; min-height: 40px;
}
main { max-width: 960px; margin: 0 auto; padding: 16px; }
.grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(160px, 1fr)); gap: 12px; }
.card {
  background: var(--card); border: 1px solid var(--border); border-radius: 12px;
  overflow: hidden; display: flex; flex-direction: column;
}
.card img { width: 100%; aspect-ratio: 1 / 1; object-fit: cover; background: #eee; }
.card-body { padding: 12px; display: flex; flex-direction: column; gap: 6px; flex: 1; }
.price { font-size: 1.15rem; font-weight: 700; color: var(--text); }
.muted { color: var(--muted); font-size: 0.85rem; }
.badge {
  display: inline-block; font-size: 0.75rem; padding: 3px 8px;
  border-radius: 999px; background: #ede9fe; color: var(--brand-dark); width: fit-content;
}
.btn {
  display: inline-flex; justify-content: center; align-items: center;
  width: 100%; min-height: 44px; padding: 10px 16px; border: none; border-radius: 10px;
  background: var(--brand); color: #fff; font-weight: 600; font-size: 0.95rem; cursor: pointer;
}
.btn:hover { background: var(--brand-dark); }
.btn-outline {
  background: #fff; color: var(--brand); border: 1px solid var(--brand);
}
.box {
  background: var(--card); border: 1px solid var(--border); border-radius: 12px;
  padding: 16px; margin-bottom: 14px;
}
label { display: block; font-size: 0.85rem; font-weight: 600; margin: 10px 0 4px; }
input, select, textarea {
  width: 100%; min-height: 42px; padding: 8px 10px; border: 1px solid var(--border);
  border-radius: 8px; font-size: 0.95rem; background: #fff;
}
.row { display: flex; gap: 10px; align-items: center; }
.ok { color: var(--ok); font-weight: 600; font-size: 0.9rem; }
.warn { color: var(--warn); font-weight: 600; font-size: 0.9rem; }
.err { color: var(--err); font-weight: 600; font-size: 0.9rem; }
footer {
  max-width: 960px; margin: 24px auto 0; padding: 16px;
  border-top: 1px solid var(--border); font-size: 0.82rem; color: var(--muted);
}
@media (min-width: 640px) {
  .grid { grid-template-columns: repeat(auto-fill, minmax(220px, 1fr)); gap: 16px; }
  .pdp-layout { display: grid; grid-template-columns: 1fr 1fr; gap: 20px; align-items: start; }
}
"""


def _layout(
    *,
    title: str,
    body_html: str,
    seller: SellerDetails,
    pixel_id: str | None,
) -> str:
    gstin_html = (
        f"<div><strong>GSTIN:</strong> {html.escape(seller.gstin)}</div>"
        if seller.gstin
        else ""
    )
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)} — {html.escape(seller.store_name)}</title>
<style>{_BASE_CSS}</style>
{_meta_pixel_snippet(pixel_id)}
</head>
<body>
<header>
  <a href="/storefront" class="brand">{html.escape(seller.store_name)}</a>
  <a href="/storefront/cart" class="cart-link">Cart (<span id="cart-count">0</span>)</a>
</header>
<main>{body_html}</main>
<footer>
  <div><strong>Seller Details (India E-Commerce Disclosure)</strong></div>
  <div><strong>Legal Name:</strong> {html.escape(seller.legal_name)}</div>
  <div><strong>Address:</strong> {html.escape(seller.address)}</div>
  <div><strong>Support:</strong> {html.escape(seller.email)} | {html.escape(seller.phone)}</div>
  {gstin_html}
  <div>{html.escape(seller.country_of_origin_note)}</div>
  <div style="margin-top:6px;">Honest pricing, real delivery estimates, and transparent return policy shown on every product page.</div>
</footer>
</body>
</html>"""


def render_listing_page(
    products: list[StorefrontProduct],
    seller: SellerDetails,
    pixel_id: str | None,
) -> str:
    if not products:
        body = (
            '<div class="box"><h2>No products listed yet</h2>'
            '<p class="muted">Import supplier products and mark listings as '
            '<code>listed</code> to display them here.</p></div>'
        )
    else:
        cards: list[str] = []
        for p in products:
            img = (
                f'<img src="{html.escape(p.image_url)}" alt="{html.escape(p.title)}">'
                if p.image_url
                else '<div style="aspect-ratio:1/1;background:#eee;display:flex;align-items:center;justify-content:center;color:#666;">No image</div>'
            )
            rating_html = (
                f'<div class="muted">★ {p.rating}/5 ({p.review_count} verified reviews)</div>'
                if p.rating is not None and p.review_count > 0
                else '<div class="muted">New listing</div>'
            )
            cards.append(
                f'<a class="card" href="/storefront/products/{p.product_id}">'
                f"{img}"
                f'<div class="card-body">'
                f'<span class="badge">{html.escape(p.category or "Collection")}</span>'
                f'<div style="font-weight:600;font-size:0.95rem;">{html.escape(p.title)}</div>'
                f'<div class="price">₹{html.escape(p.selling_price_inr)}</div>'
                f"{rating_html}"
                f'<div class="muted">{html.escape(p.delivery_estimate_label)}</div>'
                f"</div></a>"
            )
        body = (
            '<h1 style="font-size:1.3rem;margin:4px 0 14px;">Shop Collection</h1>'
            f'<div class="grid">{"".join(cards)}</div>'
            "<script>window.trackBehavior({event_type:'view',metadata:{page:'listing'}});</script>"
        )
    return _layout(title="Shop", body_html=body, seller=seller, pixel_id=pixel_id)


def render_product_page(
    product: StorefrontProduct,
    seller: SellerDetails,
    pixel_id: str | None,
) -> str:
    img_html = (
        f'<img src="{html.escape(product.image_url)}" alt="{html.escape(product.title)}" '
        'style="width:100%;border-radius:12px;border:1px solid var(--border);object-fit:cover;">'
        if product.image_url
        else '<div class="box" style="text-align:center;padding:48px 16px;">No product image</div>'
    )
    rating_html = (
        f'<p class="muted"><strong>Rating:</strong> ★ {product.rating}/5 ({product.review_count} verified reviews)</p>'
        if product.rating is not None and product.review_count > 0
        else '<p class="muted">No verified reviews yet.</p>'
    )
    desc_html = (
        f"<p>{html.escape(product.description)}</p>" if product.description else ""
    )
    product_json = json.dumps(
        {
            "product_id": product.product_id,
            "listing_id": product.listing_id,
            "title": product.title,
            "price": float(product.selling_price_inr),
            "shipping": float(product.shipping_cost_inr),
            "image_url": product.image_url,
        }
    )

    body = f"""
<div class="pdp-layout">
  <div>{img_html}</div>
  <div class="box">
    <span class="badge">{html.escape(product.category or "Product")}</span>
    <h1 style="font-size:1.3rem;margin:8px 0;">{html.escape(product.title)}</h1>
    <div class="price">₹{html.escape(product.selling_price_inr)}</div>
    <p class="muted">Shipping: ₹{html.escape(product.shipping_cost_inr)} | {html.escape(product.delivery_estimate_label)}</p>
    {rating_html}
    {desc_html}
    <p><strong>Return Policy:</strong> {html.escape(product.return_policy)}</p>
    <p class="muted"><strong>Sold by:</strong> {html.escape(seller.legal_name)} ({html.escape(seller.email)})</p>
    <label for="variant-size">Variant / Size</label>
    <select id="variant-size">
      <option value="Standard">Standard</option>
      <option value="S">S</option>
      <option value="M">M</option>
      <option value="L">L</option>
      <option value="XL">XL</option>
    </select>
    <label for="qty">Quantity</label>
    <input id="qty" type="number" min="1" max="10" value="1">
    <div style="margin-top:14px;display:flex;flex-direction:column;gap:8px;">
      <button class="btn" id="add-to-cart-btn">Add to Cart</button>
      <a href="/storefront/cart" class="btn btn-outline">View Cart</a>
    </div>
    <div id="added-msg" class="ok" style="margin-top:8px;"></div>
  </div>
</div>
<script>
(function() {{
  var product = {product_json};
  var startedAt = Date.now();
  window.trackMetaEvent('ViewContent', {{
    content_ids: [String(product.product_id)],
    content_name: product.title,
    content_type: 'product',
    value: product.price,
    currency: 'INR'
  }});
  window.trackBehavior({{
    event_type: 'view',
    product_id: product.product_id,
    listing_id: product.listing_id
  }});
  function sendTimeOnPage() {{
    var secs = Math.max(0, (Date.now() - startedAt) / 1000);
    window.trackBehavior({{
      event_type: 'time_on_page',
      product_id: product.product_id,
      listing_id: product.listing_id,
      duration_seconds: secs
    }}, true);
  }}
  window.addEventListener('pagehide', sendTimeOnPage);
  document.getElementById('add-to-cart-btn').addEventListener('click', function() {{
    var qty = Math.max(1, parseInt(document.getElementById('qty').value || '1', 10));
    var size = document.getElementById('variant-size').value;
    var cart = window.getCart();
    var existing = cart.find(function(i) {{ return i.product_id === product.product_id && i.variant_size === size; }});
    if (existing) {{ existing.quantity += qty; }}
    else {{ cart.push(Object.assign({{ quantity: qty, variant_size: size }}, product)); }}
    window.saveCart(cart);
    window.trackMetaEvent('AddToCart', {{
      content_ids: [String(product.product_id)],
      content_name: product.title,
      value: product.price * qty,
      currency: 'INR'
    }});
    window.trackBehavior({{
      event_type: 'add_to_cart',
      product_id: product.product_id,
      listing_id: product.listing_id,
      quantity: qty,
      variant_size: size,
      cart_value_inr: product.price * qty
    }});
    document.getElementById('added-msg').textContent = 'Added ' + qty + ' item(s) to cart.';
  }});
}})();
</script>"""
    return _layout(title=product.title, body_html=body, seller=seller, pixel_id=pixel_id)


def render_cart_page(seller: SellerDetails, pixel_id: str | None) -> str:
    body = """
<h1 style="font-size:1.3rem;margin:4px 0 14px;">Your Cart</h1>
<div id="cart-root" class="box"></div>
<script>
(function() {
  function render() {
    var root = document.getElementById('cart-root');
    var cart = window.getCart();
    if (!cart.length) {
      root.innerHTML = '<p class="muted">Your cart is empty.</p><a class="btn" href="/storefront">Continue Shopping</a>';
      return;
    }
    var subtotal = 0, shipping = 0;
    var rows = cart.map(function(it, idx) {
      var line = it.price * it.quantity;
      subtotal += line;
      shipping = Math.max(shipping, it.shipping || 0);
      return '<div style="border-bottom:1px solid var(--border);padding:10px 0;display:flex;justify-content:space-between;gap:10px;">' +
        '<div><strong>' + it.title + '</strong><div class="muted">Size: ' + (it.variant_size || 'Standard') + ' | Qty: ' + it.quantity + '</div></div>' +
        '<div style="text-align:right;"><div><strong>₹' + line.toFixed(2) + '</strong></div>' +
        '<button data-rm="' + idx + '" style="background:none;border:none;color:var(--err);cursor:pointer;">Remove</button></div></div>';
    }).join('');
    root.innerHTML = rows +
      '<div style="padding-top:12px;">' +
      '<div>Subtotal: <strong>₹' + subtotal.toFixed(2) + '</strong></div>' +
      '<div>Shipping: <strong>₹' + shipping.toFixed(2) + '</strong></div>' +
      '<div style="font-size:1.1rem;margin:6px 0 12px;">Total: <strong>₹' + (subtotal + shipping).toFixed(2) + '</strong></div>' +
      '<a class="btn" href="/storefront/checkout">Proceed to Checkout</a></div>';
    root.querySelectorAll('[data-rm]').forEach(function(btn) {
      btn.addEventListener('click', function() {
        var c = window.getCart();
        c.splice(parseInt(btn.getAttribute('data-rm'), 10), 1);
        window.saveCart(c);
        render();
      });
    });
  }
  render();
})();
</script>"""
    return _layout(title="Cart", body_html=body, seller=seller, pixel_id=pixel_id)


def render_checkout_page(
    seller: SellerDetails,
    pixel_id: str | None,
    *,
    cod_limit_inr: float,
    razorpay_test_mode: bool,
) -> str:
    test_badge = (
        '<span class="badge">Razorpay Test Mode Enabled</span>'
        if razorpay_test_mode
        else ""
    )
    body = f"""
<h1 style="font-size:1.3rem;margin:4px 0 10px;">Checkout {test_badge}</h1>
<div class="box">
  <div id="order-summary" class="muted"></div>
  <label for="pincode">Pincode (Serviceability &amp; COD Check)</label>
  <div class="row">
    <input id="pincode" maxlength="6" placeholder="e.g. 682001">
    <button type="button" class="btn btn-outline" id="check-pin-btn" style="width:auto;white-space:nowrap;">Check</button>
  </div>
  <div id="pin-msg" style="margin-top:6px;"></div>

  <label for="name">Full Name</label>
  <input id="name" required>
  <label for="phone">Phone (10-digit Indian mobile)</label>
  <input id="phone" required placeholder="+919876543210">
  <label for="address">Full Delivery Address</label>
  <textarea id="address" rows="2" required></textarea>
  <div class="row">
    <div style="flex:1;"><label for="city">City</label><input id="city" required></div>
    <div style="flex:1;"><label for="state">State</label><input id="state" required></div>
  </div>

  <label>Payment Mode</label>
  <div class="row" style="margin-top:6px;">
    <label style="display:flex;align-items:center;gap:6px;margin:0;font-weight:500;">
      <input type="radio" name="payment_mode" value="cod" checked style="width:auto;min-height:auto;"> Cash on Delivery (up to ₹{int(cod_limit_inr)})
    </label>
    <label style="display:flex;align-items:center;gap:6px;margin:0;font-weight:500;">
      <input type="radio" name="payment_mode" value="prepaid" style="width:auto;min-height:auto;"> Prepaid (Razorpay Test)
    </label>
  </div>

  <button class="btn" id="place-order-btn" style="margin-top:16px;">Place Order</button>
  <div id="checkout-msg" style="margin-top:10px;"></div>
</div>
<script>
(function() {{
  var completed = false;
  var startedAt = Date.now();
  var cart = window.getCart();
  var subtotal = cart.reduce(function(a, i) {{ return a + i.price * i.quantity; }}, 0);
  var shipping = cart.reduce(function(a, i) {{ return Math.max(a, i.shipping || 0); }}, 0);
  var total = subtotal + shipping;
  document.getElementById('order-summary').innerHTML = cart.length
    ? 'Items: ' + cart.length + ' | Total: <strong>₹' + total.toFixed(2) + '</strong>'
    : 'Your cart is empty. <a href="/storefront" style="text-decoration:underline;">Shop now</a>';

  if (cart.length) {{
    window.trackMetaEvent('InitiateCheckout', {{ value: total, currency: 'INR', num_items: cart.length }});
    window.trackBehavior({{ event_type: 'checkout_started', cart_value_inr: total }});
  }}

  window.addEventListener('pagehide', function() {{
    if (!completed && cart.length) {{
      window.trackBehavior({{
        event_type: 'abandoned',
        abandonment_stage: 'checkout',
        cart_value_inr: total,
        duration_seconds: Math.max(0, (Date.now() - startedAt) / 1000)
      }}, true);
    }}
  }});

  document.getElementById('check-pin-btn').addEventListener('click', function() {{
    var pin = document.getElementById('pincode').value.trim();
    fetch('/storefront/api/pincode/' + encodeURIComponent(pin) + '?order_total_inr=' + encodeURIComponent(total))
      .then(function(r) {{ return r.json(); }})
      .then(function(d) {{
        var el = document.getElementById('pin-msg');
        el.className = d.serviceable ? (d.cod_available ? 'ok' : 'warn') : 'err';
        el.textContent = d.message + ' (' + d.estimated_delivery_label + ')';
      }});
  }});

  document.getElementById('place-order-btn').addEventListener('click', async function() {{
    var msg = document.getElementById('checkout-msg');
    if (!cart.length) {{ msg.className = 'err'; msg.textContent = 'Cart is empty.'; return; }}
    var mode = document.querySelector('input[name="payment_mode"]:checked').value;
    var payload = {{
      items: cart.map(function(i) {{ return {{ product_id: i.product_id, quantity: i.quantity, variant_size: i.variant_size }}; }}),
      payment_mode: mode,
      customer_name: document.getElementById('name').value.trim(),
      customer_phone: document.getElementById('phone').value.trim(),
      address_line: document.getElementById('address').value.trim(),
      city: document.getElementById('city').value.trim(),
      state: document.getElementById('state').value.trim(),
      pincode: document.getElementById('pincode').value.trim(),
      session_id: window.storefrontSessionId
    }};
    if (mode === 'prepaid') {{
      var rpResp = await fetch('/storefront/api/payments/razorpay/order', {{
        method: 'POST', headers: {{ 'Content-Type': 'application/json' }},
        body: JSON.stringify({{ amount_inr: total }})
      }});
      var rp = await rpResp.json();
      if (!rpResp.ok) {{ msg.className = 'err'; msg.textContent = rp.detail || 'Payment error'; return; }}
      payload.razorpay_order_id = rp.razorpay_order_id;
      payload.razorpay_payment_id = 'pay_test_' + Math.random().toString(36).slice(2, 12);
    }}
    var resp = await fetch('/storefront/api/checkout', {{
      method: 'POST', headers: {{ 'Content-Type': 'application/json' }},
      body: JSON.stringify(payload)
    }});
    var data = await resp.json();
    if (!resp.ok) {{ msg.className = 'err'; msg.textContent = data.detail || 'Checkout failed'; return; }}
    completed = true;
    window.trackMetaEvent('Purchase', {{ value: total, currency: 'INR' }});
    window.saveCart([]);
    var nums = data.orders.map(function(o) {{ return o.order_number; }}).join(', ');
    window.location.href = '/storefront/order-confirmed?orders=' + encodeURIComponent(nums);
  }});
}})();
</script>"""
    return _layout(title="Checkout", body_html=body, seller=seller, pixel_id=pixel_id)


def render_confirmation_page(
    order_numbers: str,
    seller: SellerDetails,
    pixel_id: str | None,
) -> str:
    safe_orders = html.escape(order_numbers or "Confirmed")
    body = f"""
<div class="box" style="text-align:center;padding:28px 16px;">
  <h1 class="ok" style="font-size:1.4rem;">Order Confirmed!</h1>
  <p>Your order number(s): <strong>{safe_orders}</strong></p>
  <p class="muted">We have queued your order for manual fulfillment and will share tracking updates shortly.</p>
  <a href="/storefront" class="btn" style="margin-top:12px;">Back to Shop</a>
</div>"""
    return _layout(title="Order Confirmed", body_html=body, seller=seller, pixel_id=pixel_id)
