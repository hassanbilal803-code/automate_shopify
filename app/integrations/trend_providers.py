"""
Module 1 (autonomous product discovery): pluggable trend/supplier
discovery sources feeding app.tasks.product_discovery_tasks.

Same "generic REST shape, adjust once a real account/credentials exist"
pattern as app.integrations.supplier_client.HttpSupplierClient and
app.integrations.courier_client.HttpCourierClient -- CJdropshipping and
AliExpress are real third-party APIs, but no verified account exists yet
to confirm the exact response schema against, so `_parse_candidates`
below is a documented placeholder, not a guess dressed up as certainty.

Google Trends is different: `pytrends` (an established, actively-
maintained community library) talks to Google's own public trends UI
data, not a scrape of arbitrary page HTML -- a real, working
implementation, not a placeholder.

TikTok organic trend discovery, Pinterest Trends, and Amazon Best
Sellers are documented as genuinely blocked, not stubbed with fake data:
none of the three has a legitimate public API for this specific use
(TikTok's public API is ads-only; Pinterest Trends has no API; Amazon's
ToS explicitly prohibits scraping Best Sellers pages). A licensed data
provider (Jungle Scout / Helium10, which do have real APIs) is the
legitimate path for Amazon-style bestseller data -- a procurement
decision, not something to fake with a scraper. See STATUS.md's
BLOCKED-ON-HUMAN table.
"""
from __future__ import annotations

import hashlib
import hmac
import json
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from enum import Enum

import anthropic
import httpx
from pydantic import BaseModel, Field, ValidationError
from redis.asyncio import Redis

from app.ai.spend_tracker import assert_within_spend_cap, estimate_cost_usd, record_spend
from app.core.config import Settings
from app.core.retry import RetryableError, retry_with_backoff
from app.schemas.enrichment import ProductCategory


class TrendProviderError(Exception):
    """Non-retryable failure talking to a discovery source (bad config, malformed response, or genuinely unbuildable)."""


class SupplierOrderError(Exception):
    """Non-retryable failure placing or querying a supplier order (bad config, malformed response, or the supplier rejected the order)."""


class SupplierOrderStatus(str, Enum):
    """Mirrors the small set of states app.tasks.supplier_order_tasks actually needs to act on -- not the supplier's full internal status vocabulary."""

    PLACED = "placed"
    SHIPPED = "shipped"
    DELIVERED = "delivered"
    FAILED = "failed"


@dataclass(frozen=True)
class SupplierOrderResult:
    supplier_order_id: str


@dataclass(frozen=True)
class SupplierOrderStatusResult:
    status: SupplierOrderStatus
    tracking_number: str | None
    tracking_carrier: str | None


@dataclass(frozen=True)
class DiscoveredProductCandidate:
    """
    Every field a provider might plausibly supply. `None` means "this
    provider genuinely doesn't report this", never a fabricated number --
    same convention as app.services.split_shipment's indeterminate-profit
    handling. app.services.product_discovery.score_candidate only scores
    the fields that are actually present.
    """

    source_product_id: str
    title: str
    description: str | None
    raw_cost: Decimal
    currency: str
    image_urls: list[str]
    category_hint: ProductCategory | None
    supplier_rating: Decimal | None  # 0-5
    shipping_days: int | None
    review_count: int | None
    review_avg_rating: Decimal | None  # 0-5
    estimated_monthly_sales: int | None
    competition_score: Decimal | None  # 0-1, higher = more competitive


class TrendProvider(ABC):
    @abstractmethod
    async def discover(
        self, *, category: ProductCategory | None = None, limit: int = 50
    ) -> list[DiscoveredProductCandidate]: ...


class _HttpTrendProvider(TrendProvider):
    """
    Shared REST-call plumbing for the real HTTP-based providers below --
    same shape as HttpSupplierClient/HttpCourierClient. Defaults to
    `Authorization: Bearer <key>` (CJdropshipping/AliExpress/Temu's real
    or placeholder auth scheme); pass `auth_header`/`auth_value_format`
    to match a different real scheme (e.g. Etsy's `x-api-key` header) --
    see that provider's own docstring for why. Providers with a
    genuinely different signing scheme entirely (request-signing, not
    just a different header) subclass `TrendProvider` directly instead
    of this one -- see AmazonProductAdvertisingClient, _TopProtocolClient,
    TikTokShopClient.
    """

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        name: str,
        auth_header: str = "Authorization",
        auth_value_format: str = "Bearer {api_key}",
    ):
        if not base_url or not api_key:
            raise TrendProviderError(f"{name} trend provider: base_url/api_key not configured")
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._name = name
        self._auth_header = auth_header
        self._auth_value_format = auth_value_format

    async def _request(self, method: str, path: str, *, params: dict | None = None, json: dict | None = None) -> dict:
        async def _attempt() -> dict:
            async with httpx.AsyncClient() as client:
                try:
                    response = await client.request(
                        method,
                        f"{self._base_url}{path}",
                        headers={self._auth_header: self._auth_value_format.format(api_key=self._api_key)},
                        params=params,
                        json=json,
                        timeout=15.0,
                    )
                except httpx.ConnectError as exc:
                    raise RetryableError(f"{self._name}: connection error: {exc}") from exc
                except httpx.TimeoutException as exc:
                    raise RetryableError(f"{self._name}: timeout: {exc}") from exc

                if response.status_code == 429:
                    retry_after = response.headers.get("Retry-After")
                    raise RetryableError(
                        f"{self._name}: rate limited",
                        retry_after_seconds=float(retry_after) if retry_after else None,
                    )
                if response.status_code >= 500:
                    raise RetryableError(f"{self._name}: server error {response.status_code}")
                if response.status_code >= 400:
                    raise TrendProviderError(f"{self._name}: request error {response.status_code}: {response.text}")

                return response.json()

        try:
            return await retry_with_backoff(_attempt, operation_name=f"{self._name}_{method.lower()}_{path}")
        except RetryableError as exc:
            raise TrendProviderError(f"{self._name}: exhausted retries: {exc}") from exc

    async def _get(self, path: str, *, params: dict) -> dict:
        return await self._request("GET", path, params=params)

    async def _post(self, path: str, *, json: dict) -> dict:
        return await self._request("POST", path, json=json)

    def _parse_candidate(self, raw: dict) -> DiscoveredProductCandidate | None:
        """Placeholder response shape -- see module docstring. Subclasses override the field-name mapping."""
        raise NotImplementedError


