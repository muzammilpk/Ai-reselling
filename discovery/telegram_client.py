"""Telegram bot client for daily candidate alerts and inline Approve/Reject/Snooze actions."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx

from config import get_settings
from models.discovery import DiscoveryCandidate, DiscoveryKeyword


@dataclass
class TelegramSendResult:
    sent: bool
    dry_run: bool
    message_id: str | None = None
    reason: str = ""
    payload: dict[str, Any] | None = None


def build_candidate_keyboard(candidate_id: int) -> dict[str, Any]:
    """Build Telegram inline keyboard with Approve / Reject / Snooze callbacks."""
    return {
        "inline_keyboard": [
            [
                {"text": "Approve", "callback_data": f"disc:approve:{candidate_id}"},
                {"text": "Reject", "callback_data": f"disc:reject:{candidate_id}"},
                {"text": "Snooze (3d)", "callback_data": f"disc:snooze:{candidate_id}"},
            ]
        ]
    }


def parse_callback_data(data: str) -> tuple[str, int] | None:
    """Parse ``disc:<decision>:<candidate_id>`` callback strings safely."""
    parts = (data or "").strip().split(":")
    if len(parts) != 3 or parts[0] != "disc":
        return None
    decision = parts[1].lower()
    if decision not in ("approve", "reject", "snooze"):
        return None
    try:
        candidate_id = int(parts[2])
    except ValueError:
        return None
    return decision, candidate_id


def format_candidate_alert_text(candidate: DiscoveryCandidate) -> str:
    """Format an honest, concise Telegram alert card for a scored candidate."""
    lines = [
        f"Candidate #{candidate.id}: {candidate.name}",
        f"Category: {candidate.category}",
        f"Supplier price: INR {float(candidate.supplier_price_inr):.2f}",
        f"Suggested selling price: INR {float(candidate.recommended_price_inr or 0):.2f}",
        f"Expected profit/order: INR {float(candidate.expected_profit_inr or 0):.2f}",
        f"Score: {candidate.promotion_score or 0:.1f}/100 | Return risk: {candidate.return_risk_level or 'unknown'} "
        f"({(candidate.prob_return or 0) * 100:.1f}%)",
        f"Season reason: {candidate.season_reason or 'No active seasonal event'}",
        f"Trend reason: {candidate.trend_reason or 'No live trend delta available'}",
    ]
    if candidate.rating is not None:
        lines.append(f"Rating: {candidate.rating:.1f}/5 ({candidate.review_count} reviews)")
    if candidate.meesho_url:
        lines.append(f"Link: {candidate.meesho_url}")
    lines.append("Decision needed: Approve creates a DRAFT listing only (never goes live automatically).")
    return "\n".join(lines)


def format_keyword_gap_text(keyword: DiscoveryKeyword) -> str:
    """Format a Telegram alert for a rising trend with zero matching candidates."""
    return "\n".join(
        [
            f"Rising trend gap: '{keyword.keyword}' ({keyword.state})",
            f"Demand score: {keyword.demand_score:.1f}/100",
            f"Reason: {keyword.reason}",
            f"Action: {keyword.search_tip}",
        ]
    )


class TelegramBotClient:
    """Thin Telegram Bot API wrapper obeying enable flag and dry-run defaults."""

    def __init__(
        self,
        *,
        enabled: bool | None = None,
        bot_token: str | None = None,
        chat_id: str | None = None,
        dry_run_default: bool | None = None,
        timeout: float = 15.0,
    ) -> None:
        settings = get_settings()
        self.enabled = settings.telegram_enabled if enabled is None else enabled
        self.bot_token = bot_token if bot_token is not None else settings.telegram_bot_token
        self.chat_id = chat_id if chat_id is not None else settings.telegram_chat_id
        self.dry_run_default = (
            settings.discovery_dry_run_default
            if dry_run_default is None
            else dry_run_default
        )
        self.timeout = timeout

    def _effective_dry_run(self, dry_run: bool | None) -> bool:
        return self.dry_run_default if dry_run is None else dry_run

    def _send(
        self,
        method: str,
        payload: dict[str, Any],
        *,
        dry_run: bool | None = None,
    ) -> TelegramSendResult:
        active_dry = self._effective_dry_run(dry_run)
        if active_dry:
            return TelegramSendResult(
                sent=True,
                dry_run=True,
                message_id="dry_run",
                reason="dry_run mode active; Telegram HTTP request skipped.",
                payload=payload,
            )
        if not self.enabled:
            return TelegramSendResult(
                sent=False,
                dry_run=False,
                reason="Telegram bot is disabled (TELEGRAM_ENABLED=false).",
                payload=payload,
            )
        if not self.bot_token or not self.chat_id:
            return TelegramSendResult(
                sent=False,
                dry_run=False,
                reason="TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID is not configured.",
                payload=payload,
            )

        url = f"https://api.telegram.org/bot{self.bot_token}/{method}"
        try:
            resp = httpx.post(url, json=payload, timeout=self.timeout)
            resp.raise_for_status()
            data = resp.json()
            msg_id = str(data.get("result", {}).get("message_id", "")) or None
            return TelegramSendResult(
                sent=True,
                dry_run=False,
                message_id=msg_id,
                reason="sent",
                payload=payload,
            )
        except Exception as exc:  # noqa: BLE001 — keep alert loop resilient
            return TelegramSendResult(
                sent=False,
                dry_run=False,
                reason=f"Telegram API error: {exc}",
                payload=payload,
            )

    def send_candidate_alert(
        self,
        candidate: DiscoveryCandidate,
        *,
        dry_run: bool | None = None,
    ) -> TelegramSendResult:
        caption = format_candidate_alert_text(candidate)
        markup = build_candidate_keyboard(candidate.id)
        if candidate.image_url:
            payload = {
                "chat_id": self.chat_id or "dry_run_chat",
                "photo": candidate.image_url,
                "caption": caption[:1024],
                "reply_markup": markup,
            }
            return self._send("sendPhoto", payload, dry_run=dry_run)
        payload = {
            "chat_id": self.chat_id or "dry_run_chat",
            "text": caption,
            "reply_markup": markup,
        }
        return self._send("sendMessage", payload, dry_run=dry_run)

    def send_keyword_gap_alert(
        self,
        keyword: DiscoveryKeyword,
        *,
        dry_run: bool | None = None,
    ) -> TelegramSendResult:
        payload = {
            "chat_id": self.chat_id or "dry_run_chat",
            "text": format_keyword_gap_text(keyword),
        }
        return self._send("sendMessage", payload, dry_run=dry_run)
