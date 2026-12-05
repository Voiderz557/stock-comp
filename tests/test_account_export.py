from __future__ import annotations

import asyncio

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from api import account_export
from api.public_app import create_app


class Response:
    def __init__(self, data, status_code=200):
        self.data = data
        self.status_code = status_code
        self.is_error = status_code >= 400

    def json(self):
        return self.data


def test_export_paginates_every_rls_table_and_omits_user_id(monkeypatch):
    monkeypatch.setenv("STOCK_COMP_SUPABASE_URL", "https://example.supabase.co")
    monkeypatch.setenv("STOCK_COMP_SUPABASE_PUBLISHABLE_KEY", "publishable-key")
    monkeypatch.setattr(account_export, "_PAGE_SIZE", 2)
    calls = []

    class Client:
        def __init__(self, **_kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *_args): return None
        async def get(self, url, *, headers, params):
            calls.append((url, headers, params))
            table = url.rsplit("/", 1)[-1]
            if table == "plans":
                return Response([{"id": "p", "user_id": "private", "account_id": "a", "invalidated_at": "2026-12-04T15:01:02.123456Z"}])
            if table == "portfolio_snapshots":
                return Response([{"id": "s", "user_id": "private", "account_id": "a", "snapshot_cause": "CSV_IMPORT", "replacement_backup": True}])
            if table == "positions" and params["offset"] == "0":
                return Response([{"id": "a", "user_id": "private"}, {"id": "b", "user_id": "private"}])
            if table == "positions" and params["offset"] == "2":
                return Response([{"id": "c", "user_id": "private"}])
            return Response([])

    monkeypatch.setattr(account_export.httpx, "AsyncClient", Client)
    exported = asyncio.run(account_export.export_owned_account_data("verified-token"))

    assert exported["absent_tables"] == []
    assert exported["counts"]["positions"] == 3
    assert exported["tables"]["plans"] == [{"id": "p", "account_id": "a", "invalidated_at": "2026-12-04T15:01:02.123456Z"}]
    assert exported["tables"]["portfolio_snapshots"] == [{"id": "s", "account_id": "a", "snapshot_cause": "CSV_IMPORT", "replacement_backup": True}]
    assert exported["tables"]["positions"] == [{"id": "a"}, {"id": "b"}, {"id": "c"}]
    assert set(exported["tables"]) == set(account_export._TABLE_ORDER)
    assert len(calls) == len(account_export._TABLE_ORDER) + 1
    assert all(headers["Authorization"] == "Bearer verified-token" for _, headers, _ in calls)
    assert all(headers["apikey"] == "publishable-key" for _, headers, _ in calls)
    assert all("service" not in str(headers).lower() for _, headers, _ in calls)


def test_export_fails_closed_instead_of_returning_partial_tables(monkeypatch):
    monkeypatch.setenv("STOCK_COMP_SUPABASE_URL", "https://example.supabase.co")
    monkeypatch.setenv("STOCK_COMP_SUPABASE_PUBLISHABLE_KEY", "publishable-key")

    class Client:
        def __init__(self, **_kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *_args): return None
        async def get(self, url, *, headers, params):
            return Response({"message": "missing table"}, 404) if url.endswith("/positions") else Response([])

    monkeypatch.setattr(account_export.httpx, "AsyncClient", Client)
    with pytest.raises(HTTPException) as error:
        asyncio.run(account_export.export_owned_account_data("verified-token"))
    assert error.value.status_code == 503


@pytest.mark.parametrize("table,code,message,status,watch_enabled,late,expected", [
    ("holding_watch_checks", "PGRST205", "Could not find the table 'public.holding_watch_checks' in the schema cache", 404, False, False, 200),
    ("holding_watch_checks", "42P01", 'relation "public.holding_watch_checks" does not exist', 404, False, False, 200),
    ("holding_watch_checks", "42P01", 'relation "public.holding_watch_checks" does not exist', 404, True, False, 503),
    ("holding_watch_checks", "42P01", 'relation "public.holding_watch_checks" does not exist', 404, False, True, 503),
    ("holding_watch_checks", "PGRST205", "different table", 404, False, False, 503),
    ("holding_watch_checks", "42P01", 'relation "public.profiles" does not exist', 404, False, False, 503),
    ("plans", "42P01", 'relation "public.plans" does not exist', 404, False, False, 503),
    ("holding_watch_checks", "42501", "denied", 403, False, False, 403),
    ("holding_watch_checks", "42P01", "storage error", 500, False, False, 502),
    ("holding_watch_checks", "", "invalid page", 200, False, False, 502),
])
def test_legacy_export_only_skips_confirmed_absent_optional_tables(monkeypatch, table, code, message, status,
                                                                  watch_enabled, late, expected):
    monkeypatch.setenv("STOCK_COMP_SUPABASE_URL", "https://storage.example")
    monkeypatch.setenv("STOCK_COMP_SUPABASE_PUBLISHABLE_KEY", "test-key")
    monkeypatch.setenv("STOCK_COMP_HOLDING_WATCH_UI_ENABLED", str(watch_enabled).lower())
    monkeypatch.setattr(account_export, "_PAGE_SIZE", 2)

    def storage(request):
        assert request.method == "GET"
        assert request.headers["Authorization"] == "Bearer verified-token"
        name = request.url.path.rsplit("/", 1)[1]
        if name == table:
            if late and request.url.params["offset"] == "0":
                return httpx.Response(200, json=[{"id": 0}, {"id": 1}])
            return httpx.Response(status, json={"code": code, "message": message})
        if name == "holding_watch_settings":
            assert request.url.params["order"] == "user_id.asc"
            return httpx.Response(200, json=[{"user_id": "private", "enabled": True}])
        return httpx.Response(200, json=[])

    async_client = httpx.AsyncClient
    monkeypatch.setattr(account_export.httpx, "AsyncClient",
                        lambda **kw: async_client(transport=httpx.MockTransport(storage), **kw))
    run = account_export.export_owned_account_data("verified-token")
    if expected == 200:
        archive = asyncio.run(run)
        assert archive["absent_tables"] == [table]
        assert archive["tables"]["holding_watch_settings"] == [{"enabled": True}]
    else:
        with pytest.raises(HTTPException) as error:
            asyncio.run(run)
        assert error.value.status_code == expected


def test_demo_cannot_export_account(monkeypatch):
    monkeypatch.setenv("STOCK_COMP_API_DEMO_MODE", "true")
    response = TestClient(create_app()).get("/v1/account-export")
    assert response.status_code == 403


def test_authenticated_export_forwards_verified_token(monkeypatch):
    from api.auth import require_principal
    monkeypatch.setenv("STOCK_COMP_SUPABASE_URL", "https://example.supabase.co")
    monkeypatch.setenv("STOCK_COMP_SUPABASE_PUBLISHABLE_KEY", "publishable-key")
    seen = []

    async def fake_export(token):
        seen.append(token)
        return {"tables": {}, "counts": {}, "schema_version": 1}

    monkeypatch.setattr("api.public_app.export_owned_account_data", fake_export)
    application = create_app()
    application.dependency_overrides[require_principal] = lambda: type(
        "Principal", (), {"is_demo": False, "access_token": "verified-token"}
    )()
    response = TestClient(application).get("/v1/account-export")
    assert response.status_code == 200
    assert seen == ["verified-token"]
    assert response.headers["cache-control"] == "no-store"
