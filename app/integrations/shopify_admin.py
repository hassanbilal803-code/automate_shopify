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

    async def publish_product(
        self,
        *,
        shopify_product_id: str,
        title: str,
        bullet_points: list[str],
        seo_search_terms: list[str],
        listed_price: Decimal,
    ) -> str:
        """
        Sets title/description/tags/price and flips status to ACTIVE in one
        mutation. Returns the confirmed Shopify product GID. Raises
        ShopifyAdminError on any userErrors -- callers must not treat a
        200 response with userErrors as success.
        """
        product_gid = f"gid://shopify/Product/{shopify_product_id}"
        body_html = "<ul>" + "".join(f"<li>{point}</li>" for point in bullet_points) + "</ul>"
        variables = {
            "input": {
                "id": product_gid,
                "title": title,
                "bodyHtml": body_html,
                "tags": seo_search_terms,
                "status": "ACTIVE",
            }
        }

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
