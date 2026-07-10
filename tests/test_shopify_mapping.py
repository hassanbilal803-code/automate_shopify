from decimal import Decimal

import pytest

from app.schemas.enrichment import MarketLocale, ProductCategory
from app.webhooks.shopify_mapping import (
    WebhookPayloadError,
    infer_category,
    infer_market_from_currency,
    infer_market_from_tags,
    parse_order_created_payload,
    parse_product_created_payload,
)


class TestParseLineItems:
    def _payload_with_line_items(self, line_items):
        return {
            "id": 900,
            "currency": "USD",
            "total_price": "19.99",
            "customer": {"phone": "+14155551234"},
            "shipping_address": {"address1": "1 Market St", "city": "SF", "phone": "+14155551234"},
            "line_items": line_items,
        }

    def test_happy_path(self):
        payload = self._payload_with_line_items(
            [{"product_id": 111, "vendor": "VendorA", "quantity": 2, "price": "10.00"}]
        )
        parsed = parse_order_created_payload(payload)
        assert len(parsed.line_items) == 1
        item = parsed.line_items[0]
        assert item.source_product_id == "111"
        assert item.vendor == "VendorA"
        assert item.quantity == 2
        assert item.unit_price == Decimal("10.00")

    def test_no_line_items_key_yields_empty_list(self):
        payload = self._payload_with_line_items(None)
        del payload["line_items"]
        assert parse_order_created_payload(payload).line_items == []

    def test_missing_product_id_skipped(self):
        payload = self._payload_with_line_items([{"vendor": "VendorA", "quantity": 1, "price": "10.00"}])
        assert parse_order_created_payload(payload).line_items == []

    def test_non_numeric_price_skipped_not_fatal(self):
        payload = self._payload_with_line_items(
            [
                {"product_id": 111, "vendor": "VendorA", "quantity": 1, "price": "not-a-number"},
                {"product_id": 222, "vendor": "VendorB", "quantity": 1, "price": "5.00"},
            ]
        )
        parsed = parse_order_created_payload(payload)
        assert len(parsed.line_items) == 1
        assert parsed.line_items[0].source_product_id == "222"

    def test_missing_vendor_defaults_to_unknown(self):
        payload = self._payload_with_line_items([{"product_id": 111, "quantity": 1, "price": "10.00"}])
        assert parse_order_created_payload(payload).line_items[0].vendor == "unknown"

    def test_missing_quantity_defaults_to_one(self):
        payload = self._payload_with_line_items([{"product_id": 111, "vendor": "VendorA", "price": "10.00"}])
        assert parse_order_created_payload(payload).line_items[0].quantity == 1

    def test_multiple_vendors_all_parsed(self):
        payload = self._payload_with_line_items(
            [
                {"product_id": 111, "vendor": "VendorA", "quantity": 1, "price": "10.00"},
                {"product_id": 222, "vendor": "VendorB", "quantity": 3, "price": "5.00"},
            ]
        )
        parsed = parse_order_created_payload(payload)
        assert {item.vendor for item in parsed.line_items} == {"VendorA", "VendorB"}


class TestInferMarket:
    def test_pakistan_tag_detected(self):
        assert infer_market_from_tags("market:pakistan_domestic, other-tag") == MarketLocale.PAKISTAN_DOMESTIC

    def test_defaults_to_international_without_tag(self):
        assert infer_market_from_tags("random, tags") == MarketLocale.INTERNATIONAL

    def test_accepts_list_form(self):
        assert infer_market_from_tags(["market:pakistan_domestic"]) == MarketLocale.PAKISTAN_DOMESTIC

    def test_case_insensitive(self):
        assert infer_market_from_tags("MARKET:PAKISTAN_DOMESTIC") == MarketLocale.PAKISTAN_DOMESTIC

    def test_from_currency_pkr(self):
        assert infer_market_from_currency("PKR") == MarketLocale.PAKISTAN_DOMESTIC

    def test_from_currency_usd(self):
        assert infer_market_from_currency("USD") == MarketLocale.INTERNATIONAL


class TestInferCategory:
    @pytest.mark.parametrize(
        "product_type,expected",
        [
            ("Health & Supplements", ProductCategory.HEALTH),
            ("Beauty Cosmetics", ProductCategory.BEAUTY),
            ("Electronics Gadget", ProductCategory.ELECTRONICS),
            ("Home Decor", ProductCategory.HOME),
            ("Men's Fashion", ProductCategory.FASHION),
            ("Jewelry Accessories", ProductCategory.ACCESSORIES),
            ("Kids Toy", ProductCategory.TOYS),
            ("Something Unrelated", ProductCategory.OTHER),
            ("", ProductCategory.OTHER),
        ],
    )
    def test_keyword_mapping(self, product_type, expected):
        assert infer_category(product_type) == expected


