"""User-initiated product discovery, scoring, Telegram alerts, and CSV exports."""

from discovery.exporters import export_shopify_csv, export_woocommerce_csv
from discovery.keywords import (
    DiscoveryKeywordRead,
    KeywordGenerationResponse,
    generate_discovery_keywords,
    list_discovery_keywords,
)
from discovery.router import router
from discovery.service import (
    CandidateCreateRequest,
    CandidateDecisionRequest,
    DailyAlertDispatchResult,
    DiscoveryCandidateRead,
    FeedbackLearningSummary,
    create_candidate,
    get_candidate,
    get_feedback_learning_summary,
    handle_candidate_decision,
    import_candidates_from_csv,
    list_candidates,
    publish_draft_listing,
    score_candidate,
    score_pending_candidates,
    send_daily_alerts,
)
from discovery.telegram_client import TelegramBotClient, parse_callback_data

__all__ = [
    "CandidateCreateRequest",
    "CandidateDecisionRequest",
    "DailyAlertDispatchResult",
    "DiscoveryCandidateRead",
    "DiscoveryKeywordRead",
    "FeedbackLearningSummary",
    "KeywordGenerationResponse",
    "TelegramBotClient",
    "create_candidate",
    "export_shopify_csv",
    "export_woocommerce_csv",
    "generate_discovery_keywords",
    "get_candidate",
    "get_feedback_learning_summary",
    "handle_candidate_decision",
    "import_candidates_from_csv",
    "list_candidates",
    "list_discovery_keywords",
    "parse_callback_data",
    "publish_draft_listing",
    "router",
    "score_candidate",
    "score_pending_candidates",
    "send_daily_alerts",
]