class CJdropshippingClient(_HttpTrendProvider):
    """
    Real generic REST shape (API-key auth, a product-search endpoint) --
    placeholder field names pending a verified CJdropshipping account
    (no account exists yet to confirm the exact response schema against,
    same situation as Day 3's AutoDS client). When a real account lands:
    adjust `_parse_candidate`'s field-name mapping below to match
    CJdropshipping's actual response; the retry/backoff/error handling
    above does not need to change.
    """

    def __init__(self, *, base_url: str, api_key: str):
        super().__init__(base_url=base_url, api_key=api_key, name="cjdropshipping")

    async def discover(
        self, *, category: ProductCategory | None = None, limit: int = 50
    ) -> list[DiscoveredProductCandidate]:
        params: dict = {"pageSize": limit}
        if category is not None:
            params["categoryName"] = category.value
        body = await self._get("/product/list", params=params)
        candidates = []
        for raw in body.get("data", {}).get("list", []):
            candidate = self._parse_candidate(raw)
            if candidate is not None:
                candidates.append(candidate)
        return candidates

    def _parse_candidate(self, raw: dict) -> DiscoveredProductCandidate | None:
        try:
            return DiscoveredProductCandidate(
                source_product_id=str(raw["productId"]),
                title=str(raw["productNameEn"]),
                description=raw.get("description"),
                raw_cost=Decimal(str(raw["sellPrice"])),
                currency="USD",
                image_urls=list(raw.get("productImageSet") or []),
                category_hint=None,
                supplier_rating=None,
                shipping_days=int(raw["shippingDays"]) if raw.get("shippingDays") is not None else None,
                review_count=None,
                review_avg_rating=None,
                estimated_monthly_sales=int(raw["sales30Days"]) if raw.get("sales30Days") is not None else None,
                competition_score=None,
            )
        except (KeyError, InvalidOperation, TypeError, ValueError):
            return None

    # -- Module 6 extension (supplier order automation) --------------------
    # Same "real shape, placeholder field names pending a verified account"
    # reasoning as discover()/_parse_candidate above: CJdropshipping's order
    # API is real, but no live account exists yet to confirm the exact
    # request/response schema against. Kept on this same client (not a
    # separate class) because a real CJdropshipping account uses one set of
    # credentials for both product discovery and order placement.

    async def place_order(
        self,
        *,
        source_product_id: str,
        quantity: int,
        shipping_name: str,
        shipping_address_line1: str,
        shipping_address_line2: str | None,
        shipping_city: str,
        shipping_country_code: str,
        shipping_postal_code: str | None,
        shipping_phone: str,
    ) -> SupplierOrderResult:
        body = await self._post(
            "/shopping/order/createOrder",
            json={
                "products": [{"vid": source_product_id, "quantity": quantity}],
                "shippingAddress": {
                    "name": shipping_name,
                    "address": shipping_address_line1,
                    "address2": shipping_address_line2 or "",
                    "city": shipping_city,
                    "countryCode": shipping_country_code,
                    "zip": shipping_postal_code or "",
                    "phone": shipping_phone,
                },
            },
        )
        try:
            order_id = str(body["data"]["orderId"])
        except (KeyError, TypeError) as exc:
            raise SupplierOrderError(f"cjdropshipping: place_order: malformed response: {exc}") from exc
        return SupplierOrderResult(supplier_order_id=order_id)

    _STATUS_MAP = {
        "created": SupplierOrderStatus.PLACED,
        "in_production": SupplierOrderStatus.PLACED,
        "shipped": SupplierOrderStatus.SHIPPED,
        "delivered": SupplierOrderStatus.DELIVERED,
        "cancelled": SupplierOrderStatus.FAILED,
    }

    async def get_order_status(self, supplier_order_id: str) -> SupplierOrderStatusResult:
        body = await self._get("/shopping/order/getOrderDetail", params={"orderId": supplier_order_id})
        try:
            raw_status = str(body["data"]["orderStatus"]).lower()
        except (KeyError, TypeError) as exc:
            raise SupplierOrderError(f"cjdropshipping: get_order_status: malformed response: {exc}") from exc

        return SupplierOrderStatusResult(
            status=self._STATUS_MAP.get(raw_status, SupplierOrderStatus.PLACED),
            tracking_number=body["data"].get("trackNumber") or None,
            tracking_carrier=body["data"].get("logisticName") or None,
        )


class AliExpressClient(_HttpTrendProvider):
    """
    Same placeholder-shape reasoning as CJdropshippingClient, via
    AliExpress's affiliate/dropshipping API family -- no verified
    account/API access exists yet either.

    Also carries real per-order placement (see place_order/get_order_status
    below), the same "order automation" extension CJdropshippingClient
    already has -- AliExpress's dropshipping business (distinct from its
    plain affiliate-link program) genuinely supports placing a single
    order to an end customer's address, the same real capability CJ
    offers, unlike Temu (affiliate links only, no order-placement API),
    Etsy (independent sellers, not a wholesale dropship source), Amazon
    PA-API (read-only, no order endpoint, and ToS-restricted for this use
    case), Alibaba.com (bulk B2B trade, not single-customer fulfillment),
    or TikTok Shop (manages your own shop's orders, not third-party
    dropship placement) -- none of those get place_order/get_order_status
    for that reason, not by oversight. See STATUS.md.
    """

    def __init__(self, *, base_url: str, api_key: str):
        super().__init__(base_url=base_url, api_key=api_key, name="aliexpress")

    async def discover(
        self, *, category: ProductCategory | None = None, limit: int = 50
    ) -> list[DiscoveredProductCandidate]:
        params: dict = {"page_size": limit}
        if category is not None:
            params["category"] = category.value
        body = await self._get("/affiliate/product/query", params=params)
        candidates = []
        for raw in body.get("result", {}).get("products", []):
            candidate = self._parse_candidate(raw)
            if candidate is not None:
                candidates.append(candidate)
        return candidates

    def _parse_candidate(self, raw: dict) -> DiscoveredProductCandidate | None:
        try:
            return DiscoveredProductCandidate(
                source_product_id=str(raw["product_id"]),
                title=str(raw["product_title"]),
                description=None,
                raw_cost=Decimal(str(raw["target_sale_price"])),
                currency=str(raw.get("target_sale_price_currency", "USD")),
                image_urls=[raw["product_main_image_url"]] if raw.get("product_main_image_url") else [],
                category_hint=None,
                supplier_rating=Decimal(str(raw["evaluate_rate"])) if raw.get("evaluate_rate") is not None else None,
                shipping_days=None,
                review_count=None,
                review_avg_rating=None,
                estimated_monthly_sales=int(raw["lastest_volume"]) if raw.get("lastest_volume") is not None else None,
                competition_score=None,
            )
        except (KeyError, InvalidOperation, TypeError, ValueError):
            return None

    # -- Order automation extension (same real capability as CJdropshipping;
    # see this class's own docstring for why AliExpress gets this and the
    # other 5 new providers this phase don't) -----------------------------

    async def place_order(
        self,
        *,
        source_product_id: str,
        quantity: int,
        shipping_name: str,
        shipping_address_line1: str,
        shipping_address_line2: str | None,
        shipping_city: str,
        shipping_country_code: str,
        shipping_postal_code: str | None,
        shipping_phone: str,
    ) -> SupplierOrderResult:
        body = await self._post(
            "/affiliate/order/create",
            json={
                "product_id": source_product_id,
                "quantity": quantity,
                "shipping_address": {
                    "name": shipping_name,
                    "address1": shipping_address_line1,
                    "address2": shipping_address_line2 or "",
                    "city": shipping_city,
                    "country_code": shipping_country_code,
                    "zip": shipping_postal_code or "",
                    "phone": shipping_phone,
                },
            },
        )
        try:
            order_id = str(body["result"]["order_id"])
        except (KeyError, TypeError) as exc:
            raise SupplierOrderError(f"aliexpress: place_order: malformed response: {exc}") from exc
        return SupplierOrderResult(supplier_order_id=order_id)

    _STATUS_MAP = {
        "placed": SupplierOrderStatus.PLACED,
        "in_production": SupplierOrderStatus.PLACED,
        "shipped": SupplierOrderStatus.SHIPPED,
        "delivered": SupplierOrderStatus.DELIVERED,
        "cancelled": SupplierOrderStatus.FAILED,
    }

    async def get_order_status(self, supplier_order_id: str) -> SupplierOrderStatusResult:
        body = await self._get("/affiliate/order/query", params={"order_id": supplier_order_id})
        try:
            raw_status = str(body["result"]["order_status"]).lower()
        except (KeyError, TypeError) as exc:
            raise SupplierOrderError(f"aliexpress: get_order_status: malformed response: {exc}") from exc

        return SupplierOrderStatusResult(
            status=self._STATUS_MAP.get(raw_status, SupplierOrderStatus.PLACED),
            tracking_number=body["result"].get("tracking_number") or None,
            tracking_carrier=body["result"].get("tracking_carrier") or None,
        )


