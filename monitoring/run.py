"""One bounded scheduled check. Run: python -m monitoring.run

Server credentials required. No API endpoints for arbitrary job execution,
no brokerage functions, no saved-plan writer, and no automatic sell capability.
"""
import asyncio
import argparse
import os
from datetime import datetime, timezone

from monitoring import storage
from monitoring.email_delivery import configured, send_email
from monitoring.holding_review import load_holding_review


async def run_once(*, check_setup=False):
    accounts = await storage.rpc("holding_watch_accounts", {})
    if not isinstance(accounts, list) or len(accounts) > 20:
        raise RuntimeError("Invalid monitoring batch")
    if check_setup:
        await storage.request("GET", "holding_watch_settings", params={"select": "account_id,enabled_since,muted_classes", "limit": "0"})
        await storage.request("GET", "holding_watch_checks", params={"select": "account_id,last_scheduled_at,email_available", "limit": "0"})
        await storage.request("GET", "holding_watch_alerts", params={"select": "event_class,event_key,source_as_of", "limit": "0"})
        return {"storage_available": True, "eligible_in_batch": len(accounts), "email_configured": configured()}
    counts = {"checked": 0, "stale_discarded": 0, "failed": 0, "email_accepted": 0, "email_failed_or_uncertain": 0}
    for snapshot in accounts:
        stamp = datetime.now(timezone.utc).isoformat()
        identity = {"p_user_id": snapshot["user_id"], "p_account_id": snapshot["account_id"],
                    "p_version": snapshot["account"]["portfolio_version"]}
        try:
            report = await asyncio.to_thread(load_holding_review, snapshot)
        except Exception:
            report = {"portfolio_version": identity["p_version"], "checked_at": stamp, "error": True}
        report["email_available"] = configured()
        report["trigger"] = "schedule" if os.getenv("STOCK_COMP_HOLDING_WATCH_TRIGGER") == "schedule" else "manual"
        saved = await storage.rpc("save_holding_watch_review", {**identity, "p_report": report})
        counts["stale_discarded" if not saved else "failed" if report.get("error") else "checked"] += 1
    if configured():
        pending = await storage.request("GET", "holding_watch_alerts", params={
            "select": "id", "email_status": "eq.pending", "order": "created_at.asc", "limit": "50"})
        for alert in pending:
            claim = await storage.rpc("claim_holding_watch_email", {"p_alert_id": alert["id"]})
            if not claim:
                continue
            try:
                status = await send_email(claim)
            except Exception:
                status = "unknown"
            await storage.request("PATCH", "holding_watch_alerts", params={"id": f"eq.{claim['id']}", "email_status": "eq.attempted"},
                                  payload={"email_status": status})
            counts["email_accepted" if status == "accepted" else "email_failed_or_uncertain"] += 1
            await asyncio.sleep(0.6)
    return counts


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--check-setup", action="store_true", help="Read schema and opt-in counts without running checks or sending alerts")
    args = parser.parse_args()
    try:
        result = asyncio.run(run_once(check_setup=args.check_setup))
        print(result)
        if result.get("failed") or result.get("email_failed_or_uncertain"):
            raise SystemExit(1)
    except Exception:
        # Never print provider response bodies, addresses, account IDs or keys.
        raise SystemExit("Holding monitor failed. Check private configuration and the in-app check status.") from None
