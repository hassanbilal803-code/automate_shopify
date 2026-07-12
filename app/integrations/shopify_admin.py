"""
Day 10: Unified Publishing Pipeline -- push enriched listing data to the
Shopify Admin GraphQL API with exponential backoff, then flip Draft -> Active
on success.

"Publish" means genuinely live and purchasable, not just `status: ACTIVE`
-- found live this session that the two are not the same thing at all:
`status: ACTIVE` with `Channels: 0` is a product no customer can actually
see or buy. `create_product`/`publish_product` both finish with a real
`publishablePublish` call against the store's "Online Store" channel
(`_publish_to_online_store`), gated behind the `read_publications`/
`write_publications` Admin API scopes.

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

import json
import logging
import time
from decimal import Decimal

import httpx
from redis.asyncio import Redis

from app.core.config import Settings
from app.core.retry import RetryableError, retry_with_backoff
from app.schemas.enrichment import ProductCategory
from app.services.token_bucket_redis import try_consume

logger = logging.getLogger("integrations.shopify_admin")

_TOKEN_BUCKET_KEY = "shopify_admin:api_throttle"

# User's explicit ask: auto-choose category and product type, not leave
# them blank ("Choose a product category" empty in the admin -- found
# live this session). Real Shopify Standard Product Taxonomy IDs,
# confirmed via live `taxonomy.categories(search: ...)` introspection
# against the real store, not guessed -- our own 8-value ProductCategory
# is coarser than Shopify's taxonomy tree, so this maps each to the
# closest real top-level (or near-top-level) category rather than
# inventing a 1:1 scheme that doesn't exist. HEALTH and BEAUTY both map
# to Shopify's single top-level "Health & Beauty" -- Shopify's taxonomy
# doesn't split them at that level either. ACCESSORIES has no clean
# universal top-level match in Shopify's tree (it nests differently
# under Apparel/Electronics/Home) -- "Apparel & Accessories" is the
# closest reasonable default, not a precise fit. OTHER intentionally has
# no entry -- Shopify's `category` field is left unset rather than
# guessing one.
_CATEGORY_TAXONOMY_IDS: dict[ProductCategory, str] = {
    ProductCategory.HEALTH: "gid://shopify/TaxonomyCategory/hb",
    ProductCategory.BEAUTY: "gid://shopify/TaxonomyCategory/hb",
    ProductCategory.ELECTRONICS: "gid://shopify/TaxonomyCategory/el",
    ProductCategory.HOME: "gid://shopify/TaxonomyCategory/hg",
    ProductCategory.FASHION: "gid://shopify/TaxonomyCategory/aa",
    ProductCategory.ACCESSORIES: "gid://shopify/TaxonomyCategory/aa",
    ProductCategory.TOYS: "gid://shopify/TaxonomyCategory/tg",
}

# `productType` is a plain free-text field (distinct from the structured
# `category` above) -- a human-readable label, not a taxonomy ID. OTHER
# gets a real (if generic) label here, unlike `category` above, since an
# empty productType is a worse default than a vague-but-present one.
_CATEGORY_DISPLAY_NAMES: dict[ProductCategory, str] = {
    ProductCategory.HEALTH: "Health & Beauty",
    ProductCategory.BEAUTY: "Health & Beauty",
    ProductCategory.ELECTRONICS: "Electronics",
    ProductCategory.HOME: "Home & Garden",
    ProductCategory.FASHION: "Apparel & Accessories",
    ProductCategory.ACCESSORIES: "Apparel & Accessories",
    ProductCategory.TOYS: "Toys & Games",
    ProductCategory.OTHER: "General",
}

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
      inventoryItem {
        id
      }
    }
    userErrors {
      field
      message
    }
  }
}
"""

# Real inventory tracking, found missing live this session (a user
# screenshot showed a real published product's variant with "Inventory
# not tracked" in the Shopify admin). `fulfillsOnlineOrders` is the real
# criterion for "a location worth stocking for this online store" --
# confirmed via live schema introspection this session that `Location`
# has no `isPrimary` field on this API version, so unlike
# `_publish_to_online_store`'s name-based "Online Store" publication
# lookup, there's no single canonical flag to key off; the first
# fulfillable location is a reasonable, real default. Looked up fresh
# each call, same "store-specific, never hardcode a GID" reasoning as
# the Online Store publication lookup.
LOCATIONS_QUERY = """
query locations {
  locations(first: 10) {
    nodes {
      id
      fulfillsOnlineOrders
    }
  }
}
"""

# `productVariantsBulkUpdate`'s own `inventoryQuantities` input only
# works at variant *creation* time -- confirmed live this session via a
# real, explicit Shopify error ("Inventory quantities can only be
# provided during create. To update inventory for existing variants, use
# inventoryAdjustQuantities") when tried against a variant that already
# existed (which is always true by the time this app sets price, since
# `productSet`/`productUpdate` already created it). `inventorySetQuantities`
# (not `inventoryAdjustQuantities`, which is delta-based) is the correct
# mutation for a system that owns/knows the real absolute quantity, per
# its own real, live-read description ("Only use this mutation if calling
# on behalf of a system that acts as the source of truth for inventory
# quantities") -- confirmed live end-to-end this session against a real
# product/variant.
INVENTORY_SET_QUANTITIES_MUTATION = """
mutation inventorySetQuantities($input: InventorySetQuantitiesInput!) {
  inventorySetQuantities(input: $input) {
    inventoryAdjustmentGroup {
      changes {
        name
        delta
      }
    }
    userErrors {
      field
      message
      code
    }
  }
}
"""

# `inventorySetQuantities` only works at a location the item is already
# "stocked" (activated) at -- confirmed live this session via a real
# error (`ITEM_NOT_STOCKED_AT_LOCATION`) when the first
# `fulfillsOnlineOrders` location happened not to be the one a fresh
# variant was actually activated at (a store with more than one active
# location -- a brand-new variant is only auto-activated at *one* of
# them, not all). Querying the item's own real inventory levels first is
# what makes `_set_inventory_quantity` correct regardless of how many
# locations a store has or which one is "first" in the list.
INVENTORY_ITEM_LEVELS_QUERY = """
query inventoryItemLevels($id: ID!) {
  inventoryItem(id: $id) {
    inventoryLevels(first: 10) {
      nodes {
        location {
          id
        }
      }
    }
  }
}
"""