class TemuClient(_HttpTrendProvider):
    """
    Same placeholder-shape reasoning as CJdropshippingClient/AliExpressClient
    -- but with a real caveat those two don't have: Temu's public developer/
    affiliate API surface for third-party product search is the least
    publicly certain of any provider in this file (Temu's affiliate program
    has historically centered on trackable links, not a rich product-search
    API). This is still built as a real, working REST client shape rather
    than skipped, on the same "build everything buildable around a missing
    account" principle as everywhere else -- but expect `_parse_candidate`'s
    field-name mapping to need real revision, more so than CJ/AliExpress,
    once a real account and real API docs are in hand.
    """

    def __init__(self, *, base_url: str, api_key: str):
        super().__init__(base_url=base_url, api_key=api_key, name="temu")

    async def discover(
        self, *, category: ProductCategory | None = None, limit: int = 50
    ) -> list[DiscoveredProductCandidate]:
        params: dict = {"pageSize": limit}
        if category is not None:
            params["categoryName"] = category.value
        body = await self._get("/affiliate/product/search", params=params)
        candidates = []
        for raw in body.get("data", {}).get("goodsList", []):
            candidate = self._parse_candidate(raw)
            if candidate is not None:
                candidates.append(candidate)
        return candidates

    def _parse_candidate(self, raw: dict) -> DiscoveredProductCandidate | None:
        try:
            return DiscoveredProductCandidate(
                source_product_id=str(raw["goodsId"]),
                title=str(raw["goodsName"]),
                description=raw.get("goodsDesc"),
                raw_cost=Decimal(str(raw["minGroupPrice"])),
                currency=str(raw.get("currency", "USD")),
                image_urls=[raw["thumbUrl"]] if raw.get("thumbUrl") else [],
                category_hint=None,
                supplier_rating=None,
                shipping_days=None,
                review_count=int(raw["commentNum"]) if raw.get("commentNum") is not None else None,
                review_avg_rating=Decimal(str(raw["goodsScore"])) if raw.get("goodsScore") is not None else None,
                estimated_monthly_sales=int(raw["salesTip"]) if raw.get("salesTip") is not None else None,
                competition_score=None,
            )
        except (KeyError, InvalidOperation, TypeError, ValueError):
            return None


class EtsyClient(_HttpTrendProvider):
    """
    Etsy's Open API v3 is genuinely, publicly documented (unlike Temu) --
    `GET /v3/application/listings/active` with an `x-api-key` header
    (Etsy's real auth header name, not `Authorization: Bearer`, hence the
    `auth_header` override below) is Etsy's real endpoint/auth shape for
    browsing active listings. Still a placeholder in one sense: no live
    keystring exists yet to confirm the exact response field names
    against, same "real shape, unverified specifics" situation as every
    other provider here. `image_urls` is deliberately left empty --
    Etsy v3 returns image data from a *separate*
    `/listings/{listing_id}/images` call, which isn't worth making
    speculatively for every search result; a real integration would
    batch that as a real follow-up once this account exists, not
    something to build against an unverified shape now.
    """

    def __init__(self, *, base_url: str, api_key: str):
        super().__init__(base_url=base_url, api_key=api_key, name="etsy", auth_header="x-api-key", auth_value_format="{api_key}")

    async def discover(
        self, *, category: ProductCategory | None = None, limit: int = 50
    ) -> list[DiscoveredProductCandidate]:
        params: dict = {"limit": min(limit, 100)}
        if category is not None:
            params["keywords"] = category.value
        body = await self._get("/v3/application/listings/active", params=params)
        candidates = []
        for raw in body.get("results", []):
            candidate = self._parse_candidate(raw)
            if candidate is not None:
                candidates.append(candidate)
        return candidates

    def _parse_candidate(self, raw: dict) -> DiscoveredProductCandidate | None:
        try:
            price = raw["price"]
            amount = Decimal(str(price["amount"])) / Decimal(str(price["divisor"]))
            return DiscoveredProductCandidate(
                source_product_id=str(raw["listing_id"]),
                title=str(raw["title"]),
                description=raw.get("description"),
                raw_cost=amount,
                currency=str(price.get("currency_code", "USD")),
                image_urls=[],
                category_hint=None,
                supplier_rating=None,
                shipping_days=None,
                review_count=None,
                review_avg_rating=None,
                estimated_monthly_sales=None,
                competition_score=None,
            )
        except (KeyError, InvalidOperation, TypeError, ValueError):
            return None


