"""
Day 10: Unified Publishing Pipeline -- push enriched listing data to the
Shopify Admin GraphQL API with exponential backoff, then flip Draft -> Active
on success.

Day 2 [CRITICAL]: the Admin API token comes from Settings (vault-injected),
never hardcoded. Day 10 [HIGH]: the API version is pinned via
SHOPIFY_ADMIN_API_VERSION rather than left to Shopify's default, so a
quarterly Shopify API deprecation doesn't silently change behavior underneath
this client -- bumping the version is then a deliberate, reviewed config
change, not an automatic one.

Day 2 [CRITICAL] (completed later than the rest of this file): a Redis
token bucket throttles this app's own outbound calls before they're
sent, reusing the same generic bucket built for Day 11's inventory sync
daemon (app/services/token_bucket.py / token_bucket_redis.py) rather
than a bespoke implementation -- see Settings.shopify_admin_token_bucket_*
for why the numbers are deliberately conservative.
"""
from __future__ import annotations

import time
from decimal import Decimal

import httpx
from redis.asyncio import Redis

from app.core.config import Settings
from app.core.retry import RetryableError, retry_with_backoff
from app.services.token_bucket_redis import try_consume

_TOKEN_BUCKET_KEY = "shopify_admin:api_throttle"

PRODUCT_UPDATE_MUTATION = """
mutation productUpdate($input: ProductInput!) {
  productUpdate(input: $input) {
    product {
      id
      status
    }
    userErrors {
      field
      message
    }
  }
}
"""

# Price lives on the variant, not the product -- ProductInput has no price
# field on current Admin API versions. We fetch the default variant's GID
# first, then set price via productVariantsBulkUpdate. Missing this step
# would silently ship a product at whatever price it was created with
# (often 0.00 from an AutoDS draft import), which is exactly the class of
# financial bug the roadmap's production bar exists to catch.
PRODUCT_DEFAULT_VARIANT_QUERY = """
query productDefaultVariant($id: ID!) {
  product(id: $id) {
    variants(first: 1) {
      nodes {
        id
      }
    }
  }
}
"""

VARIANTS_BULK_UPDATE_MUTATION = """
mutation productVariantsBulkUpdate($productId: ID!, $variants: [ProductVariantsBulkInput!]!) {
  productVariantsBulkUpdate(productId: $productId, variants: $variants) {
    productVariants {
      id
      price
    }
    userErrors {
      field
      message
    }
  }
}
"""

# Module 1 (autonomous product discovery): unlike productUpdate above,
# this creates a brand-new product that has never existed on Shopify --
# every other publish path in this app assumes AutoDS already created a
# Draft product before our webhook fires. Requesting `variants` back
# here matters: Shopify auto-creates one default variant on a fresh
# productCreate with no variants specified, and its GID comes directly
# from this response instead of a separate query round-trip.
#
# No `images`/`media` field is requested here, and `ProductInput` is
# never given an `images` key -- confirmed via live schema introspection
# against a real dev store (2026-07-13) that neither `ProductInput` nor
# the `Product` object type has an `images` field at all on this pinned
# API version (`SHOPIFY_ADMIN_API_VERSION`): Shopify moved product media
# onto a unified `media`/`Media` model. The REST-era `images` field this
# code was originally written against (no live store existed yet to
# catch this) simply doesn't exist -- requesting it makes the whole
# GraphQL query invalid, not just that one field. Image/alt-text
# attachment needs a real rework against `Product.media` +
# `productSet`'s `files` input (confirmed to exist via the same
# introspection) -- tracked in STATUS.md as a real, non-blocked-on-human
# engineering gap, not silently left broken.
PRODUCT_CREATE_MUTATION = """
mutation productCreate($input: ProductInput!) {
  productCreate(input: $input) {
    product {
      id
      status
      variants(first: 1) {
        nodes {
          id
        }
      }
    }
    userErrors {
      field
      message
    }
  }
}
"""


# Module 6 extension (supplier order automation): fulfillmentCreateV2
# needs an open FulfillmentOrder id, not the order id directly -- this
# query fetches it. Real generic shape, same "no live Shopify dev store
# to confirm the exact response schema against yet" placeholder
# reasoning as create_product's neighbors in trend_providers.py
# (STATUS.md BLOCKED-ON-HUMAN #5).
ORDER_FULFILLMENT_ORDERS_QUERY = """
query orderFulfillmentOrders($id: ID!) {
  order(id: $id) {
    fulfillmentOrders(first: 5) {
      nodes {
        id
        status
      }
    }
  }
}
"""

