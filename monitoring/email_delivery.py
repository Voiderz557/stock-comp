"""Plain-text, bounded advisory email. Provider acceptance is not delivery."""
import os
from uuid import UUID

import httpx

SITE_URL = "https://stock-comp-private-preview.voider123.chatgpt.site/"


def configured():
    return bool(os.getenv("STOCK_COMP_RESEND_API_KEY") and os.getenv("STOCK_COMP_ALERT_FROM"))


def email_body(review):
    evidence = "\n".join(f"- {item['strategy']}: {item['signal']}. {item['reason']}"
                         for item in review.get("strategies", [])[:10])
    return (f"Review whether to sell {review['ticker']} — no trade was placed.\n\n"
            f"Price session: {review['market_date']} (completed daily close, not live).\n"
            f"Why: {review['reason']}\n\n{evidence}\n\n"
            "This is an algorithm signal, not a guaranteed outcome or an automatic stop-loss. "
            "Review current prices and your current holdings before deciding.\n"
            f"Open the app: {SITE_URL}\nDisable these alerts in Settings → Holding alerts.\n")[:18000]


async def send_email(claim):
    if not configured():
        raise RuntimeError("Email sender is not configured")
    key = str(UUID(claim["id"]))
    review = claim["review"]
    async with httpx.AsyncClient(timeout=15, follow_redirects=False) as client:
        response = await client.post("https://api.resend.com/emails", headers={
            "Authorization": f"Bearer {os.environ['STOCK_COMP_RESEND_API_KEY']}",
            "Idempotency-Key": f"holding-review/{key}"}, json={
                "from": os.environ["STOCK_COMP_ALERT_FROM"], "to": [claim["email"]],
                "subject": f"Sell review: {review['ticker']} — {review['market_date']}",
                "text": email_body(review)})
    if 200 <= response.status_code < 300:
        return "accepted"
    # The caller records failure/uncertainty without logging sensitive bodies.
    return "failed" if 400 <= response.status_code < 500 else "unknown"