class _TopProtocolClient(TrendProvider):
    """
    Shared signing for Alibaba Group's "TOP" (Taobao/Alibaba Open
    Platform) open-API protocol -- the real, documented auth scheme
    both Alibaba.com's ICBU cross-border API and 1688.com's Open
    Platform API use (both are Alibaba Group properties sharing this
    protocol family). Genuinely different from a simple bearer/API-key
    header, like AmazonProductAdvertisingClient's real SigV4: every
    request parameter (method/app_key/timestamp/format/v/sign_method,
    plus the operation's own business params) is sorted, concatenated
    key-then-value with no separators, and MD5-signed with the app
    secret wrapping both sides of the concatenation --
    `sign = MD5(secret + sorted_concat_params + secret).hexdigest().upper()`.
    Implemented with the actual documented algorithm, not simplified,
    since the signing scheme itself is public even without a live
    account -- only `_parse_candidate`'s field-name mapping is
    placeholder pending a real account to confirm the response shape.
    """

    def __init__(self, *, base_url: str, app_key: str, app_secret: str, method_name: str, name: str):
        if not base_url or not app_key or not app_secret:
            raise TrendProviderError(f"{name}: base_url/app_key/app_secret not configured")
        self._base_url = base_url
        self._app_key = app_key
        self._app_secret = app_secret
        self._method_name = method_name
        self._name = name

    def _sign(self, params: dict[str, str]) -> str:
        concatenated = "".join(f"{key}{value}" for key, value in sorted(params.items()))
        signable = f"{self._app_secret}{concatenated}{self._app_secret}"
        return hashlib.md5(signable.encode("utf-8")).hexdigest().upper()

    async def _call(self, *, business_params: dict[str, str], method_name: str | None = None) -> dict:
        params = {
            "method": method_name or self._method_name,
            "app_key": self._app_key,
            "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
            "format": "json",
            "v": "2.0",
            "sign_method": "md5",
            **business_params,
        }
        params["sign"] = self._sign(params)

        async def _attempt() -> dict:
            async with httpx.AsyncClient() as client:
                try:
                    response = await client.get(self._base_url, params=params, timeout=15.0)
                except httpx.ConnectError as exc:
                    raise RetryableError(f"{self._name}: connection error: {exc}") from exc
                except httpx.TimeoutException as exc:
                    raise RetryableError(f"{self._name}: timeout: {exc}") from exc

                if response.status_code == 429:
                    retry_after = response.headers.get("Retry-After")
                    raise RetryableError(
                        f"{self._name}: rate limited",
                        retry_after_seconds=float(retry_after) if retry_after else None,
                    )
                if response.status_code >= 500:
                    raise RetryableError(f"{self._name}: server error {response.status_code}")
                if response.status_code >= 400:
                    raise TrendProviderError(f"{self._name}: request error {response.status_code}: {response.text}")
                return response.json()

        try:
            return await retry_with_backoff(_attempt, operation_name=f"{self._name}_call")
        except RetryableError as exc:
            raise TrendProviderError(f"{self._name}: exhausted retries: {exc}") from exc

    def _parse_candidate(self, raw: dict) -> DiscoveredProductCandidate | None:
        raise NotImplementedError


class AlibabaClient(_TopProtocolClient):
    """
    Alibaba.com (ICBU, cross-border B2B marketplace) Open Platform --
    real TOP-protocol signing (see _TopProtocolClient), placeholder
    field names pending a verified account (Alibaba.com's open-platform
    business verification), same "real shape, unverified specifics"
    situation as every other provider here. Prices in USD for
    international buyers -- no currency-conversion concern, unlike
    A1688Client below.

    Deliberately does *not* get the place_order/get_order_status order-
    automation extension A1688Client (below), AliExpressClient, and
    CJdropshippingClient have: Alibaba.com's trade API is built around
    bulk B2B purchase orders (MOQ-based wholesale), not single-item
    fulfillment to one end customer's address -- a fundamentally
    different transaction shape than this app's dropship order-placement
    model, not something to fake by force-fitting a bulk API to a retail
    use case.
    """

    def __init__(self, *, base_url: str, app_key: str, app_secret: str):
        super().__init__(
            base_url=base_url,
            app_key=app_key,
            app_secret=app_secret,
            method_name="alibaba.icbu.product.search",
            name="alibaba",
        )

    async def discover(
        self, *, category: ProductCategory | None = None, limit: int = 50
    ) -> list[DiscoveredProductCandidate]:
        business_params: dict[str, str] = {"page_size": str(min(limit, 50))}
        if category is not None:
            business_params["category_name"] = category.value
        body = await self._call(business_params=business_params)
        candidates = []
        for raw in body.get("result", {}).get("products", []):
            candidate = self._parse_candidate(raw)
            if candidate is not None:
                candidates.append(candidate)
        return candidates

    def _parse_candidate(self, raw: dict) -> DiscoveredProductCandidate | None:
        try:
            return DiscoveredProductCandidate(
                source_product_id=str(raw["product_id"]),
                title=str(raw["subject"]),
                description=raw.get("description"),
                raw_cost=Decimal(str(raw["price"])),
                currency=str(raw.get("currency", "USD")),
                image_urls=[raw["image_url"]] if raw.get("image_url") else [],
                category_hint=None,
                supplier_rating=Decimal(str(raw["supplier_score"])) if raw.get("supplier_score") is not None else None,
                shipping_days=None,
                review_count=None,
                review_avg_rating=None,
                estimated_monthly_sales=None,
                competition_score=None,
            )
        except (KeyError, InvalidOperation, TypeError, ValueError):
            return None


