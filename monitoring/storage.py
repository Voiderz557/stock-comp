"""Narrow alert-storage transport. No portfolio/trade mutation calls."""
import os

import httpx

from api.cloud_repository import _trusted_plan_writer_headers, selected_portfolio


async def request(method, path, *, payload=None, token=None, params=None):
    url = os.environ.get("STOCK_COMP_SUPABASE_URL", "").rstrip("/")
    if not url.startswith("https://"):
        raise RuntimeError("Alert storage is not configured")
    headers = ({"apikey": os.environ.get("STOCK_COMP_SUPABASE_PUBLISHABLE_KEY", ""),
                "Authorization": f"Bearer {token}"} if token else _trusted_plan_writer_headers())
    if token and selected_portfolio.get():
        headers["X-Portfolio-Id"] = selected_portfolio.get()
    async with httpx.AsyncClient(timeout=15, follow_redirects=False) as client:
        response = await client.request(method, f"{url}/rest/v1/{path}", headers=headers, json=payload, params=params)
    if not 200 <= response.status_code < 300:
        raise RuntimeError("Alert storage is unavailable; check migrations and server configuration")
    return response.json() if response.content else None


async def rpc(name, payload):
    if name not in {"configure_portfolio_watch", "holding_watch_accounts", "save_holding_watch_review", "claim_holding_watch_email"}:
        raise ValueError("Unsupported monitoring operation")
    return await request("POST", f"rpc/{name}", payload=payload)
