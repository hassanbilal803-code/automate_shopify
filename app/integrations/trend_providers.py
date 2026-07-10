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

from abc import ABC, abstractmethod
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from enum import Enum

import httpx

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
    """Shared REST-call plumbing for the real HTTP-based providers below -- same shape as HttpSupplierClient/HttpCourierClient."""

    def __init__(self, *, base_url: str, api_key: str, name: str):
        if not base_url or not api_key:
            raise TrendProviderError(f"{name} trend provider: base_url/api_key not configured")
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._name = name

    async def _request(self, method: str, path: str, *, params: dict | None = None, json: dict | None = None) -> dict:
        async def _attempt() -> dict:
            async with httpx.AsyncClient() as client:
                try:
                    response = await client.request(
                        method,
                        f"{self._base_url}{path}",
                        headers={"Authorization": f"Bearer {self._api_key}"},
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
                    source_product_id=f"google_trends:{term}",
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
