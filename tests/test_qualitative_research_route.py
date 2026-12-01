from fastapi.testclient import TestClient

from api import qualitative_research as route
from api.auth import Principal, require_principal
from api.public_app import create_app


def test_disabled_or_outside_allowlist_never_fetches_or_spends(monkeypatch):
    app = create_app()
    app.dependency_overrides[require_principal] = lambda: Principal("owner")
    url = "/v1/research/qualitative/NVDA"
    monkeypatch.delenv("STOCK_COMP_AI_ALLOWED_USERS", raising=False)
    monkeypatch.delenv("STOCK_COMP_AI_ENABLED", raising=False)
    with TestClient(app) as client:
        assert client.post(url,json={"action": "explain", "votes": None}).status_code == 403
        monkeypatch.setenv("STOCK_COMP_AI_ALLOWED_USERS", "owner")
        reply = client.post(url,json={"action": "explain", "votes": None})
        assert reply.status_code == 200 and reply.json()["reason"] == "ai_disabled"
        assert client.post(url,json={"action":"explain","votes":None,"evidence": ["a fabricated article"]}).status_code == 422


def test_authorized_route_fetches_issuer_evidence_and_obeys_failure(monkeypatch):
    app = create_app()
    app.dependency_overrides[require_principal] = lambda: Principal("owner")
    monkeypatch.setenv("STOCK_COMP_AI_ALLOWED_USERS", "owner")
    class Stub:
        reason = None
        async def analyze(self,ticker,evidence,*,as_of,votes,single_attempt):
            assert single_attempt is True
            assert ticker == "NVDA" and evidence == [{"source":"issuer"}]
            assert votes["BUY"] == 1 and as_of.tzinfo
            return {"status":"unavailable","assessment":None,"reason":"provider_authorization"}
    async def fetch(ticker,*,as_of):
        return [{"source":"issuer"}]
    monkeypatch.setattr(route.ResearchService,"from_env",lambda: Stub())
    monkeypatch.setattr(route,"fetch_evidence",fetch)
    with TestClient(app) as client:
        response = client.post("/v1/research/qualitative/NVDA",json={"action":"explain","votes":{
            "BUY":1,"SELL":0,"AVOID":0,"WAIT":3,"as_of":"2026-11-30"}})
        assert response.status_code == 200 and response.json()["reason"] == "provider_authorization"


def test_legacy_lookup_cannot_start_research(monkeypatch):
    app = create_app()
    app.dependency_overrides[require_principal] = lambda: Principal("owner")
    monkeypatch.setenv("STOCK_COMP_AI_ALLOWED_USERS", "owner")

    def unexpected_service():
        raise AssertionError("A lookup must not initialize paid research")

    monkeypatch.setattr(route.ResearchService, "from_env", unexpected_service)
    with TestClient(app) as client:
        for body in [{}, {"votes": None}, {"action": "lookup", "votes": None}, {"action": "explain"}]:
            assert client.post("/v1/research/qualitative/NVDA", json=body).status_code == 422