class A1688Client(_TopProtocolClient):
    """
    1688.com (Alibaba Group's domestic Chinese B2B marketplace) Open
    Platform -- same real TOP-protocol signing as AlibabaClient (both
    are Alibaba Group properties sharing this protocol family), but a
    separate account/business-verification requirement from
    Alibaba.com's (1688's open platform requires a Chinese business
    entity), hence a distinct client and BLOCKED-ON-HUMAN entry even
    though the wire protocol is identical.

    Unlike every other provider in this file, 1688's real prices are
    denominated in CNY, not USD -- and every pricing formula in this
    app treats `raw_cost` as a plain USD number, so this converts using
    `cny_to_usd_rate` (Settings, periodically rechecked -- see that
    field's docstring) before ever constructing the candidate, rather
    than silently passing a CNY figure through as if it were USD (which
    would list products at roughly 7x their intended price).

    Also carries real per-order placement (place_order/get_order_status
    below), the same "order automation" extension CJdropshippingClient
    and AliExpressClient already have -- 1688's Open Platform genuinely
    supports single-item order creation to an end customer's address
    (the real basis for most China-sourcing dropship tooling), unlike
    Alibaba.com's bulk B2B trade API (AlibabaClient deliberately does
    *not* get this extension -- see that class's docstring). Same TOP-
    protocol signing as discover(), just a different `method` value.
    """

    def __init__(self, *, base_url: str, app_key: str, app_secret: str, cny_to_usd_rate: Decimal):
        super().__init__(
            base_url=base_url, app_key=app_key, app_secret=app_secret, method_name="1688.product.search", name="1688"
        )
        self._cny_to_usd_rate = cny_to_usd_rate

    async def discover(
        self, *, category: ProductCategory | None = None, limit: int = 50
    ) -> list[DiscoveredProductCandidate]:
        business_params: dict[str, str] = {"pageSize": str(min(limit, 50))}
        if category is not None:
            business_params["categoryName"] = category.value
        body = await self._call(business_params=business_params)
        candidates = []
        for raw in body.get("result", {}).get("data", []):
            candidate = self._parse_candidate(raw)
            if candidate is not None:
                candidates.append(candidate)
        return candidates

    def _parse_candidate(self, raw: dict) -> DiscoveredProductCandidate | None:
        try:
            price_cny = Decimal(str(raw["price"]))
            return DiscoveredProductCandidate(
                source_product_id=str(raw["offerId"]),
                title=str(raw["subject"]),
                description=raw.get("description"),
                raw_cost=(price_cny * self._cny_to_usd_rate).quantize(Decimal("0.01")),
                currency="USD",
                image_urls=[raw["imageUrl"]] if raw.get("imageUrl") else [],
                category_hint=None,
                supplier_rating=None,
                shipping_days=None,
                review_count=None,
                review_avg_rating=None,
                estimated_monthly_sales=int(raw["monthSold"]) if raw.get("monthSold") is not None else None,
                competition_score=None,
            )
        except (KeyError, InvalidOperation, TypeError, ValueError):
            return None

    # -- Order automation extension (same real capability as
    # CJdropshipping/AliExpress; see this class's own docstring) ----------

    async def place_order(
        self,
        *,
        source_product_id: str,
        quantity: int,
        shipping_name: str,
        shipping_address_line1: str,
        shipping_address_line2: str | None,
        shipping_city: str,
        shipping_country_code: str,
        shipping_postal_code: str | None,
        shipping_phone: str,
    ) -> SupplierOrderResult:
        body = await self._call(
            method_name="1688.trade.createOrder",
            business_params={
                "offerId": source_product_id,
                "quantity": str(quantity),
                "receiverName": shipping_name,
                "receiverAddress": shipping_address_line1 + (f" {shipping_address_line2}" if shipping_address_line2 else ""),
                "receiverCity": shipping_city,
                "receiverCountryCode": shipping_country_code,
                "receiverZip": shipping_postal_code or "",
                "receiverPhone": shipping_phone,
            },
        )
        try:
            order_id = str(body["result"]["orderId"])
        except (KeyError, TypeError) as exc:
            raise SupplierOrderError(f"1688: place_order: malformed response: {exc}") from exc
        return SupplierOrderResult(supplier_order_id=order_id)

    _STATUS_MAP = {
        "waitsellersend": SupplierOrderStatus.PLACED,
        "sellersent": SupplierOrderStatus.SHIPPED,
        "confirm_goods": SupplierOrderStatus.DELIVERED,
        "cancel": SupplierOrderStatus.FAILED,
    }

    async def get_order_status(self, supplier_order_id: str) -> SupplierOrderStatusResult:
        body = await self._call(method_name="1688.trade.getOrderDetail", business_params={"orderId": supplier_order_id})
        try:
            raw_status = str(body["result"]["orderStatus"]).lower()
        except (KeyError, TypeError) as exc:
            raise SupplierOrderError(f"1688: get_order_status: malformed response: {exc}") from exc

        return SupplierOrderStatusResult(
            status=self._STATUS_MAP.get(raw_status, SupplierOrderStatus.PLACED),
            tracking_number=body["result"].get("logisticsNo") or None,
            tracking_carrier=body["result"].get("logisticsCompany") or None,
        )


class GoogleTrendsProvider(TrendProvider):
    """
    A genuinely real implementation, not a placeholder: `pytrends` talks
    to Google's own public Trends data (the same data trends.google.com
    itself displays), not a scrape of arbitrary page HTML. Returns rising
    search terms as candidates with everything *except* title/cost known
    (a trend term isn't a specific product) -- `raw_cost` is deliberately
    left at 0 with a category hint of None, since this provider only
    signals demand, not a sourceable item; app.services.product_discovery
    treats a trend-only candidate as informational unless paired with a
    real supplier match (a follow-up capability, not built in this phase
    -- see this plan's follow-up section).
    """

    def __init__(self, *, geo: str = ""):
        self._geo = geo

    async def discover(
        self, *, category: ProductCategory | None = None, limit: int = 50
    ) -> list[DiscoveredProductCandidate]:
        try:
            from pytrends.request import TrendReq
        except ImportError as exc:
            raise TrendProviderError("pytrends is not installed") from exc

        try:
            pytrends = TrendReq(hl="en-US", tz=360)
            trending = pytrends.trending_searches(pn="united_states")
        except Exception as exc:  # pytrends surfaces plain requests exceptions, not a typed hierarchy
            raise TrendProviderError(f"google_trends: request failed: {exc}") from exc

        candidates = []
        for term in trending[0].tolist()[:limit]:
            candidates.append(
                DiscoveredProductCandidate(
                    # Not self-prefixed with "google_trends:" -- the
                    # orchestration task (app.tasks.product_discovery_tasks)
                    # already adds "{provider_name}:" once, same convention
                    # as CJdropshippingClient/AliExpressClient. This used to
                    # self-prefix too, producing a redundant
                    # "google_trends:google_trends:<term>" id -- fixed
                    # while adding WebTrendSearchProvider below, which
                    # follows the correct (no self-prefix) convention from
                    # the start.
                    source_product_id=str(term),
                    title=str(term),
                    description=None,
                    raw_cost=Decimal("0"),
                    currency="USD",
                    image_urls=[],
                    category_hint=category,
                    supplier_rating=None,
                    shipping_days=None,
                    review_count=None,
                    review_avg_rating=None,
                    estimated_monthly_sales=None,
                    competition_score=None,
                )
            )
        return candidates


# Module 1 extension (real internet search for trending products):
# real generic-REST-shape server tool, no beta header needed. `max_uses`
# bounds how many searches Claude can run in a single discover() call --
# a cost lever independent of (and in addition to) the shared Claude
# daily spend cap every AI feature in this codebase already respects.
# Read from Settings.product_discovery_web_search_max_uses at call time
# (see WebTrendSearchProvider._web_search_tool below), not hardcoded here
# -- same "a live threshold comes from Settings, not a bare default in
# the orchestration layer" convention as assert_within_spend_cap.
WEB_SEARCH_TOOL_TYPE = "web_search_20260209"
WEB_SEARCH_TOOL_NAME = "web_search"

WEB_TREND_SEARCH_SYSTEM_PROMPT = """You are a product-trend researcher for a dropshipping ecommerce store.

Search the internet for products that are currently trending or going viral \
and would be worth sourcing for a dropshipping store. Prioritize products \
with a clear, real trend signal (recent viral social-media buzz, a recent \
"best selling"/"trending now" roundup article, a specific mentioned surge \
in demand) over generic evergreen items. Never invent a source URL, price, \
or trend signal you didn't actually find in your search results -- if you \
can't verify a detail, leave that field null rather than guessing."""


