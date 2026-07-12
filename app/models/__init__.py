"""
Import every model module here so `Base.metadata` is fully populated
for Alembic autogenerate — a model defined but never imported is
invisible to `alembic revision --autogenerate`.
"""
from app.models.ad_copy import AdCopy, AdCopyComplianceStatus
from app.models.base import Base
from app.models.blacklist import RTOBlacklistEntry
from app.models.guardrail_alert import AlertSeverity, GuardrailAlert
from app.models.order import Order, OrderStatus
from app.models.order_line_item import OrderLineItem
from app.models.product import Product, ProductStatus, SupplierSource
from app.models.product_attribute import AttributeSource, AttributeWritePath, ProductAttributeValue
from app.models.whatsapp_message import MessageDirection, WhatsAppMessageLog

__all__ = [
    "Base",
    "RTOBlacklistEntry",
    "Order",
    "OrderStatus",
    "OrderLineItem",
    "Product",
    "ProductStatus",
    "SupplierSource",
    "MessageDirection",
    "WhatsAppMessageLog",
    "AdCopy",
    "AdCopyComplianceStatus",
    "GuardrailAlert",
    "AlertSeverity",
    "ProductAttributeValue",
    "AttributeSource",
    "AttributeWritePath",
]
