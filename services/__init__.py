"""Service layer modules for reseller-ai.

Contains business logic and manual data importers (no scraping).
"""

from services.csv_importer import (
    REQUIRED_COLUMNS,
    CSVFormatError,
    CleanedProductRow,
    ImportResult,
    calculate_margin,
    clean_and_validate_row,
    import_products_csv_bytes,
    import_products_csv_file,
    import_products_csv_text,
)
from services.relevance import (
    INDIAN_STATE_CODES,
    CategoryRelevanceResult,
    IndianCalendar,
    SeasonScoreDetail,
    TrendScoreDetail,
    load_calendar,
    normalize_geo,
    score_categories_batch,
    score_category_relevance,
    score_season_relevance,
)

__all__ = [
    "INDIAN_STATE_CODES",
    "REQUIRED_COLUMNS",
    "CSVFormatError",
    "CategoryRelevanceResult",
    "CleanedProductRow",
    "ImportResult",
    "IndianCalendar",
    "SeasonScoreDetail",
    "TrendScoreDetail",
    "calculate_margin",
    "clean_and_validate_row",
    "import_products_csv_bytes",
    "import_products_csv_file",
    "import_products_csv_text",
    "load_calendar",
    "normalize_geo",
    "score_categories_batch",
    "score_category_relevance",
    "score_season_relevance",
]
