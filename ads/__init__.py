"""Meta Marketing API campaign automation package (dry-run ON by default)."""

from ads.meta_client import MetaAPIError, MetaMarketingClient
from ads.router import router
from ads.service import (
    AdCreativeSpec,
    AdResultRead,
    AudienceSegmentBuildResponse,
    CampaignEconomics,
    CampaignRead,
    CreateCampaignRequest,
    OptimizationDecision,
    RecordAdResultRequest,
    approve_ad_campaign,
    build_lookalike_campaign,
    build_retargeting_campaign,
    compute_campaign_economics,
    create_meta_campaign,
    list_campaigns,
    list_decision_logs,
    optimize_campaign,
    record_ad_result,
)

__all__ = [
    "AdCreativeSpec",
    "AdResultRead",
    "AudienceSegmentBuildResponse",
    "CampaignEconomics",
    "CampaignRead",
    "CreateCampaignRequest",
    "MetaAPIError",
    "MetaMarketingClient",
    "OptimizationDecision",
    "RecordAdResultRequest",
    "approve_ad_campaign",
    "build_lookalike_campaign",
    "build_retargeting_campaign",
    "compute_campaign_economics",
    "create_meta_campaign",
    "list_campaigns",
    "list_decision_logs",
    "optimize_campaign",
    "record_ad_result",
    "router",
]