class TestParseProductPayload:
    def _valid_payload(self, **overrides):
        payload = {
            "id": 555,
            "title": "Wireless Charger",
            "body_html": "<p>desc</p>",
            "product_type": "electronics",
            "tags": "market:international",
            "images": [{"src": "https://cdn.example.com/a.jpg"}],
            "variants": [{"price": "4.99"}],
        }
        payload.update(overrides)
        return payload

    def test_happy_path(self):
        parsed = parse_product_created_payload(self._valid_payload())
        assert parsed.source_product_id == "555"
        assert parsed.raw_cost == Decimal("4.99")
        assert parsed.currency == "USD"
        assert parsed.market == MarketLocale.INTERNATIONAL
        assert parsed.category == ProductCategory.ELECTRONICS
        assert parsed.raw_image_urls == ["https://cdn.example.com/a.jpg"]

    def test_pakistan_domestic_gets_pkr_currency(self):
        parsed = parse_product_created_payload(self._valid_payload(tags="market:pakistan_domestic"))
        assert parsed.currency == "PKR"
        assert parsed.market == MarketLocale.PAKISTAN_DOMESTIC

    def test_missing_id_raises(self):
        payload = self._valid_payload()
        del payload["id"]
        with pytest.raises(WebhookPayloadError):
            parse_product_created_payload(payload)

    def test_missing_variants_raises(self):
        with pytest.raises(WebhookPayloadError):
            parse_product_created_payload(self._valid_payload(variants=[]))

    def test_non_numeric_price_raises(self):
        with pytest.raises(WebhookPayloadError):
            parse_product_created_payload(self._valid_payload(variants=[{"price": "not-a-number"}]))

    def test_no_images_yields_empty_list_not_error(self):
        parsed = parse_product_created_payload(self._valid_payload(images=[]))
        assert parsed.raw_image_urls == []


class TestParseOrderPayload:
    def _valid_payload(self, **overrides):
        payload = {
            "id": 900,
            "currency": "USD",
            "total_price": "19.99",
            "customer": {"phone": "+14155551234"},
            "shipping_address": {"address1": "1 Market St", "address2": "", "city": "SF", "phone": "+14155551234"},
        }
        payload.update(overrides)
        return payload

    def test_happy_path(self):
        parsed = parse_order_created_payload(self._valid_payload())
        assert parsed.shopify_order_id == "900"
        assert parsed.customer_phone == "+14155551234"
        assert parsed.address_line == "1 Market St, SF"
        assert parsed.subtotal == Decimal("19.99")
        assert parsed.market == MarketLocale.INTERNATIONAL
        assert parsed.whatsapp_opt_in is False

    @pytest.mark.parametrize("value", ["true", "True", "yes", "1"])
    def test_whatsapp_opt_in_true_values(self, value):
        payload = self._valid_payload(note_attributes=[{"name": "whatsapp_opt_in", "value": value}])
        assert parse_order_created_payload(payload).whatsapp_opt_in is True

    @pytest.mark.parametrize("value", ["false", "no", "0", ""])
    def test_whatsapp_opt_in_false_values(self, value):
        payload = self._valid_payload(note_attributes=[{"name": "whatsapp_opt_in", "value": value}])
        assert parse_order_created_payload(payload).whatsapp_opt_in is False

    def test_whatsapp_opt_in_absent_defaults_false(self):
        payload = self._valid_payload(note_attributes=[{"name": "some_other_field", "value": "true"}])
        assert parse_order_created_payload(payload).whatsapp_opt_in is False

    def test_whatsapp_opt_in_name_is_case_insensitive(self):
        payload = self._valid_payload(note_attributes=[{"name": "WhatsApp_Opt_In", "value": "true"}])
        assert parse_order_created_payload(payload).whatsapp_opt_in is True

    def test_pkr_currency_infers_domestic_market(self):
        parsed = parse_order_created_payload(self._valid_payload(currency="PKR"))
        assert parsed.market == MarketLocale.PAKISTAN_DOMESTIC

    def test_missing_id_raises(self):
        payload = self._valid_payload()
        del payload["id"]
        with pytest.raises(WebhookPayloadError):
            parse_order_created_payload(payload)

    def test_missing_phone_raises(self):
        payload = self._valid_payload(customer={}, shipping_address={"address1": "x", "city": "y"})
        with pytest.raises(WebhookPayloadError):
            parse_order_created_payload(payload)

    def test_falls_back_to_customer_phone_when_shipping_phone_absent(self):
        payload = self._valid_payload(
            shipping_address={"address1": "1 Market St", "city": "SF"},
            customer={"phone": "+14155559999"},
        )
        parsed = parse_order_created_payload(payload)
        assert parsed.customer_phone == "+14155559999"

    def test_non_numeric_total_price_raises(self):
        with pytest.raises(WebhookPayloadError):
            parse_order_created_payload(self._valid_payload(total_price="lots"))