FULFILLMENT_CREATE_MUTATION = """
mutation fulfillmentCreateV2($fulfillment: FulfillmentV2Input!) {
  fulfillmentCreateV2(fulfillment: $fulfillment) {
    fulfillment {
      id
      status
    }
    userErrors {
      field
      message
    }
  }
}
"""


class ShopifyAdminError(Exception):
    """Non-retryable failure talking to the Shopify Admin API (bad input, auth failure, userErrors)."""


class ShopifyPublisher:
    def __init__(self, settings: Settings, *, redis_client: Redis):
        if not settings.shopify_store_domain or not settings.shopify_admin_api_token:
            raise ShopifyAdminError("SHOPIFY_STORE_DOMAIN / SHOPIFY_ADMIN_API_TOKEN not configured")
        self._settings = settings
        self._redis_client = redis_client
        self._url = (
            f"https://{settings.shopify_store_domain}/admin/api/"
            f"{settings.shopify_admin_api_version}/graphql.json"
        )
        self._headers = {
            "X-Shopify-Access-Token": settings.shopify_admin_api_token,
            "Content-Type": "application/json",
        }

    async def _post_graphql(self, client: httpx.AsyncClient, query: str, variables: dict) -> dict:
        async def _attempt() -> dict:
            allowed = await try_consume(
                self._redis_client,
                _TOKEN_BUCKET_KEY,
                capacity=self._settings.shopify_admin_token_bucket_capacity,
                refill_per_second=self._settings.shopify_admin_token_bucket_refill_per_second,
                now=time.time(),
            )
            if not allowed:
                # Reuses the exact same retry-with-backoff machinery as
                # a real Shopify 429 -- from the caller's perspective, a
                # locally-throttled request and an actually-rate-limited
                # one both just mean "wait and try again shortly."
                raise RetryableError("locally rate-limited before calling Shopify Admin API")

            try:
                response = await client.post(
                    self._url,
                    json={"query": query, "variables": variables},
                    headers=self._headers,
                    timeout=15.0,
                )
            except httpx.ConnectError as exc:
                raise RetryableError(f"connection error: {exc}") from exc
            except httpx.TimeoutException as exc:
                raise RetryableError(f"timeout: {exc}") from exc

            if response.status_code == 429:
                retry_after = response.headers.get("Retry-After")
                raise RetryableError(
                    "rate limited", retry_after_seconds=float(retry_after) if retry_after else None
                )
            if response.status_code >= 500:
                raise RetryableError(f"Shopify server error: {response.status_code}")
            if response.status_code >= 400:
                raise ShopifyAdminError(f"Shopify request error {response.status_code}: {response.text}")

            body = response.json()
            if "errors" in body:
                raise ShopifyAdminError(f"GraphQL errors: {body['errors']}")
            return body["data"]

        try:
            return await retry_with_backoff(_attempt, operation_name="shopify_admin_graphql")
        except RetryableError as exc:
            # Day 25 failover drill: retry_with_backoff re-raises the last
            # RetryableError once max_attempts is exhausted -- a
            # persistent outage (not just a transient blip that recovers
            # within the retry budget) must still surface as
            # ShopifyAdminError, the one exception type every caller of
            # this client actually catches. Without this, a sustained
            # Shopify 5xx/connection outage escaped as a bare
            # RetryableError that process_product_created's
            # `except ShopifyAdminError` never caught -- crashing the
            # Celery task outright instead of cleanly marking the
            # product enrichment_failed.
            raise ShopifyAdminError(f"exhausted retries: {exc}") from exc

    async def _get_default_variant_gid(self, client: httpx.AsyncClient, product_gid: str) -> str:
        variant_data = await self._post_graphql(client, PRODUCT_DEFAULT_VARIANT_QUERY, {"id": product_gid})
        variant_nodes = variant_data["product"]["variants"]["nodes"]
        if not variant_nodes:
            raise ShopifyAdminError(f"product {product_gid} has no variants to price")
        return variant_nodes[0]["id"]

    @staticmethod
    def _build_body_html(bullet_points: list[str], faqs: list[dict] | None) -> str:
        """
        Module 4 (AI creative -- content extension): appends a simple FAQ
        section after the existing bullet-point list when Claude
        generated one -- `faqs` is `None`/empty for any product enriched
        before this extension shipped, so the body stays exactly as it
        was for those.
        """
        html = "<ul>" + "".join(f"<li>{point}</li>" for point in bullet_points) + "</ul>"
        if faqs:
            faq_items = "".join(f"<dt>{faq['question']}</dt><dd>{faq['answer']}</dd>" for faq in faqs)
            html += f"<h3>Frequently Asked Questions</h3><dl>{faq_items}</dl>"
        return html

    @staticmethod
    def _build_seo_input(meta_title: str | None, meta_description: str | None) -> dict | None:
        """Module 4 (AI creative -- content extension): Shopify's ProductInput.seo maps 1:1 onto Claude's meta_title/meta_description."""
        if not meta_title and not meta_description:
            return None
        seo: dict = {}
        if meta_title:
            seo["title"] = meta_title
        if meta_description:
            seo["description"] = meta_description
        return seo

    async def create_product(
        self,
        *,
        title: str,
        bullet_points: list[str],
        seo_search_terms: list[str],
        listed_price: Decimal,
        image_urls: list[str] | None = None,
        meta_title: str | None = None,
        meta_description: str | None = None,
        image_alt_texts: list[str] | None = None,
        faqs: list[dict] | None = None,
    ) -> str:
        """
        Module 1 (autonomous product discovery): creates a brand-new
        Shopify product via productCreate -- distinct from
        publish_product, which only ever updates a product AutoDS
        already created as a Draft. Only called when
        Product.needs_shopify_product_creation is set (see
        app.tasks.product_pipeline._quality_price_review_and_publish).
        Returns the new product's GID.

        `image_urls`/`image_alt_texts` are accepted but currently NOT
        attached to the product -- confirmed via live schema
        introspection (2026-07-13) that `ProductInput` has no `images`
        field on this pinned API version (Shopify moved product media to
        a separate `media`/`Media` model; the field this code originally
        targeted never actually existed against a real store). Silently
        dropping images is an honest, working gap, not a fabricated
        success -- the product is still created correctly with its real
        title/description/price. See STATUS.md for the tracked follow-up
        (a `productSet`/`Product.media`-based rework).
        """
        body_html = self._build_body_html(bullet_points, faqs)
        variables: dict = {
            "input": {
                "title": title,
                "descriptionHtml": body_html,
                "tags": seo_search_terms,
                "status": "ACTIVE",
            }
        }
        seo_input = self._build_seo_input(meta_title, meta_description)
        if seo_input:
            variables["input"]["seo"] = seo_input

        async with httpx.AsyncClient() as client:
            data = await self._post_graphql(client, PRODUCT_CREATE_MUTATION, variables)
            result = data["productCreate"]
            if result["userErrors"]:
                raise ShopifyAdminError(f"productCreate userErrors: {result['userErrors']}")

            product_gid = result["product"]["id"]
            variant_nodes = result["product"]["variants"]["nodes"]
            if not variant_nodes:
                raise ShopifyAdminError(f"newly created product {product_gid} has no default variant")
            variant_gid = variant_nodes[0]["id"]

            price_data = await self._post_graphql(
                client,
                VARIANTS_BULK_UPDATE_MUTATION,
                {"productId": product_gid, "variants": [{"id": variant_gid, "price": str(listed_price)}]},
            )
            price_result = price_data["productVariantsBulkUpdate"]
            if price_result["userErrors"]:
                raise ShopifyAdminError(f"productVariantsBulkUpdate userErrors: {price_result['userErrors']}")

        return product_gid

    async def publish_product(
        self,
        *,
        shopify_product_id: str,
        title: str,
        bullet_points: list[str],
        seo_search_terms: list[str],
        listed_price: Decimal,
        meta_title: str | None = None,
        meta_description: str | None = None,
        image_alt_texts: list[str] | None = None,
        faqs: list[dict] | None = None,
    ) -> str:
        """
        Sets title/description/tags/price and flips status to ACTIVE in one
        mutation. Returns the confirmed Shopify product GID. Raises
        ShopifyAdminError on any userErrors -- callers must not treat a
        200 response with userErrors as success.

        `image_alt_texts` is accepted but currently NOT applied -- see
        `create_product`'s docstring: `Product`/`ProductInput` have no
        `images` field at all on this pinned API version (confirmed via
        live schema introspection), so the alt-text update this used to
        attempt was never actually reachable against a real store. A
        real fix needs `Product.media`/`productSet`, tracked in
        STATUS.md, not silently left calling a broken mutation.
        """
        product_gid = f"gid://shopify/Product/{shopify_product_id}"
        body_html = self._build_body_html(bullet_points, faqs)
        variables = {
            "input": {
                "id": product_gid,
                "title": title,
                "descriptionHtml": body_html,
                "tags": seo_search_terms,
                "status": "ACTIVE",
            }
        }
        seo_input = self._build_seo_input(meta_title, meta_description)
        if seo_input:
            variables["input"]["seo"] = seo_input

        async with httpx.AsyncClient() as client:
            data = await self._post_graphql(client, PRODUCT_UPDATE_MUTATION, variables)
            result = data["productUpdate"]
            if result["userErrors"]:
                raise ShopifyAdminError(f"productUpdate userErrors: {result['userErrors']}")

            variant_gid = await self._get_default_variant_gid(client, product_gid)

            price_data = await self._post_graphql(
                client,
                VARIANTS_BULK_UPDATE_MUTATION,
                {
                    "productId": product_gid,
                    "variants": [{"id": variant_gid, "price": str(listed_price)}],
                },
            )
            price_result = price_data["productVariantsBulkUpdate"]
            if price_result["userErrors"]:
                raise ShopifyAdminError(f"productVariantsBulkUpdate userErrors: {price_result['userErrors']}")

        return result["product"]["id"]

    async def update_price(self, *, shopify_product_id: str, listed_price: Decimal) -> None:
        """
        Day 11: pushes a supplier-cost-driven price change for an
        already-published product. Reuses the same
        productVariantsBulkUpdate mutation `publish_product`'s price
        step uses -- price still lives on the variant, not the product.
        """
        product_gid = f"gid://shopify/Product/{shopify_product_id}"
        async with httpx.AsyncClient() as client:
            variant_gid = await self._get_default_variant_gid(client, product_gid)
            price_data = await self._post_graphql(
                client,
                VARIANTS_BULK_UPDATE_MUTATION,
                {"productId": product_gid, "variants": [{"id": variant_gid, "price": str(listed_price)}]},
            )
            price_result = price_data["productVariantsBulkUpdate"]
            if price_result["userErrors"]:
                raise ShopifyAdminError(f"productVariantsBulkUpdate userErrors: {price_result['userErrors']}")

    async def add_fulfillment_tracking(
        self,
        *,
        shopify_order_id: str,
        tracking_number: str,
        tracking_carrier: str | None,
    ) -> None:
        """
        Module 6 extension (supplier order automation): pushes a
        supplier-reported tracking number onto the matching Shopify
        order, once app.tasks.supplier_order_tasks.sync_supplier_tracking_numbers
        polls the supplier and finds the order has shipped.
        `notifyCustomer=False`: this app notifies the customer itself via
        WhatsApp (see that same task), so Shopify's own shipment-notification
        email would otherwise double up.
        """
        order_gid = f"gid://shopify/Order/{shopify_order_id}"
        async with httpx.AsyncClient() as client:
            order_data = await self._post_graphql(client, ORDER_FULFILLMENT_ORDERS_QUERY, {"id": order_gid})
            fulfillment_order_nodes = order_data["order"]["fulfillmentOrders"]["nodes"]
            open_orders = [node for node in fulfillment_order_nodes if node["status"] == "OPEN"]
            if not open_orders:
                raise ShopifyAdminError(f"order {shopify_order_id} has no open fulfillment orders to fulfill")

            tracking_info: dict = {"number": tracking_number}
            if tracking_carrier:
                tracking_info["company"] = tracking_carrier

            variables = {
                "fulfillment": {
                    "lineItemsByFulfillmentOrder": [{"fulfillmentOrderId": open_orders[0]["id"]}],
                    "trackingInfo": tracking_info,
                    "notifyCustomer": False,
                }
            }
            data = await self._post_graphql(client, FULFILLMENT_CREATE_MUTATION, variables)
            result = data["fulfillmentCreateV2"]
            if result["userErrors"]:
                raise ShopifyAdminError(f"fulfillmentCreateV2 userErrors: {result['userErrors']}")

    async def set_availability(self, *, shopify_product_id: str, is_available: bool) -> None:
        """
        Day 11: hides an out-of-stock product from the storefront by
        flipping it to DRAFT, and restores it to ACTIVE once the
        supplier reports it back in stock. Uses the product's own
        Draft/Active status rather than Shopify's separate
        inventory-quantity tracking, which needs a location id this app
        doesn't have configured yet -- pulling the listing is the same
        practical effect (not purchasable) without that dependency.
        """
        product_gid = f"gid://shopify/Product/{shopify_product_id}"
        status = "ACTIVE" if is_available else "DRAFT"
        async with httpx.AsyncClient() as client:
            data = await self._post_graphql(client, PRODUCT_UPDATE_MUTATION, {"input": {"id": product_gid, "status": status}})
            result = data["productUpdate"]
            if result["userErrors"]:
                raise ShopifyAdminError(f"productUpdate userErrors: {result['userErrors']}")
