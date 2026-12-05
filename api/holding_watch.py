"""Authenticated opt-in and alert reads. No model/execution tools exposed."""
import os
from datetime import datetime, timedelta, timezone
from typing import Literal

import httpx
from fastapi import HTTPException
from pydantic import BaseModel, Field

from monitoring import storage
from hybrid_research.service import Settings
from api.cloud_repository import selected_portfolio


class HoldingWatchRequest(BaseModel):
    model_config = {"extra": "forbid", "strict": True}
    enabled: bool
    email_enabled: bool = False
    muted_classes: list[Literal["sell_review", "price_move", "volume_surge", "signal_change", "data_gap",
                                "capacity", "stale_plan"]] | None = Field(default=None, max_length=7)


def check_health(settings, check, scheduled, now):
    if not settings.get("enabled"):
        return "disabled"
    if not scheduled:
        return "scheduler_unconfirmed"
    # Allow two hours for a delayed weekday run, including the Friday-to-Monday gap.
    cutoff = now - timedelta(hours=2)
    due = cutoff.replace(hour=22, minute=17, second=0, microsecond=0)
    if due > cutoff:
        due -= timedelta(days=1)
    while due.weekday() >= 5:
        due -= timedelta(days=1)
    activation = datetime.fromisoformat(settings["enabled_since"])
    waiting = "overdue" if activation <= due else "awaiting_check"
    if not check:
        return waiting
    stamp = datetime.fromisoformat(check["checked_at"])
    if stamp > now + timedelta(minutes=1) or stamp < activation:
        return waiting
    if check.get("last_error"):
        return "failed"
    scheduled_stamp = datetime.fromisoformat(check["last_scheduled_at"]) if check.get("last_scheduled_at") else None
    if scheduled_stamp is None or scheduled_stamp < max(due, activation) or scheduled_stamp > stamp:
        return waiting
    report = check.get("last_report")
    if not report:
        return "awaiting_check"
    return "partial" if any(r["status"] == "UNAVAILABLE" for r in report["reviews"]) else "checked"


def research_enabled(user_id):
    allowed = {s.strip().lower() for s in os.getenv("STOCK_COMP_AI_ALLOWED_USERS", "").split(",")}
    if user_id.lower() not in allowed:
        return False
    try:
        config = Settings.read()
        return bool(config.enabled and min(config.daily, config.monthly) > 0 and os.getenv("OPENAI_API_KEY"))
    except (KeyError, ValueError):
        return False


def require_user(principal):
    if principal.is_demo or principal.is_anonymous or not principal.access_token:
        raise HTTPException(403, "Sign in to configure your holding alerts.")


async def owned_portfolio(principal):
    selected = selected_portfolio.get()
    if not selected:
        raise HTTPException(422, "Select a portfolio to manage holding alerts.")
    try:
        account = await storage.request("POST", "rpc/selected_portfolio_id", token=principal.access_token, payload={})
        if account != selected:
            raise ValueError("No portfolio")
        return account
    except Exception:
        raise HTTPException(503, "Select an available portfolio to manage holding alerts.") from None


async def read_status(principal):
    require_user(principal)
    account = await owned_portfolio(principal)
    try:
        settings = await storage.request("GET", "holding_watch_settings", token=principal.access_token,
            params={"select": "enabled,email_enabled,updated_at,enabled_since,muted_classes", "account_id": f"eq.{account}", "limit": "1"})
        checks = await storage.request("GET", "holding_watch_checks", token=principal.access_token,
            params={"select": "checked_at,last_scheduled_at,last_error,last_report,email_available", "account_id": f"eq.{account}", "limit": "1"})
        alerts = await storage.request("GET", "holding_watch_alerts", token=principal.access_token,
            params={"select": "id,portfolio_version,ticker,event_class,source_as_of,checked_at,market_date,created_at,review,email_status",
                    "account_id": f"eq.{account}", "order": "created_at.desc,id.desc", "limit": "50"})
    except Exception:
        raise HTTPException(503, "Holding alerts need server setup. Monitoring is not confirmed active.") from None
    prefs = settings[0] if settings else {"enabled": False, "email_enabled": False, "muted_classes": []}
    check = checks[0] if checks else {}
    scheduled = os.getenv("STOCK_COMP_HOLDING_WATCH_SCHEDULED") == "true"
    health = check_health(prefs, check, scheduled, datetime.now(timezone.utc))
    return {"account_id": account, "settings": {**prefs, "last_checked_at": check.get("checked_at"), "last_report": check.get("last_report"),
                         "last_error": check.get("last_error")}, "alerts": alerts, "health": health,
            "last_scheduled_at": check.get("last_scheduled_at"), "email_available": check.get("email_available"),
            "research_enabled": research_enabled(principal.user_id),
            "schedule_configured": scheduled,
            "schedule": "Weekdays at 22:17 UTC (18:17 Halifax standard time / 19:17 daylight time). Delays are possible; not intraday monitoring."}


async def configure(principal, enabled, email_enabled, muted_classes=None):
    require_user(principal)
    email = None
    if email_enabled:
        if not enabled:
            raise HTTPException(422, "Enable holding reviews before requesting email alerts.")
        # Resolve recipient online from authenticated identity, never a body field.
        try:
            async with httpx.AsyncClient(timeout=10, follow_redirects=False) as client:
                response = await client.get(os.environ["STOCK_COMP_SUPABASE_URL"].rstrip("/") + "/auth/v1/user", headers={
                    "apikey": os.environ["STOCK_COMP_SUPABASE_PUBLISHABLE_KEY"], "Authorization": f"Bearer {principal.access_token}"})
            user = response.json() if response.status_code == 200 else {}
            if user.get("id") != principal.user_id or not user.get("email_confirmed_at") or not user.get("email"):
                raise ValueError("Unverified email")
            email = user["email"]
        except Exception:
            raise HTTPException(403, "A currently verified sign-in email is required for email alerts.") from None
    account = await owned_portfolio(principal)
    try:
        await storage.rpc("configure_portfolio_watch", {"p_user_id": principal.user_id, "p_account_id": account,
            "p_enabled": enabled, "p_email_enabled": email_enabled, "p_email": email, "p_muted": muted_classes})
    except Exception:
        raise HTTPException(503, "Alert preferences could not be saved. Check setup before relying on monitoring.") from None
    return await read_status(principal)