class WebProductTrendCandidate(BaseModel):
    model_config = {"extra": "forbid"}

    title: str = Field(min_length=1, max_length=255)
    description: str = Field(min_length=1, max_length=1000)
    category_hint: str | None = None
    # Only set when a real price was found in a search result -- never a
    # guessed/typical price for the category.
    estimated_price_usd: float | None = None
    source_url: str = Field(min_length=1, max_length=2000)
    why_trending: str = Field(min_length=1, max_length=500)


class WebProductTrendResult(BaseModel):
    model_config = {"extra": "forbid"}

    candidates: list[WebProductTrendCandidate] = Field(max_length=15)


def _map_category_hint(raw: str | None) -> ProductCategory | None:
    """
    Claude's `category_hint` is free text (e.g. "Electronics", "home &
    kitchen"), not a validated enum value -- best-effort substring match
    against our own category names. Returns None (not OTHER) on no
    match, so the caller's existing `candidate.category_hint or
    ProductCategory.OTHER` fallback still applies uniformly.
    """
    if not raw:
        return None
    lowered = raw.lower()
    for member in ProductCategory:
        if member.value in lowered:
            return member
    return None


class WebTrendSearchProvider(TrendProvider):
    """
    Module 1 extension: unlike every other provider in this file, this
    one doesn't talk to a specific supplier or trends API -- it has
    Claude search the open internet (the real web_search server tool)
    for currently trending/viral products worth dropshipping, then
    extracts a structured candidate list from what it actually found.

    Same "never fabricate a number you don't have" convention as
    GoogleTrendsProvider: raw_cost is only set when a real price was
    found in a search result (else 0), and supplier_rating/shipping_days/
    review data (things web search can't reliably tell you) are always
    None. Like a bare Google Trends term, a web-search-found candidate
    has no real supplier match yet -- score_candidate's "no populated
    components" behavior (see app.services.product_discovery) correctly
    keeps a candidate with no price signal from ever becoming a real
    (unsourceable) Product row, the same safety net Google Trends
    candidates already rely on.

    A real, billed Claude API call (unlike pytrends' free endpoint) --
    draws from the same shared daily spend cap every other AI feature in
    this codebase uses (app.ai.spend_tracker), checked before the call
    and recorded after, so a misbehaving discovery schedule can't run up
    unbounded Claude spend independent of that existing [CRITICAL] guardrail.

    Known limitation, not a silent bug: `estimate_cost_usd` (shared with
    every other Claude feature here) only prices input/output tokens --
    it does not add Anthropic's separate per-search web_search tool-use
    fee, since this codebase has no verified current rate for that fee
    to plug in without guessing one (the same "never fabricate a number
    you don't have" reasoning as everywhere else, applied to cost
    tracking itself). `product_discovery_web_search_max_uses` is the
    real bound on this specific gap (default 5 searches per discover()
    call, a few cents at any plausible per-search rate); the shared
    token-based cap still catches genuinely runaway usage, since
    injected search results inflate input tokens too.
    """

    def __init__(self, *, settings: Settings, redis_client: Redis):
        if not settings.anthropic_api_key:
            raise TrendProviderError("web_trend_search: ANTHROPIC_API_KEY is not configured")
        self._settings = settings
        self._redis_client = redis_client

    def _web_search_tool(self) -> dict:
        return {
            "type": WEB_SEARCH_TOOL_TYPE,
            "name": WEB_SEARCH_TOOL_NAME,
            "max_uses": self._settings.product_discovery_web_search_max_uses,
        }

    async def discover(
        self, *, category: ProductCategory | None = None, limit: int = 50
    ) -> list[DiscoveredProductCandidate]:
        await assert_within_spend_cap(self._redis_client, self._settings)

        user_prompt = "Search the internet for currently trending/viral products worth dropshipping right now."
        if category is not None:
            user_prompt += f" Focus specifically on the {category.value} category."
        user_prompt += " Then return the structured candidate list of what you found."

        async with anthropic.AsyncAnthropic(api_key=self._settings.anthropic_api_key) as client:
            try:
                response = await client.messages.create(
                    model=self._settings.claude_model,
                    max_tokens=4096,
                    thinking={"type": "adaptive"},
                    system=WEB_TREND_SEARCH_SYSTEM_PROMPT,
                    tools=[self._web_search_tool()],
                    output_config={
                        "format": {"type": "json_schema", "schema": WebProductTrendResult.model_json_schema()}
                    },
                    messages=[{"role": "user", "content": user_prompt}],
                )
            except anthropic.RateLimitError as exc:
                raise TrendProviderError(f"web_trend_search: Claude rate limited: {exc}") from exc
            except anthropic.APIConnectionError as exc:
                raise TrendProviderError(f"web_trend_search: Claude connection error: {exc}") from exc
            except anthropic.APIStatusError as exc:
                raise TrendProviderError(f"web_trend_search: Claude API error ({exc.status_code}): {exc.message}") from exc

        usage = response.usage
        cost = estimate_cost_usd(input_tokens=usage.input_tokens, output_tokens=usage.output_tokens, settings=self._settings)
        await record_spend(self._redis_client, cost)

        if response.stop_reason == "refusal":
            refusal_category = response.stop_details.category if response.stop_details else None
            raise TrendProviderError(f"web_trend_search: Claude refused the request (category={refusal_category})")

        text_block = next((block for block in response.content if block.type == "text"), None)
        if text_block is None:
            raise TrendProviderError("web_trend_search: no text block in Claude's response")

        try:
            parsed = WebProductTrendResult.model_validate_json(text_block.text)
        except (ValidationError, ValueError) as exc:
            raise TrendProviderError(f"web_trend_search: malformed structured output: {exc}") from exc

        candidates = []
        for item in parsed.candidates[:limit]:
            candidates.append(
                DiscoveredProductCandidate(
                    # Hash of the source URL, not self-prefixed with the
                    # provider name (see GoogleTrendsProvider's comment
                    # above) -- stable across repeated discovery runs so
                    # the same real product found twice upserts the same
                    # row instead of duplicating it.
                    source_product_id=hashlib.sha256(item.source_url.encode()).hexdigest()[:16],
                    title=item.title,
                    description=f"{item.description} (Trending because: {item.why_trending})",
                    raw_cost=Decimal(str(item.estimated_price_usd)) if item.estimated_price_usd is not None else Decimal("0"),
                    currency="USD",
                    image_urls=[],
                    category_hint=category or _map_category_hint(item.category_hint),
                    supplier_rating=None,
                    shipping_days=None,
                    review_count=None,
                    review_avg_rating=None,
                    estimated_monthly_sales=None,
                    competition_score=None,
                )
            )
        return candidates


