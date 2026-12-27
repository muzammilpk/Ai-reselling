"""ORM model exports for reseller-ai.

Importing this package registers all database tables on ``Base.metadata``.
"""

from models.analytics import ResponseABAssignment, ResponseABTest
from models.base import Base, TimestampMixin
from models.channel import ChannelPlan, ChannelResult
from models.content import ContentPost
from models.customer import Customer
from models.discovery import DiscoveryCandidate, DiscoveryKeyword
from models.dropshipping import (
    AIDecisionLog,
    BehaviorEvent,
    Listing,
    OrderItem,
    ReturnRecord,
    Shipment,
    Supplier,
    SupplierOrder,
    SupplierPriceHistory,
)
from models.marketing import AdCampaign, AdResult
from models.order import Order
from models.product import Product, ProductMetric
from models.relevance import TrendCache

__all__ = [
    "AIDecisionLog",
    "AdCampaign",
    "AdResult",
    "Base",
    "BehaviorEvent",
    "ChannelPlan",
    "ChannelResult",
    "ContentPost",
    "Customer",
    "DiscoveryCandidate",
    "DiscoveryKeyword",
    "Listing",
    "Order",
    "OrderItem",
    "Product",
    "ProductMetric",
    "ResponseABAssignment",
    "ResponseABTest",
    "ReturnRecord",
    "Shipment",
    "Supplier",
    "SupplierOrder",
    "SupplierPriceHistory",
    "TimestampMixin",
    "TrendCache",
]