# Fallback for the (rarer) case where a variant's inventory item isn't
# yet activated anywhere -- `inventoryActivate` both activates it at a
# location AND sets its starting quantity there in one call, confirmed
# via live schema introspection this session.
INVENTORY_ACTIVATE_MUTATION = """
mutation inventoryActivate($inventoryItemId: ID!, $locationId: ID!, $available: Int!) {
  inventoryActivate(inventoryItemId: $inventoryItemId, locationId: $locationId, available: $available) {
    inventoryLevel {
      id
    }
    userErrors {
      field
      message
    }
  }
}
"""

# Module 1 (autonomous product discovery) / Day 10: `productSet` is the
# real, current way to create-or-update a product's title/description/
# tags/status/SEO *and* attach real media in one call -- confirmed via
# live schema introspection against a real dev store (this session) that
# `ProductInput` (the input `productCreate`/`productUpdate` used) has no
# `files`/`images` field at all on this pinned API version
# (`SHOPIFY_ADMIN_API_VERSION`); Shopify moved product media onto a
# unified `media`/`Media` model, and `ProductSetInput` (not `ProductInput`)
# is the input type that actually exposes it, via `files: [FileSetInput!]`
# (`originalSource`/`alt`/`contentType`). Replaces both `productCreate`
# (no `identifier`, a brand-new product) and `productUpdate` (`identifier:
# {id: ...}`, an existing one) -- one mutation, one code path, instead of
# two. `variants` is deliberately omitted from the input (Shopify
# auto-creates a default variant exactly like the old productCreate did);
# price is still set via the existing, unchanged `productVariantsBulkUpdate`
# call right after, to keep this change scoped to fixing media, not also
# rewriting how price is set. `synchronous: true` returns the real,
# finished product state directly instead of a `ProductSetOperation` the
# caller would otherwise have to poll.
PRODUCT_SET_MUTATION = """
mutation productSet($input: ProductSetInput!, $identifier: ProductSetIdentifiers) {
  productSet(input: $input, identifier: $identifier, synchronous: true) {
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

# Day 10 [CRITICAL]-adjacent gap, found and closed this session: a product
# with `status: ACTIVE` is NOT the same thing as a product visible/
# purchasable anywhere -- confirmed live (a real product created and
# priced correctly still showed `Channels: 0` in the admin). Publishing to
# a sales channel is a distinct action (`publishablePublish` against a
# `Publication` id), gated behind the `read_publications`/
# `write_publications` Admin API scopes (BLOCKED-ON-HUMAN #26 in
# STATUS.md until this session, when the scope was granted and a new
# token issued). "Online Store" is looked up by name each call rather
# than a hardcoded GID -- publication ids are store-specific and a
# hardcoded one would silently break on any store other than the exact
# dev store this was verified against.
PUBLICATIONS_QUERY = """
query publications {
  publications(first: 25) {
    nodes {
      id
      name
    }
  }
}
"""

PUBLISHABLE_PUBLISH_MUTATION = """
mutation publishablePublish($id: ID!, $input: [PublicationInput!]!) {
  publishablePublish(id: $id, input: $input) {
    userErrors {
      field
      message
    }
  }
}
"""

ONLINE_STORE_PUBLICATION_NAME = "Online Store"


# 3D Model Generation Engine: `productSet`'s own docs (confirmed via live
# schema introspection this session) say list fields -- `files` included
# -- fully sync on every call: any existing entry not re-included by
# `id` is deleted, not left alone. Confirmed live end-to-end against a
# real (throwaway) product this session: creating a product with 2
# images, then calling productSet again with those 2 existing media
# `id`s plus one new file, left all 3 present; omitting the 2 existing
# ids would have deleted them. This query is what makes that safe --
# fetched immediately before every attach_model_3d call, never cached,
# since it must reflect whatever media the product actually has *right
# now*, not what this app assumes it has.
STAGED_UPLOADS_CREATE_MUTATION = """
mutation stagedUploadsCreate($input: [StagedUploadInput!]!) {
  stagedUploadsCreate(input: $input) {
    stagedTargets {
      url
      resourceUrl
      parameters {
        name
        value
      }
    }
    userErrors {
      field
      message
    }
  }
}
"""

PRODUCT_MEDIA_QUERY = """
query productMedia($id: ID!) {
  product(id: $id) {
    media(first: 50) {
      nodes {
        id
        status
      }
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

# AI-Powered Shopify Category Metafields: real, live-caught finding this
# session -- `productSet`'s `metafields` input is *also* a list field
# with the same destructive semantics as `files` (see PRODUCT_MEDIA_QUERY's
# own docstring): confirmed live that writing one new metafield in a
# separate `productSet` call silently deleted an unrelated, previously-set
# one (`custom.source_url`) that wasn't re-included. `PRODUCT_METAFIELDS_QUERY`
# is what makes `_attach_metafields_preserving_existing` safe -- same
# "re-fetch and re-include everything, never assume a partial list is
# safe" fix as the media-attach methods.
PRODUCT_METAFIELDS_QUERY = """
query productMetafields($id: ID!) {
  product(id: $id) {
    metafields(first: 250) {
      nodes {
        namespace
        key
        value
        type
      }
    }
  }
}
"""

# Real Shopify category metafields (Color, Pattern, Material, ...) are
# `list.metaobject_reference` -- not a plain string -- confirmed via live
# schema introspection this session (`standardMetafieldDefinitionTemplates`).
# The real reference chain, confirmed by actually enabling the Color
# definition and inspecting the resulting metaobject definition's fields:
# Product.metafield("shopify.color-pattern") -> a Metaobject instance
# (type `shopify--color-pattern`) -> that metaobject's own
# `color_taxonomy_reference`/`pattern_taxonomy_reference` fields point at
# a real, fixed TaxonomyValue. Confirmed live: Color and Pattern share
# the *same* metaobject type/definition (both are "required" fields on
# it) -- a color-only entry needs a real Pattern value too, which is why
# `_get_or_create_color_pattern_metaobject` defaults to the real "Solid"
# TaxonomyValue when no pattern was separately inferred.
COLOR_PATTERN_METAOBJECT_TYPE = "shopify--color-pattern"
COLOR_PATTERN_METAFIELD_NAMESPACE = "shopify"
COLOR_PATTERN_METAFIELD_KEY = "color-pattern"

# The Color/Pattern taxonomy attribute and its real allowed-value list
# are shared across every category this session checked (Home & Garden,
# Electronics, Apparel & Accessories all returned the identical `Color`
# attribute id `gid://shopify/TaxonomyAttribute/1`) -- Home & Garden is
# used here purely as a stable, always-available category to query that
# shared list from, not because Color/Pattern are Home & Garden-specific.
_CANONICAL_TAXONOMY_CATEGORY_ID = "gid://shopify/TaxonomyCategory/hg"

TAXONOMY_ATTRIBUTE_VALUES_QUERY = """
query taxonomyAttributeValues($id: ID!) {
  node(id: $id) {
    ... on TaxonomyCategory {
      attributes(first: 20) {
        nodes {
          __typename
          ... on TaxonomyChoiceListAttribute {
            name
            values(first: 250) {
              nodes {
                id
                name
              }
            }
          }
        }
      }
    }
  }
}
"""

METAOBJECT_BY_HANDLE_QUERY = """
query metaobjectByHandle($handle: MetaobjectHandleInput!) {
  metaobjectByHandle(handle: $handle) {
    id
  }
}
"""

METAOBJECT_CREATE_MUTATION = """
mutation metaobjectCreate($metaobject: MetaobjectCreateInput!) {
  metaobjectCreate(metaobject: $metaobject) {
    metaobject {
      id
      handle
    }
    userErrors {
      field
      message
      code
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

    async def _publish_to_online_store(self, client: httpx.AsyncClient, product_gid: str) -> None:
        """
        `status: ACTIVE` alone never makes a product visible/purchasable
        anywhere -- confirmed live this session. Called at the end of both
        create_product and publish_product so "this method returned
        successfully" actually means "this product is live," not just
        "this product's status field says ACTIVE while genuinely invisible."
        """
        pub_data = await self._post_graphql(client, PUBLICATIONS_QUERY, {})
        publications = pub_data["publications"]["nodes"]
        online_store = next((p for p in publications if p["name"] == ONLINE_STORE_PUBLICATION_NAME), None)
        if online_store is None:
            raise ShopifyAdminError(f"no '{ONLINE_STORE_PUBLICATION_NAME}' publication found on this store")

        publish_data = await self._post_graphql(
            client,
            PUBLISHABLE_PUBLISH_MUTATION,
            {"id": product_gid, "input": [{"publicationId": online_store["id"]}]},
        )
        result = publish_data["publishablePublish"]
        if result["userErrors"]:
            raise ShopifyAdminError(f"publishablePublish userErrors: {result['userErrors']}")

    async def _get_fulfillable_location_id(self, client: httpx.AsyncClient) -> str:
        """
        Real inventory tracking needs a real location to stock -- looked
        up fresh each call, same "store-specific, never hardcode a GID"
        reasoning as `_publish_to_online_store`'s Online Store lookup.
        The first location with `fulfillsOnlineOrders: true` is used;
        `Location` has no `isPrimary` field on this API version
        (confirmed via live schema introspection this session), so
        that's the most meaningful real criterion available for "a
        location worth stocking for this online store."
        """
        location_data = await self._post_graphql(client, LOCATIONS_QUERY, {})
        locations = location_data["locations"]["nodes"]
        fulfillable = next((loc for loc in locations if loc["fulfillsOnlineOrders"]), None)
        if fulfillable is None:
            raise ShopifyAdminError("no location with fulfillsOnlineOrders=true found on this store")
        return fulfillable["id"]

    async def _set_inventory_quantity(
        self, client: httpx.AsyncClient, *, inventory_item_gid: str, quantity: int
    ) -> None:
        """
        Sets the real available quantity for a just-priced variant.

        Queries the item's own real inventory levels first, and targets
        whichever location it's already activated at -- `inventorySetQuantities`
        only works at a location the item is already "stocked" at
        (confirmed live this session via a real `ITEM_NOT_STOCKED_AT_LOCATION`
        error when guessing a location instead). If the item genuinely
        isn't activated anywhere yet (no existing inventory levels at
        all), falls back to `inventoryActivate` at the first
        `fulfillsOnlineOrders` location, which activates and sets the
        starting quantity in one call.
        """
        levels_data = await self._post_graphql(client, INVENTORY_ITEM_LEVELS_QUERY, {"id": inventory_item_gid})
        existing_levels = levels_data["inventoryItem"]["inventoryLevels"]["nodes"]

        if existing_levels:
            location_gid = existing_levels[0]["location"]["id"]
            data = await self._post_graphql(
                client,
                INVENTORY_SET_QUANTITIES_MUTATION,
                {
                    "input": {
                        "name": "available",
                        "reason": "correction",
                        "ignoreCompareQuantity": True,
                        "quantities": [
                            {"inventoryItemId": inventory_item_gid, "locationId": location_gid, "quantity": quantity}
                        ],
                    }
                },
            )
            result = data["inventorySetQuantities"]
            if result["userErrors"]:
                raise ShopifyAdminError(f"inventorySetQuantities userErrors: {result['userErrors']}")
            return

        location_gid = await self._get_fulfillable_location_id(client)
        activate_data = await self._post_graphql(
            client,
            INVENTORY_ACTIVATE_MUTATION,
            {"inventoryItemId": inventory_item_gid, "locationId": location_gid, "available": quantity},
        )
        activate_result = activate_data["inventoryActivate"]
        if activate_result["userErrors"]:
            raise ShopifyAdminError(f"inventoryActivate userErrors: {activate_result['userErrors']}")

    @staticmethod
    def _to_product_gid(shopify_product_id: str) -> str:
        """
        Real, live-caught bug this session (not code-review-only):
        `product_repo.mark_published` stores whatever `create_product`/
        `publish_product` returned into `Product.shopify_product_id` --
        and both of those return the *full* GID (`result["product"]["id"]`
        /`product_gid`), not the bare numeric id. Every caller that reads
        `product.shopify_product_id` back out of the database (the Day 11
        inventory sync daemon's `update_price`, the lifecycle daemon's
        `set_availability`, and this session's `attach_model_3d`/
        `attach_product_video`) was therefore blindly prepending
        `gid://shopify/Product/` onto an already-full GID, producing a
        genuinely invalid id (`gid://shopify/Product/gid://shopify/Product/123`)
        that Shopify correctly rejected -- confirmed live, reproduced
        against a real product this session. `publish_product` itself is
        the one caller that was never affected: it's given
        `product.source_product_id` (the bare id AutoDS's webhook payload
        uses), not `product.shopify_product_id`. This helper makes every
        call site tolerant of either shape -- already-a-GID passes
        through unchanged, a bare numeric id gets the prefix -- so the
        same bug class can't reappear at a future call site that also
        happens to receive `product.shopify_product_id` directly.
        """
        if shopify_product_id.startswith("gid://shopify/Product/"):
            return shopify_product_id
        return f"gid://shopify/Product/{shopify_product_id}"

    @staticmethod
    def _build_body_html(bullet_points: list[str], faqs: list[dict] | None) -> str:
        """
        Module 4 (AI creative -- content extension): appends a simple FAQ
        section after the existing bullet-point list when the AI provider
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
        """Module 4 (AI creative -- content extension): Shopify's ProductInput.seo maps 1:1 onto the AI provider's meta_title/meta_description."""
        if not meta_title and not meta_description:
            return None
        seo: dict = {}
        if meta_title:
            seo["title"] = meta_title
        if meta_description:
            seo["description"] = meta_description
        return seo

    @staticmethod
    def _build_variant_bulk_input(
        *, variant_gid: str, listed_price: Decimal, cost: Decimal | None, track_inventory: bool = False
    ) -> dict:
        """
        `ProductVariantsBulkInput.inventoryItem.cost` (confirmed via live
        schema introspection this session) is what actually drives
        Shopify admin's Cost/Profit/Margin display on the product page --
        found genuinely missing live (a real published product showed
        `Cost -- Profit -- Margin --`, not just unset by choice). Setting
        it is optional (`cost=None` -- e.g. `update_price`'s pre-existing
        callers that don't have a cost figure at hand) rather than
        required, so this one shared builder serves every price-setting
        call site without forcing a signature change on ones that don't
        have `raw_cost` in scope.

        `track_inventory=True` (create_product/publish_product's own
        default, via Settings.inventory_tracking_enabled) sets
        `InventoryItem.tracked = true` -- found missing live this session
        (a user screenshot showed "Inventory not tracked" on a real
        published product) -- and `inventoryPolicy: CONTINUE`. Deliberately
        CONTINUE, not DENY: the actual available quantity this app sets
        (see `_set_inventory_quantity`) is a rough placeholder or a
        periodically-synced supplier count, never a real-time feed --
        DENY would risk silently blocking a real sale the moment that
        number happens to read zero.
        """
        variant: dict = {"id": variant_gid, "price": str(listed_price)}
        inventory_item: dict = {}
        if cost is not None:
            inventory_item["cost"] = str(cost)
        if track_inventory:
            inventory_item["tracked"] = True
            variant["inventoryPolicy"] = "CONTINUE"
        if inventory_item:
            variant["inventoryItem"] = inventory_item
        return variant

    @staticmethod
    def _build_files_input(image_urls: list[str] | None, image_alt_texts: list[str] | None) -> list[dict] | None:
        """
        `FileSetInput` (confirmed via live schema introspection this
        session): `originalSource` is the source image URL Shopify fetches
        and hosts itself, `contentType: IMAGE` is required (this field has
        no default), `alt` is optional per-image alt text. Paired by
        index with `image_urls` -- a missing/short `image_alt_texts` list
        just means those images get no alt text, never an index error.
        """
        if not image_urls:
            return None
        alt_texts = image_alt_texts or []
        files = []
        for index, url in enumerate(image_urls):
            entry: dict = {"originalSource": url, "contentType": "IMAGE"}
            if index < len(alt_texts) and alt_texts[index]:
                entry["alt"] = alt_texts[index]
            files.append(entry)
        return files

    @staticmethod
    def _build_category_input(category: ProductCategory | None) -> dict:
        """
        `productType` (free text) always gets a real label when a
        category is known, including OTHER -- an empty productType is a
        worse default than a vague one. `category` (the structured
        taxonomy `ID`) is only included when a real mapping exists (see
        `_CATEGORY_TAXONOMY_IDS`'s own docstring for why OTHER has none)
        -- Shopify's own "Choose a product category" stays correctly
        empty rather than being sent a guessed/wrong ID.
        """
        if category is None:
            return {}
        fields: dict = {"productType": _CATEGORY_DISPLAY_NAMES[category]}
        taxonomy_id = _CATEGORY_TAXONOMY_IDS.get(category)
        if taxonomy_id is not None:
            fields["category"] = taxonomy_id
        return fields

    @staticmethod
    def _build_source_url_metafield(source_url: str | None) -> list[dict] | None:
        """
        A real, clickable link back to the original supplier/marketplace
        listing a discovery-sourced product was found from -- user's
        explicit ask ("where is the link of original thing"). `custom.source_url`,
        `type: "url"` (a real, standard Shopify metafield type -- renders
        as an actual clickable link in the admin, not a plain string).
        `None` when the product has no real source URL (webhook-sourced
        products, or a discovery provider that genuinely doesn't report
        one -- see DiscoveredProductCandidate's own docstring) -- no
        metafield is set at all rather than one with an empty/placeholder
        value.
        """
        if not source_url:
            return None
        return [{"namespace": "custom", "key": "source_url", "value": source_url, "type": "url"}]

    async def create_product(
        self,
        *,
        title: str,
        bullet_points: list[str],
        seo_search_terms: list[str],
        listed_price: Decimal,
        cost: Decimal | None = None,
        category: ProductCategory | None = None,
        image_urls: list[str] | None = None,
        meta_title: str | None = None,
        meta_description: str | None = None,
        image_alt_texts: list[str] | None = None,
        faqs: list[dict] | None = None,
        inventory_quantity: int | None = None,
        source_url: str | None = None,
    ) -> str:
        """
        Module 1 (autonomous product discovery): creates a brand-new
        Shopify product via productSet (no `identifier` -- distinct from
        publish_product, which updates a product AutoDS already created
        as a Draft). Only called when Product.needs_shopify_product_creation
        is set (see app.tasks.product_pipeline._quality_price_review_and_publish).
        Returns the new product's GID.

        `image_urls`/`image_alt_texts` are genuinely attached now (via
        `productSet`'s `files` input -- see `_build_files_input` and this
        module's own mutation-level docstring for why `productCreate`
        never could). `cost` (the supplier's raw per-item cost, distinct
        from `listed_price`) populates Shopify's own Cost/Profit/Margin
        calculator -- see `_build_variant_bulk_input`. `inventory_quantity`,
        when given and `Settings.inventory_tracking_enabled`, turns on
        real Shopify inventory tracking and sets this starting quantity
        (see `_set_inventory_quantity`) -- found missing live this
        session (a real published product showed "Inventory not tracked").
        `source_url`, when given, attaches a real clickable metafield
        linking back to the original supplier/marketplace listing --
        see `_build_source_url_metafield`.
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
        files_input = self._build_files_input(image_urls, image_alt_texts)
        if files_input:
            variables["input"]["files"] = files_input
        variables["input"].update(self._build_category_input(category))
        metafields_input = self._build_source_url_metafield(source_url)
        if metafields_input:
            variables["input"]["metafields"] = metafields_input

        async with httpx.AsyncClient() as client:
            data = await self._post_graphql(client, PRODUCT_SET_MUTATION, variables)
            result = data["productSet"]
            if result["userErrors"]:
                raise ShopifyAdminError(f"productSet userErrors: {result['userErrors']}")

            product_gid = result["product"]["id"]
            variant_nodes = result["product"]["variants"]["nodes"]
            if not variant_nodes:
                raise ShopifyAdminError(f"newly created product {product_gid} has no default variant")
            variant_gid = variant_nodes[0]["id"]

            price_data = await self._post_graphql(
                client,
                VARIANTS_BULK_UPDATE_MUTATION,
                {
                    "productId": product_gid,
                    "variants": [
                        self._build_variant_bulk_input(
                            variant_gid=variant_gid,
                            listed_price=listed_price,
                            cost=cost,
                            track_inventory=self._settings.inventory_tracking_enabled,
                        )
                    ],
                },
            )
            price_result = price_data["productVariantsBulkUpdate"]
            if price_result["userErrors"]:
                raise ShopifyAdminError(f"productVariantsBulkUpdate userErrors: {price_result['userErrors']}")

            if self._settings.inventory_tracking_enabled and inventory_quantity is not None:
                inventory_item_gid = price_result["productVariants"][0]["inventoryItem"]["id"]
                await self._set_inventory_quantity(
                    client, inventory_item_gid=inventory_item_gid, quantity=inventory_quantity
                )

            await self._publish_to_online_store(client, product_gid)

        return product_gid

    async def publish_product(
        self,
        *,
        shopify_product_id: str,
        title: str,
        bullet_points: list[str],
        seo_search_terms: list[str],
        listed_price: Decimal,
        cost: Decimal | None = None,
        category: ProductCategory | None = None,
        meta_title: str | None = None,
        meta_description: str | None = None,
        image_alt_texts: list[str] | None = None,
        faqs: list[dict] | None = None,
        inventory_quantity: int | None = None,
    ) -> str:
        """
        Sets title/description/tags/price and flips status to ACTIVE in one
        mutation. Returns the confirmed Shopify product GID. Raises
        ShopifyAdminError on any userErrors -- callers must not treat a
        200 response with userErrors as success. `inventory_quantity` --
        see `create_product`'s own docstring.

        Unlike `create_product`, this path never receives `image_urls` at
        all (see `app.tasks.product_pipeline._quality_price_review_and_publish`)
        -- by design, not an oversight: this path is only ever called for
        a product AutoDS already imported and already gave real images to
        directly in Shopify, so there's nothing new to attach here.
        `image_alt_texts` is still accepted but not applied -- doing so
        for *already-existing* images needs their real Shopify media IDs
        (a `Product.media` query this path doesn't make) rather than
        `productSet`'s `files.originalSource`, which re-uploads from a
        URL and would duplicate, not relabel, AutoDS's own images. A real
        fix is a distinct, smaller follow-up from the `create_product`
        media fix, not the same one.
        """
        product_gid = self._to_product_gid(shopify_product_id)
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
        variables["input"].update(self._build_category_input(category))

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
                    "variants": [
                        self._build_variant_bulk_input(
                            variant_gid=variant_gid,
                            listed_price=listed_price,
                            cost=cost,
                            track_inventory=self._settings.inventory_tracking_enabled,
                        )
                    ],
                },
            )
            price_result = price_data["productVariantsBulkUpdate"]
            if price_result["userErrors"]:
                raise ShopifyAdminError(f"productVariantsBulkUpdate userErrors: {price_result['userErrors']}")

            if self._settings.inventory_tracking_enabled and inventory_quantity is not None:
                inventory_item_gid = price_result["productVariants"][0]["inventoryItem"]["id"]
                await self._set_inventory_quantity(
                    client, inventory_item_gid=inventory_item_gid, quantity=inventory_quantity
                )

            await self._publish_to_online_store(client, product_gid)

        return result["product"]["id"]

    async def _attach_file_preserving_existing_media(
        self, *, shopify_product_id: str, original_source: str, content_type: str, alt_text: str, caller: str
    ) -> None:
        """
        Shared by attach_model_3d and attach_product_video: re-fetches
        and re-references the product's current media by `id` rather
        than calling productSet with only the new file. `files` is a
        list field, and productSet replaces the entire list with
        whatever's included in the call, silently deleting any existing
        image/media not re-included (see PRODUCT_MEDIA_QUERY's docstring
        for how this was confirmed live, not assumed -- both callers
        attach to an *already-published* product that already has real
        photos on it). Raises ShopifyAdminError if the post-attach media
        count ever comes back lower than before the call -- a real
        safety net against a future regression in this merge logic
        silently eating a live product's existing media.

        `caller` is only used to make the error message identify which
        of the two public methods actually failed.

        Real, live-caught edge case this session: a product can genuinely
        have a media entry stuck in `FAILED` status (e.g. a prior upload
        whose source image/video Shopify couldn't process) -- re-
        referencing a FAILED entry's `id` in `productSet.files` is
        itself rejected by Shopify with a real userError ("File ... is in
        the FAILED state and cannot be associated with a product"), which
        would otherwise permanently block ever attaching anything new to
        that product. FAILED entries are dropped rather than preserved --
        there's nothing usable to protect there, and Shopify already
        considers them unusable.
        """
        product_gid = self._to_product_gid(shopify_product_id)
        async with httpx.AsyncClient() as client:
            media_data = await self._post_graphql(client, PRODUCT_MEDIA_QUERY, {"id": product_gid})
            existing_media = [
                media for media in media_data["product"]["media"]["nodes"] if media["status"] != "FAILED"
            ]
            files_input = [{"id": media["id"]} for media in existing_media] + [
                {"originalSource": original_source, "contentType": content_type, "alt": alt_text}
            ]

            data = await self._post_graphql(
                client,
                PRODUCT_SET_MUTATION,
                {"input": {"files": files_input}, "identifier": {"id": product_gid}},
            )
            result = data["productSet"]
            if result["userErrors"]:
                raise ShopifyAdminError(f"productSet ({caller}) userErrors: {result['userErrors']}")

            post_media_data = await self._post_graphql(client, PRODUCT_MEDIA_QUERY, {"id": product_gid})
            post_count = len(post_media_data["product"]["media"]["nodes"])
            if post_count < len(existing_media):
                raise ShopifyAdminError(
                    f"{caller}: media count dropped from {len(existing_media)} to {post_count} "
                    f"on product {shopify_product_id} -- refusing to treat this as success"
                )

    async def attach_model_3d(
        self,
        *,
        shopify_product_id: str,
        alt_text: str,
        model_url: str | None = None,
        model_bytes: bytes | None = None,
    ) -> str:
        """
        3D Model Generation Engine: attaches a generated GLB (see
        app.integrations.three_d_generation /
        app.tasks.three_d_generation_tasks) to an *already-published*
        product's media, for Shopify's native 360-degree/AR-compatible
        product viewer -- `FileContentType.MODEL_3D` (confirmed via live
        schema introspection this session).

        Accepts exactly one of `model_url` (a provider-hosted URL, e.g.
        the self-hosted services/image-to-3d-api microservice's own
        output) or `model_bytes` (HuggingFaceSpaceThreeDProvider's
        downloaded-from-gradio_client output, which has no URL of its
        own -- uploaded via `_stage_upload_bytes` first, same
        `resource: MODEL_3D` staged-upload flow `attach_product_video`
        uses for `resource: VIDEO`). Returns the resolved
        `original_source` actually sent to Shopify, same reasoning as
        `attach_product_video`'s return value.
        """
        if (model_url is None) == (model_bytes is None):
            raise ShopifyAdminError("attach_model_3d requires exactly one of model_url or model_bytes")

        if model_bytes is not None:
            async with httpx.AsyncClient() as client:
                model_url = await self._stage_upload_bytes(
                    client,
                    content=model_bytes,
                    filename=f"product-model-{shopify_product_id}.glb",
                    mime_type="model/gltf-binary",
                    resource="MODEL_3D",
                )

        await self._attach_file_preserving_existing_media(
            shopify_product_id=shopify_product_id,
            original_source=model_url,
            content_type="MODEL_3D",
            alt_text=alt_text,
            caller="attach_model_3d",
        )
        return model_url

    async def _stage_upload_bytes(
        self, client: httpx.AsyncClient, *, content: bytes, filename: str, mime_type: str, resource: str
    ) -> str:
        """
        Real, documented two-step Shopify upload flow (confirmed via
        live schema introspection this session, `resource: VIDEO` and
        `MODEL_3D` both real, current enum values on
        `StagedUploadTargetGenerateUploadResource`): `stagedUploadsCreate`
        returns a presigned upload target (`url` + ordered `parameters`);
        POST the file bytes there directly (never through this app's own
        GraphQL endpoint), then use the returned `resourceUrl` as
        `originalSource` in a normal productSet call, exactly like a
        provider-hosted URL. This is what makes it possible to attach a
        video this app generated in-process (SlideshowVideoProvider --
        raw bytes, no public URL of our own) without standing up any
        object storage/static file hosting of our own.
        """
        stage_data = await self._post_graphql(
            client,
            STAGED_UPLOADS_CREATE_MUTATION,
            {
                "input": [
                    {
                        "resource": resource,
                        "filename": filename,
                        "mimeType": mime_type,
                        "httpMethod": "POST",
                        "fileSize": str(len(content)),
                    }
                ]
            },
        )
        result = stage_data["stagedUploadsCreate"]
        if result["userErrors"]:
            raise ShopifyAdminError(f"stagedUploadsCreate userErrors: {result['userErrors']}")
        targets = result["stagedTargets"]
        if not targets:
            raise ShopifyAdminError("stagedUploadsCreate returned no staged targets")
        target = targets[0]

        # Order matters for this presigned POST (S3/GCS-compatible
        # semantics): every returned parameter must be sent as a form
        # field *before* the file field itself, or the upload is
        # rejected -- a plain dict (not a list of tuples) is used here
        # deliberately: real, live-verified this session that httpx
        # 0.28.1's AsyncClient raises `RuntimeError: Attempted to send a
        # sync request with an AsyncClient instance` when `data` is
        # passed as a list of tuples alongside `files` (reproduced with
        # a trivial httpbin.org request, not Shopify/GCS-specific) --
        # a dict avoids that code path entirely while still preserving
        # field order (Python dicts are insertion-ordered, and every
        # parameter name Shopify returns here is unique).
        form_fields = {param["name"]: param["value"] for param in target["parameters"]}
        upload_response = await client.post(
            target["url"], data=form_fields, files={"file": (filename, content, mime_type)}
        )
        if upload_response.status_code not in (200, 201, 204):
            raise ShopifyAdminError(
                f"staged upload to {target['url']} failed: "
                f"{upload_response.status_code} {upload_response.text}"
            )
        return target["resourceUrl"]

    async def attach_product_video(
        self,
        *,
        shopify_product_id: str,
        alt_text: str,
        video_url: str | None = None,
        video_bytes: bytes | None = None,
    ) -> str:
        """
        Video Generation Engine: attaches a generated product-showcase
        clip (see app.integrations.video_generation /
        app.tasks.video_generation_tasks) to an *already-published*
        product's media -- `FileContentType.VIDEO` (confirmed via live
        schema introspection this session). Distinct from
        `EXTERNAL_VIDEO`, which is for YouTube/Vimeo links specifically.

        Accepts exactly one of `video_url` (a provider-hosted URL, e.g.
        the LTX-Video microservice's own output -- Shopify fetches it
        directly) or `video_bytes` (SlideshowVideoProvider's in-process
        output, which has no URL of its own -- uploaded via
        `_stage_upload_bytes` first to get a real `resourceUrl`, then
        attached exactly the same way). Returns the resolved
        `original_source` actually sent to Shopify (the given
        `video_url`, or the staged `resourceUrl` when `video_bytes` was
        given) -- callers persist this rather than a placeholder string,
        since it's a real, dereferenceable reference to what got
        attached even before Shopify's own async transcoding finishes.
        """
        if (video_url is None) == (video_bytes is None):
            raise ShopifyAdminError("attach_product_video requires exactly one of video_url or video_bytes")

        if video_bytes is not None:
            async with httpx.AsyncClient() as client:
                video_url = await self._stage_upload_bytes(
                    client,
                    content=video_bytes,
                    filename=f"product-video-{shopify_product_id}.mp4",
                    mime_type="video/mp4",
                    resource="VIDEO",
                )

        await self._attach_file_preserving_existing_media(
            shopify_product_id=shopify_product_id,
            original_source=video_url,
            content_type="VIDEO",
            alt_text=alt_text,
            caller="attach_product_video",
        )
        return video_url

    # --- AI-Powered Shopify Category Metafields -----------------------------

    @staticmethod
    def _slugify(value: str) -> str:
        """A stable, deterministic metaobject handle from a real value name (e.g. "Dark Brown" -> "dark-brown")."""
        return "-".join(value.strip().lower().split())

    async def _fetch_taxonomy_choice_values(self, client: httpx.AsyncClient) -> dict[str, dict[str, str]]:
        """
        Fetches every real, allowed value for every choice-list taxonomy
        attribute (Color, Pattern, ...) in one call, keyed
        `{attribute_name: {value_name_lowercased: taxonomy_value_gid}}` --
        this is what makes "validate an AI-inferred value against
        Shopify's real allowed taxonomy values, reject anything that
        doesn't match" (the user's own explicit ask) an actual real
        lookup, not a guess. See `_CANONICAL_TAXONOMY_CATEGORY_ID`'s own
        docstring for why Home & Garden is queried regardless of the
        product's own category.
        """
        data = await self._post_graphql(
            client, TAXONOMY_ATTRIBUTE_VALUES_QUERY, {"id": _CANONICAL_TAXONOMY_CATEGORY_ID}
        )
        attributes = data["node"]["attributes"]["nodes"]
        result: dict[str, dict[str, str]] = {}
        for attribute in attributes:
            if attribute["__typename"] != "TaxonomyChoiceListAttribute":
                continue
            result[attribute["name"]] = {
                value["name"].lower(): value["id"] for value in attribute["values"]["nodes"]
            }
        return result

    async def _get_or_create_color_pattern_metaobject(
        self,
        client: httpx.AsyncClient,
        *,
        color_name: str,
        pattern_name: str | None,
        taxonomy_values: dict[str, dict[str, str]],
    ) -> str | None:
        """
        Resolves a real Color (+ Pattern, defaulting to the real "Solid"
        TaxonomyValue when none was separately inferred -- see this
        module's own COLOR_PATTERN_METAOBJECT_TYPE docstring for why
        Pattern is required even for a color-only entry) to a real,
        reusable Metaobject reference. Returns `None` if `color_name`
        doesn't match any real Shopify taxonomy value -- the caller must
        not write a category metafield with an unresolved value (the
        user's explicit "reject values that don't match Shopify's
        accepted format" requirement); it falls back to a plain
        `custom.color` metafield instead.
        """
        color_gid = taxonomy_values.get("Color", {}).get(color_name.lower())
        if color_gid is None:
            logger.warning(
                "_get_or_create_color_pattern_metaobject: %r is not a real Shopify Color taxonomy value, "
                "falling back to a custom metafield",
                color_name,
            )
            return None

        resolved_pattern_name = pattern_name or "Solid"
        pattern_gid = taxonomy_values.get("Pattern", {}).get(resolved_pattern_name.lower())
        if pattern_gid is None:
            if pattern_name is not None:
                logger.warning(
                    "_get_or_create_color_pattern_metaobject: %r is not a real Shopify Pattern taxonomy "
                    "value, defaulting to Solid instead of rejecting the color",
                    pattern_name,
                )
            resolved_pattern_name = "Solid"
            pattern_gid = taxonomy_values.get("Pattern", {}).get("solid")
        if pattern_gid is None:
            # Genuinely shouldn't happen ("Solid" is a real, confirmed
            # value this session) -- defensive, not a silent guess.
            raise ShopifyAdminError('Real Shopify Pattern taxonomy value "Solid" not found -- cannot build a color-pattern metaobject')

        handle = self._slugify(f"{color_name}-{resolved_pattern_name}")
        lookup_data = await self._post_graphql(
            client, METAOBJECT_BY_HANDLE_QUERY, {"handle": {"type": COLOR_PATTERN_METAOBJECT_TYPE, "handle": handle}}
        )
        existing = lookup_data["metaobjectByHandle"]
        if existing is not None:
            return existing["id"]

        label = color_name if resolved_pattern_name == "Solid" else f"{color_name} {resolved_pattern_name}"
        create_data = await self._post_graphql(
            client,
            METAOBJECT_CREATE_MUTATION,
            {
                "metaobject": {
                    "type": COLOR_PATTERN_METAOBJECT_TYPE,
                    "handle": handle,
                    "fields": [
                        {"key": "label", "value": label},
                        {"key": "color_taxonomy_reference", "value": json.dumps([color_gid])},
                        {"key": "pattern_taxonomy_reference", "value": pattern_gid},
                    ],
                }
            },
        )
        result = create_data["metaobjectCreate"]
        if result["userErrors"]:
            raise ShopifyAdminError(f"metaobjectCreate userErrors: {result['userErrors']}")
        return result["metaobject"]["id"]

    async def _attach_metafields_preserving_existing(
        self, client: httpx.AsyncClient, *, shopify_product_id: str, new_metafields: list[dict]
    ) -> None:
        """
        Real, live-caught bug this session: `productSet`'s `metafields`
        input is *also* a list field with the same destructive semantics
        as `files` (see PRODUCT_METAFIELDS_QUERY's own docstring) --
        confirmed live that writing one new metafield in a separate
        `productSet` call silently deleted an unrelated, previously-set
        one. Re-fetches every existing metafield first and re-includes
        all of them (new entries override an existing one with the same
        namespace+key) in one call, same "never assume a partial list is
        safe" fix as `_attach_file_preserving_existing_media`.

        Excludes the `global` namespace when re-including existing
        metafields -- a second real, live-caught finding: `global.title_tag`/
        `global.description_tag` are Shopify's own read-derived mirror of
        `ProductSetInput.seo.title`/`.description` (set once, at publish
        time, via `_build_seo_input`), not independent user-writable
        metafields -- re-submitting them through the generic `metafields`
        list produces a real `"Key must be unique within this namespace"`
        userError. They don't need "preserving" here at all: they
        regenerate from the `seo` field on their own.
        """
        product_gid = self._to_product_gid(shopify_product_id)
        existing_data = await self._post_graphql(client, PRODUCT_METAFIELDS_QUERY, {"id": product_gid})
        existing = existing_data["product"]["metafields"]["nodes"]

        merged: dict[tuple[str, str], dict] = {
            (m["namespace"], m["key"]): {"namespace": m["namespace"], "key": m["key"], "value": m["value"], "type": m["type"]}
            for m in existing
            if m["namespace"] != "global"
        }
        for metafield in new_metafields:
            merged[(metafield["namespace"], metafield["key"])] = metafield

        data = await self._post_graphql(
            client,
            PRODUCT_SET_MUTATION,
            {"input": {"metafields": list(merged.values())}, "identifier": {"id": product_gid}},
        )
        result = data["productSet"]
        if result["userErrors"]:
            raise ShopifyAdminError(f"productSet (attach_category_metafields) userErrors: {result['userErrors']}")

    async def attach_category_metafields(
        self, *, shopify_product_id: str, attributes: dict[str, str]
    ) -> dict[str, str]:
        """
        AI-Powered Shopify Category Metafields: writes whichever
        attributes are given (already priority/confidence-filtered by
        the caller -- see app/tasks/attribute_inference_tasks.py; this
        method just writes, it doesn't decide what qualifies). `color`
        (+ `pattern`, if also given) resolve to the real, confirmed
        metaobject-reference mechanism (`_get_or_create_color_pattern_metaobject`);
        every other key (`material`, `target_gender`, `age_group`,
        `safety_certifications`, `care_instructions`, ...) is written as
        a plain `custom.<key>` metafield -- a real, working fallback for
        attributes whose true Shopify category-metafield mechanism
        hasn't been individually confirmed live yet (see this app's
        STATUS.md for the honest phased-scope note).

        Returns `{attribute_key: "category_metafield" | "custom_metafield"}`
        for whichever attributes were actually written, so the caller can
        record the real write path per attribute in the audit log.
        """
        attributes = {key: value for key, value in attributes.items() if value}
        if not attributes:
            return {}

        write_paths: dict[str, str] = {}
        new_metafields: list[dict] = []

        color_name = attributes.get("color")
        pattern_name = attributes.get("pattern")
        if color_name:
            async with httpx.AsyncClient() as client:
                taxonomy_values = await self._fetch_taxonomy_choice_values(client)
                metaobject_gid = await self._get_or_create_color_pattern_metaobject(
                    client, color_name=color_name, pattern_name=pattern_name, taxonomy_values=taxonomy_values
                )
            if metaobject_gid is not None:
                new_metafields.append(
                    {
                        "namespace": COLOR_PATTERN_METAFIELD_NAMESPACE,
                        "key": COLOR_PATTERN_METAFIELD_KEY,
                        "value": json.dumps([metaobject_gid]),
                        "type": "list.metaobject_reference",
                    }
                )
                write_paths["color"] = "category_metafield"
                if pattern_name:
                    write_paths["pattern"] = "category_metafield"
            else:
                new_metafields.append(
                    {"namespace": "custom", "key": "color", "value": color_name, "type": "single_line_text_field"}
                )
                write_paths["color"] = "custom_metafield"
                if pattern_name:
                    new_metafields.append(
                        {"namespace": "custom", "key": "pattern", "value": pattern_name, "type": "single_line_text_field"}
                    )
                    write_paths["pattern"] = "custom_metafield"
        elif pattern_name:
            # Pattern with no color given -- the shared color-pattern
            # metaobject needs a real color reference (see this class's
            # own docstring on why), so there's no clean category-metafield
            # path for a pattern-only attribute. Real data still reaches
            # the product, just via the custom fallback.
            new_metafields.append(
                {"namespace": "custom", "key": "pattern", "value": pattern_name, "type": "single_line_text_field"}
            )
            write_paths["pattern"] = "custom_metafield"

        for key, value in attributes.items():
            if key in ("color", "pattern"):
                continue
            new_metafields.append({"namespace": "custom", "key": key, "value": value, "type": "single_line_text_field"})
            write_paths[key] = "custom_metafield"

        async with httpx.AsyncClient() as client:
            await self._attach_metafields_preserving_existing(
                client, shopify_product_id=shopify_product_id, new_metafields=new_metafields
            )

        return write_paths

    async def update_price(self, *, shopify_product_id: str, listed_price: Decimal, cost: Decimal | None = None) -> None:
        """
        Day 11: pushes a supplier-cost-driven price change for an
        already-published product. Reuses the same
        productVariantsBulkUpdate mutation `publish_product`'s price
        step uses -- price still lives on the variant, not the product.
        `cost` keeps Shopify's own Cost/Profit/Margin display in sync
        with a real supplier cost change too, not just the listed price.
        """
        product_gid = self._to_product_gid(shopify_product_id)
        async with httpx.AsyncClient() as client:
            variant_gid = await self._get_default_variant_gid(client, product_gid)
            price_data = await self._post_graphql(
                client,
                VARIANTS_BULK_UPDATE_MUTATION,
                {
                    "productId": product_gid,
                    "variants": [self._build_variant_bulk_input(variant_gid=variant_gid, listed_price=listed_price, cost=cost)],
                },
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
        product_gid = self._to_product_gid(shopify_product_id)
        status = "ACTIVE" if is_available else "DRAFT"
        async with httpx.AsyncClient() as client:
            data = await self._post_graphql(client, PRODUCT_UPDATE_MUTATION, {"input": {"id": product_gid, "status": status}})
            result = data["productUpdate"]
            if result["userErrors"]:
                raise ShopifyAdminError(f"productUpdate userErrors: {result['userErrors']}")
