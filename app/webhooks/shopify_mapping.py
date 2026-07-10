"""
Pure parsing/mapping helpers for Shopify webhook payloads. Kept separate
from the route handlers in shopify.py so the mapping logic (market/category
inference, field extraction) is unit-testable without an HTTP request or a
live database -- same rationale as services/pricing.py and services/fraud.py.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from app.schemas.enrichment import MarketLocale, ProductCategory

MARKET_TAG_PAKISTAN = "market:pakistan_domestic"
MARKET_TAG_INTERNATIONAL = "market:international"

_CATEGORY_KEYWORDS: dict[ProductCategory, tuple[str, ...]] = {
    ProductCategory.HEALTH: ("health", "supplement", "vitamin", "medical"),
    ProductCategory.BEAUTY: ("beauty", "cosmetic", "skincare", "makeup"),
    ProductCategory.ELECTRONICS: ("electronic", "gadget", "phone", "charger", "cable"),
    ProductCategory.HOME: ("home", "kitchen", "decor", "furniture"),
    ProductCategory.FASHION: ("fashion", "clothing", "apparel", "wear"),
    ProductCategory.ACCESSORIES: ("accessory", "accessories", "jewelry", "watch"),
    ProductCategory.TOYS: ("toy", "game", "kids"),
}


class WebhookPayloadError(ValueError):
    """Raised when a webhook payload is missing a field the pipeline cannot proceed without."""


def infer_market_from_tags(tags: str | list[str]) -> MarketLocale:
    """
    Day 1 assumes Shopify Markets segments Pakistan-domestic vs
    international. Until that's wired end-to-end from the AutoDS (Day 3) /
    HHC-Markaz (Day 4) import pipelines, we read the split off an explicit
    product tag. Defaults to INTERNATIONAL -- the stricter, higher-margin
    formula -- when the tag is absent, so an untagged product never
    accidentally undercharges at the domestic-COD margin instead.
    """
    tag_list = tags if isinstance(tags, list) else [t.strip() for t in tags.split(",") if t.strip()]
    normalized = {t.lower() for t in tag_list}
    if MARKET_TAG_PAKISTAN in normalized:
        return MarketLocale.PAKISTAN_DOMESTIC
    return MarketLocale.INTERNATIONAL


def infer_market_from_currency(currency: str) -> MarketLocale:
    """Orders don't carry a market tag -- but Shopify Markets ties currency to market, so this is reliable."""
    return MarketLocale.PAKISTAN_DOMESTIC if (currency or "").upper() == "PKR" else MarketLocale.INTERNATIONAL


def infer_category(product_type: str) -> ProductCategory:
    lowered = (product_type or "").lower()
    for category, keywords in _CATEGORY_KEYWORDS.items():
        if any(keyword in lowered for keyword in keywords):
            return category
    return ProductCategory.OTHER


@dataclass(frozen=True)
class ParsedProductPayload:
    source_product_id: str
    raw_title: str
    raw_description: str | None
    raw_image_urls: list[str]
    raw_cost: Decimal
    currency: str
    market: MarketLocale
    category: ProductCategory


def parse_product_created_payload(payload: dict) -> ParsedProductPayload:
    """
    Maps a Shopify `products/create` webhook payload to what the pipeline
    needs. AutoDS (Day 3) imports set the variant `price` to the supplier's
    raw cost at Draft creation, before our margin formula runs -- that's
    the source of `raw_cost` here, not the eventual selling price.
    """
    product_id = payload.get("id")
    if product_id is None:
        raise WebhookPayloadError("payload missing 'id'")

    variants = payload.get("variants") or []
    if not variants:
        raise WebhookPayloadError(f"product {product_id} has no variants")

    try:
        raw_cost = Decimal(str(variants[0].get("price", "0")))
    except InvalidOperation as exc:
        raise WebhookPayloadError(f"product {product_id} has a non-numeric variant price") from exc

    images = payload.get("images") or []
    image_urls = [img.get("src", "") for img in images if img.get("src")]

    market = infer_market_from_tags(payload.get("tags", ""))
    currency = "PKR" if market == MarketLocale.PAKISTAN_DOMESTIC else "USD"

    return ParsedProductPayload(
        source_product_id=str(product_id),
        raw_title=(payload.get("title") or "")[:500],
        raw_description=payload.get("body_html"),
        raw_image_urls=image_urls,
        raw_cost=raw_cost,
        currency=currency,
        market=market,
        category=infer_category(payload.get("product_type", "")),
    )