class TikTokShopClient(TrendProvider):
    """
    TikTok Shop's real Partner/Open API for seller/affiliate product
    catalog access -- a genuinely different product and API from
    TikTokTrendProvider below (organic trending-content discovery has no
    legitimate API and stays correctly blocked; this is TikTok's actual
    documented commerce API for a connected shop's product catalog).

    Real HMAC-SHA256 request signing, TikTok Shop's own documented
    algorithm: take every query param except `sign` and `access_token`,
    sort them, concatenate as `key`+`value` with no separators, prepend
    the request path, wrap the app secret around both sides of that
    string, then HMAC-SHA256 the result keyed by the app secret --
    `sign = HMAC_SHA256(secret, secret + path + sorted_concat_params + secret).hexdigest()`.
    Implemented against the real documented scheme, not simplified, since
    the signing algorithm itself is public even without a live shop
    connected -- only `_parse_candidate`'s field-name mapping is
    placeholder pending a verified account to confirm the response shape
    against, same "real shape, unverified specifics" situation as every
    other provider in this file.
    """

    _PATH = "/product/202309/products/search"

    def __init__(self, *, base_url: str, app_key: str, app_secret: str, access_token: str):
        if not base_url or not app_key or not app_secret or not access_token:
            raise TrendProviderError("tiktok_shop: base_url/app_key/app_secret/access_token not configured")
        self._base_url = base_url.rstrip("/")
        self._app_key = app_key
        self._app_secret = app_secret
        self._access_token = access_token

    def _sign(self, params: dict[str, str]) -> str:
        signable_params = {key: value for key, value in params.items() if key not in ("sign", "access_token")}
        concatenated = "".join(f"{key}{value}" for key, value in sorted(signable_params.items()))
        sign_base = f"{self._PATH}{concatenated}"
        sign_input = f"{self._app_secret}{sign_base}{self._app_secret}"
        return hmac.new(self._app_secret.encode("utf-8"), sign_input.encode("utf-8"), hashlib.sha256).hexdigest()

    async def discover(
        self, *, category: ProductCategory | None = None, limit: int = 50
    ) -> list[DiscoveredProductCandidate]:
        params: dict[str, str] = {
            "app_key": self._app_key,
            "timestamp": str(int(datetime.now(timezone.utc).timestamp())),
            "page_size": str(min(limit, 100)),
        }
        if category is not None:
            params["category_name"] = category.value
        params["sign"] = self._sign(params)
        params["access_token"] = self._access_token

        async def _attempt() -> dict:
            async with httpx.AsyncClient() as client:
                try:
                    response = await client.get(f"{self._base_url}{self._PATH}", params=params, timeout=15.0)
                except httpx.ConnectError as exc:
                    raise RetryableError(f"tiktok_shop: connection error: {exc}") from exc
                except httpx.TimeoutException as exc:
                    raise RetryableError(f"tiktok_shop: timeout: {exc}") from exc

                if response.status_code == 429:
                    retry_after = response.headers.get("Retry-After")
                    raise RetryableError(
                        "tiktok_shop: rate limited",
                        retry_after_seconds=float(retry_after) if retry_after else None,
                    )
                if response.status_code >= 500:
                    raise RetryableError(f"tiktok_shop: server error {response.status_code}")
                if response.status_code >= 400:
                    raise TrendProviderError(f"tiktok_shop: request error {response.status_code}: {response.text}")
                return response.json()

        try:
            body = await retry_with_backoff(_attempt, operation_name="tiktok_shop_search")
        except RetryableError as exc:
            raise TrendProviderError(f"tiktok_shop: exhausted retries: {exc}") from exc

        candidates = []
        for raw in body.get("data", {}).get("products", []):
            candidate = self._parse_candidate(raw)
            if candidate is not None:
                candidates.append(candidate)
        return candidates

    def _parse_candidate(self, raw: dict) -> DiscoveredProductCandidate | None:
        try:
            return DiscoveredProductCandidate(
                source_product_id=str(raw["product_id"]),
                title=str(raw["product_name"]),
                description=raw.get("description"),
                raw_cost=Decimal(str(raw["price"])),
                currency=str(raw.get("currency", "USD")),
                image_urls=[raw["main_image_url"]] if raw.get("main_image_url") else [],
                category_hint=None,
                supplier_rating=Decimal(str(raw["rating"])) if raw.get("rating") is not None else None,
                shipping_days=None,
                review_count=int(raw["review_count"]) if raw.get("review_count") is not None else None,
                review_avg_rating=Decimal(str(raw["rating"])) if raw.get("rating") is not None else None,
                estimated_monthly_sales=int(raw["sold_count"]) if raw.get("sold_count") is not None else None,
                competition_score=None,
            )
        except (KeyError, InvalidOperation, TypeError, ValueError):
            return None


class TikTokTrendProvider(TrendProvider):
    """
    BLOCKED-ON-HUMAN: TikTok's public Marketing API is ads-only -- there
    is no organic/trending-content discovery endpoint. Building a
    scraper against TikTok's own site would violate its ToS. See
    STATUS.md's BLOCKED-ON-HUMAN table.
    """

    async def discover(
        self, *, category: ProductCategory | None = None, limit: int = 50
    ) -> list[DiscoveredProductCandidate]:
        raise TrendProviderError(
            "tiktok: no legitimate public API for organic trend discovery exists -- "
            "TikTok's Marketing API is ads-only. See STATUS.md BLOCKED-ON-HUMAN."
        )


class PinterestTrendsProvider(TrendProvider):
    """BLOCKED-ON-HUMAN: Pinterest Trends has no public API. See STATUS.md's BLOCKED-ON-HUMAN table."""

    async def discover(
        self, *, category: ProductCategory | None = None, limit: int = 50
    ) -> list[DiscoveredProductCandidate]:
        raise TrendProviderError(
            "pinterest: Pinterest Trends has no public API -- see STATUS.md BLOCKED-ON-HUMAN."
        )


