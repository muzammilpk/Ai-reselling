"""Meta Marketing API client wrapper with dry-run mode ON by default.

When ``dry_run=True`` (the default), no outbound HTTP calls are made and
deterministic simulated Meta IDs are returned. When ``dry_run=False``, real
Graph API requests require ``META_ACCESS_TOKEN`` and ``META_AD_ACCOUNT_ID``.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Any

import httpx

from config import get_settings

GRAPH_API_VERSION = "v21.0"
GRAPH_BASE_URL = f"https://graph.facebook.com/{GRAPH_API_VERSION}"

HttpPostFn = Callable[[str, dict[str, Any]], dict[str, Any]]


class MetaAPIError(RuntimeError):
    """Raised when a live Meta Marketing API request fails or is misconfigured."""


def _default_http_post(url: str, data: dict[str, Any]) -> dict[str, Any]:
    try:
        response = httpx.post(url, data=data, timeout=20.0)
        response.raise_for_status()
        return response.json()
    except Exception as exc:  # noqa: BLE001 — surface Meta API errors cleanly
        raise MetaAPIError(f"Meta Marketing API request failed: {exc}") from exc


class MetaMarketingClient:
    """Thin Meta Marketing API adapter for campaigns, audiences, pause, and budget edits."""

    def __init__(
        self,
        *,
        access_token: str | None = None,
        ad_account_id: str | None = None,
        pixel_id: str | None = None,
        http_post: HttpPostFn | None = None,
    ) -> None:
        settings = get_settings()
        self.access_token = access_token or settings.meta_access_token
        self.ad_account_id = ad_account_id or settings.meta_ad_account_id
        self.pixel_id = pixel_id or settings.meta_pixel_id
        self._http_post = http_post or _default_http_post

    def _account_path(self) -> str:
        if not self.ad_account_id:
            raise MetaAPIError("META_AD_ACCOUNT_ID is not configured.")
        acct = self.ad_account_id.strip()
        return acct if acct.startswith("act_") else f"act_{acct}"

    def _post(self, endpoint: str, payload: dict[str, Any]) -> dict[str, Any]:
        if not self.access_token:
            raise MetaAPIError("META_ACCESS_TOKEN is not configured.")
        data = {**payload, "access_token": self.access_token}
        return self._http_post(f"{GRAPH_BASE_URL}/{endpoint.lstrip('/')}", data)

    def create_campaign(
        self,
        *,
        name: str,
        objective: str,
        daily_budget_inr: float,
        status: str = "PAUSED",
        dry_run: bool = True,
    ) -> dict[str, Any]:
        meta_objective = (
            "OUTCOME_SALES" if objective.lower() == "sales" else "OUTCOME_TRAFFIC"
        )
        payload = {
            "name": name,
            "objective": meta_objective,
            "status": status,
            "daily_budget": int(round(daily_budget_inr * 100)),  # paise
            "special_ad_categories": "[]",
        }
        if dry_run:
            return {
                "id": f"meta_cmp_dry_{uuid.uuid4().hex[:10]}",
                "dry_run": True,
                "payload": payload,
            }
        resp = self._post(f"{self._account_path()}/campaigns", payload)
        return {"id": resp.get("id", ""), "dry_run": False, "payload": payload}

    def update_campaign_status(
        self,
        external_campaign_id: str,
        *,
        status: str,
        dry_run: bool = True,
    ) -> dict[str, Any]:
        payload = {"status": status}
        if dry_run:
            return {"id": external_campaign_id, "status": status, "dry_run": True}
        resp = self._post(external_campaign_id, payload)
        return {"id": external_campaign_id, "status": status, "dry_run": False, "response": resp}

    def update_daily_budget(
        self,
        external_campaign_id: str,
        *,
        daily_budget_inr: float,
        dry_run: bool = True,
    ) -> dict[str, Any]:
        payload = {"daily_budget": int(round(daily_budget_inr * 100))}
        if dry_run:
            return {
                "id": external_campaign_id,
                "daily_budget_inr": round(daily_budget_inr, 2),
                "dry_run": True,
            }
        resp = self._post(external_campaign_id, payload)
        return {
            "id": external_campaign_id,
            "daily_budget_inr": round(daily_budget_inr, 2),
            "dry_run": False,
            "response": resp,
        }

    def create_custom_audience(
        self,
        *,
        name: str,
        description: str,
        rule: dict[str, Any],
        dry_run: bool = True,
    ) -> dict[str, Any]:
        payload = {
            "name": name,
            "description": description,
            "subtype": "WEBSITE",
            "pixel_id": self.pixel_id or "",
            "rule": str(rule),
        }
        if dry_run:
            return {
                "id": f"meta_aud_dry_{uuid.uuid4().hex[:10]}",
                "dry_run": True,
                "payload": payload,
            }
        resp = self._post(f"{self._account_path()}/customaudiences", payload)
        return {"id": resp.get("id", ""), "dry_run": False, "payload": payload}

    def create_lookalike_audience(
        self,
        *,
        name: str,
        origin_audience_id: str,
        country: str = "IN",
        ratio: float = 0.01,
        dry_run: bool = True,
    ) -> dict[str, Any]:
        payload = {
            "name": name,
            "subtype": "LOOKALIKE",
            "origin_audience_id": origin_audience_id,
            "lookalike_spec": f'{{"type":"similarity","country":"{country}","ratio":{ratio}}}',
        }
        if dry_run:
            return {
                "id": f"meta_lal_dry_{uuid.uuid4().hex[:10]}",
                "dry_run": True,
                "payload": payload,
            }
        resp = self._post(f"{self._account_path()}/customaudiences", payload)
        return {"id": resp.get("id", ""), "dry_run": False, "payload": payload}