@dataclass(frozen=True)
class ParsedLineItem:
    source_product_id: str
    vendor: str
    quantity: int
    unit_price: Decimal


def _parse_line_items(raw_line_items: list) -> list[ParsedLineItem]:
    """
    Day 15: Shopify supplies `vendor` directly on each order line item --
    no lookup against our own Product table needed to know who supplies
    it. A single malformed or unlinked (no `product_id`, e.g. a manual
    line item) entry is skipped rather than failing the whole order --
    losing one line item's contribution to the split-shipment/profitability
    picture is far better than rejecting a real, paid order over it.
    """
    items: list[ParsedLineItem] = []
    for raw in raw_line_items or []:
        product_id = raw.get("product_id")
        if product_id is None:
            continue
        try:
            unit_price = Decimal(str(raw.get("price", "0")))
        except InvalidOperation:
            continue
        items.append(
            ParsedLineItem(
                source_product_id=str(product_id),
                vendor=(raw.get("vendor") or "").strip() or "unknown",
                quantity=int(raw.get("quantity") or 1),
                unit_price=unit_price,
            )
        )
    return items


@dataclass(frozen=True)
class ParsedOrderPayload:
    shopify_order_id: str
    customer_phone: str
    address_line: str
    subtotal: Decimal
    currency: str
    market: MarketLocale
    whatsapp_opt_in: bool
    line_items: list[ParsedLineItem]
    # Module 6 extension: None whenever Shopify's own payload omits the
    # field (never fabricated) -- see app.models.order's docstring on the
    # matching columns.
    customer_name: str | None = None
    shipping_city: str | None = None
    shipping_country_code: str | None = None
    shipping_postal_code: str | None = None


_TRUTHY_OPT_IN_VALUES = frozenset({"true", "yes", "1"})


def _extract_whatsapp_opt_in(note_attributes: list) -> bool:
    """
    Day 13 [CRITICAL]: opt-in is captured at checkout as a cart/checkout
    note attribute (Shopify has no first-class WhatsApp-consent field),
    e.g. `{"name": "whatsapp_opt_in", "value": "true"}`. Defaults to False
    -- absence of the attribute is never treated as consent, since sending
    a template without explicit opt-in is a compliance violation, not a
    missing-data edge case to shrug off.
    """
    for attr in note_attributes or []:
        if str(attr.get("name", "")).strip().lower() == "whatsapp_opt_in":
            return str(attr.get("value", "")).strip().lower() in _TRUTHY_OPT_IN_VALUES
    return False


def parse_order_created_payload(payload: dict) -> ParsedOrderPayload:
    order_id = payload.get("id")
    if order_id is None:
        raise WebhookPayloadError("payload missing 'id'")

    shipping_address = payload.get("shipping_address") or {}
    customer = payload.get("customer") or {}
    phone = shipping_address.get("phone") or customer.get("phone")
    if not phone:
        raise WebhookPayloadError(f"order {order_id} has no phone number for fraud/dedup checks")

    address_parts = [
        shipping_address.get("address1", ""),
        shipping_address.get("address2", ""),
        shipping_address.get("city", ""),
    ]
    address_line = ", ".join(part for part in address_parts if part)

    currency = payload.get("currency", "USD")

    try:
        subtotal = Decimal(str(payload.get("total_price", "0")))
    except InvalidOperation as exc:
        raise WebhookPayloadError(f"order {order_id} has a non-numeric total_price") from exc

    customer_name = shipping_address.get("name") or None
    if not customer_name:
        first_name = customer.get("first_name") or ""
        last_name = customer.get("last_name") or ""
        combined = f"{first_name} {last_name}".strip()
        customer_name = combined or None

    return ParsedOrderPayload(
        shopify_order_id=str(order_id),
        customer_phone=phone,
        address_line=address_line,
        subtotal=subtotal,
        currency=currency,
        market=infer_market_from_currency(currency),
        whatsapp_opt_in=_extract_whatsapp_opt_in(payload.get("note_attributes")),
        line_items=_parse_line_items(payload.get("line_items")),
        customer_name=customer_name,
        shipping_city=shipping_address.get("city") or None,
        shipping_country_code=shipping_address.get("country_code") or None,
        shipping_postal_code=shipping_address.get("zip") or None,
    )