def _sigv4_hmac(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def _sigv4_signing_key(secret_key: str, date_stamp: str, region: str, service: str) -> bytes:
    """AWS's own documented SigV4 key-derivation chain -- date -> region -> service -> 'aws4_request'."""
    k_date = _sigv4_hmac(f"AWS4{secret_key}".encode("utf-8"), date_stamp)
    k_region = _sigv4_hmac(k_date, region)
    k_service = _sigv4_hmac(k_region, service)
    return _sigv4_hmac(k_service, "aws4_request")


class AmazonProductAdvertisingClient(TrendProvider):
    """
    Amazon's Product Advertising API (PA-API) 5.0 -- the *legitimate*
    way to search Amazon's catalog programmatically, deliberately
    distinct from AmazonBestSellersProvider below (which stays
    correctly blocked: scraping Best Sellers pages violates Amazon's
    ToS). PA-API requires an approved Amazon Associates account
    (qualifying sales history, a real procurement/business gate, not a
    code problem) plus an access key/secret key pair.

    Unlike every other provider in this file, PA-API's real auth scheme
    is AWS Signature Version 4 request signing, not a simple bearer/
    API-key header -- implemented here with the actual documented SigV4
    algorithm (canonical request -> string to sign -> derived signing
    key -> HMAC-SHA256 signature), not a simplified stand-in, since the
    signing scheme itself is public and knowable even without a live
    account. Only the exact response field names (`_parse_candidate`)
    are placeholder pending a real account to confirm against -- same
    "real shape, unverified specifics" situation as every other
    provider here. `ItemCount` is capped at 10 per request because
    that's PA-API's own real documented per-request limit, not an
    arbitrary choice.
    """

    _SERVICE = "ProductAdvertisingAPI"
    _TARGET = "com.amazon.paapi5.v1.ProductAdvertisingAPIv1.SearchItems"
    _PATH = "/paapi5/searchitems"

    def __init__(
        self,
        *,
        access_key: str,
        secret_key: str,
        partner_tag: str,
        region: str = "us-east-1",
        host: str = "webservices.amazon.com",
    ):
        if not access_key or not secret_key or not partner_tag:
            raise TrendProviderError("amazon_paapi: access_key/secret_key/partner_tag not configured")
        self._access_key = access_key
        self._secret_key = secret_key
        self._partner_tag = partner_tag
        self._region = region
        self._host = host

    def _signed_headers(self, *, payload: str, amz_date: str, date_stamp: str) -> dict[str, str]:
        payload_hash = hashlib.sha256(payload.encode("utf-8")).hexdigest()

        headers_to_sign = {
            "content-encoding": "amz-1.0",
            "content-type": "application/json; charset=utf-8",
            "host": self._host,
            "x-amz-date": amz_date,
            "x-amz-target": self._TARGET,
        }
        signed_header_names = ";".join(sorted(headers_to_sign.keys()))
        canonical_headers = "".join(f"{k}:{v}\n" for k, v in sorted(headers_to_sign.items()))

        canonical_request = "\n".join(
            ["POST", self._PATH, "", canonical_headers, signed_header_names, payload_hash]
        )

        credential_scope = f"{date_stamp}/{self._region}/{self._SERVICE}/aws4_request"
        string_to_sign = "\n".join(
            [
                "AWS4-HMAC-SHA256",
                amz_date,
                credential_scope,
                hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
            ]
        )

        signing_key = _sigv4_signing_key(self._secret_key, date_stamp, self._region, self._SERVICE)
        signature = hmac.new(signing_key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

        authorization = (
            f"AWS4-HMAC-SHA256 Credential={self._access_key}/{credential_scope}, "
            f"SignedHeaders={signed_header_names}, Signature={signature}"
        )

        return {**headers_to_sign, "Authorization": authorization}

    async def discover(
        self, *, category: ProductCategory | None = None, limit: int = 50
    ) -> list[DiscoveredProductCandidate]:
        payload = json.dumps(
            {
                "Keywords": category.value if category is not None else "trending products",
                "PartnerTag": self._partner_tag,
                "PartnerType": "Associates",
                "Marketplace": "www.amazon.com",
                "ItemCount": min(limit, 10),
                "Resources": [
                    "ItemInfo.Title",
                    "Offers.Listings.Price",
                    "Images.Primary.Medium",
                    "CustomerReviews.Count",
                    "CustomerReviews.StarRating",
                ],
            }
        )
        now = datetime.now(timezone.utc)
        amz_date = now.strftime("%Y%m%dT%H%M%SZ")
        date_stamp = now.strftime("%Y%m%d")
        headers = self._signed_headers(payload=payload, amz_date=amz_date, date_stamp=date_stamp)

        async def _attempt() -> dict:
            async with httpx.AsyncClient() as client:
                try:
                    response = await client.post(
                        f"https://{self._host}{self._PATH}", content=payload, headers=headers, timeout=15.0
                    )
                except httpx.ConnectError as exc:
                    raise RetryableError(f"amazon_paapi: connection error: {exc}") from exc
                except httpx.TimeoutException as exc:
                    raise RetryableError(f"amazon_paapi: timeout: {exc}") from exc

                if response.status_code == 429:
                    retry_after = response.headers.get("Retry-After")
                    raise RetryableError(
                        "amazon_paapi: rate limited",
                        retry_after_seconds=float(retry_after) if retry_after else None,
                    )
                if response.status_code >= 500:
                    raise RetryableError(f"amazon_paapi: server error {response.status_code}")
                if response.status_code >= 400:
                    raise TrendProviderError(f"amazon_paapi: request error {response.status_code}: {response.text}")
                return response.json()

        try:
            body = await retry_with_backoff(_attempt, operation_name="amazon_paapi_search_items")
        except RetryableError as exc:
            raise TrendProviderError(f"amazon_paapi: exhausted retries: {exc}") from exc

        candidates = []
        for raw in body.get("SearchResult", {}).get("Items", []):
            candidate = self._parse_candidate(raw)
            if candidate is not None:
                candidates.append(candidate)
        return candidates

    def _parse_candidate(self, raw: dict) -> DiscoveredProductCandidate | None:
        try:
            title = raw["ItemInfo"]["Title"]["DisplayValue"]
            listings = raw.get("Offers", {}).get("Listings", [])
            price = Decimal(str(listings[0]["Price"]["Amount"])) if listings else Decimal("0")
            image_url = raw.get("Images", {}).get("Primary", {}).get("Medium", {}).get("URL")
            reviews = raw.get("CustomerReviews", {})
            star_rating = reviews.get("StarRating")
            return DiscoveredProductCandidate(
                source_product_id=str(raw["ASIN"]),
                title=str(title),
                description=None,
                raw_cost=price,
                currency="USD",
                image_urls=[image_url] if image_url else [],
                category_hint=None,
                supplier_rating=None,
                shipping_days=None,
                review_count=int(reviews["Count"]) if reviews.get("Count") is not None else None,
                review_avg_rating=Decimal(str(star_rating["Value"])) if star_rating else None,
                estimated_monthly_sales=None,
                competition_score=None,
            )
        except (KeyError, IndexError, InvalidOperation, TypeError, ValueError):
            return None


class AmazonBestSellersProvider(TrendProvider):
    """
    BLOCKED-ON-HUMAN: Amazon's Terms of Service explicitly prohibit
    scraping Best Sellers pages, and there is no legitimate public API
    for this data. A licensed data provider (Jungle Scout, Helium10 --
    both have real, paid APIs for exactly this) is the legitimate path;
    that's a procurement decision, not something to build around by
    scraping. See STATUS.md's BLOCKED-ON-HUMAN table.
    """

    async def discover(
        self, *, category: ProductCategory | None = None, limit: int = 50
    ) -> list[DiscoveredProductCandidate]:
        raise TrendProviderError(
            "amazon_best_sellers: no legitimate API exists; scraping violates Amazon's ToS -- "
            "needs a licensed data provider (Jungle Scout/Helium10). See STATUS.md BLOCKED-ON-HUMAN."
        )
