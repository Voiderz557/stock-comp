"""Offline coverage for per-request Structured Outputs and metered Explain failures."""
import asyncio
import hashlib
import json
from unittest.mock import Mock

import httpx
from openai import AsyncOpenAI
import pytest

from hybrid_research.assessment import bounded_evidence, wire_schema
from hybrid_research.service import ResearchService, Settings
from hybrid_research.storage import ResearchStore
from tests.test_hybrid_service import NOW, OUTPUT, ROW


EVENT = dict(ROW, id="event:issuer-01", url=ROW["url"] + "/event",
             title="Investor day on 2026-12-17", summary="A second meeting is scheduled for 2027-01-02.")
SOURCES = [ROW, EVENT]
CATALYST = {"text": "Investor day is scheduled.", "evidence_ids": [EVENT["id"]], "date": "2026-12-17"}


def test_wire_schema_covers_every_citation_and_bound():
    schema = wire_schema(SOURCES, NOW.date())
    props = schema["properties"]
    definitions = schema["$defs"]
    id_ref = {"$ref": "#/$defs/EvidenceID"}
    assert definitions["EvidenceID"] == {"type": "string", "enum": [ROW["id"], EVENT["id"]]}
    for obj, limit in ((schema, 8), (definitions["Claim"], 5), (definitions["Catalyst"], 5)):
        assert obj["properties"]["evidence_ids"] == {
            "type": "array", "items": id_ref, "minItems": 1, "maxItems": limit,
        }
        assert obj["additionalProperties"] is False
        assert set(obj["required"]) == set(obj["properties"])
    for field in ("bullish_arguments", "bearish_arguments", "potential_threats", "upcoming_catalysts"):
        item = "Catalyst" if field == "upcoming_catalysts" else "Claim"
        assert props[field]["items"] == {"$ref": f"#/$defs/{item}"} and props[field]["maxItems"] == 4
    for field in ("sentiment_score", "risk_score", "catalyst_score", "confidence_score"):
        assert props[field] == {"type": "integer", "minimum": -100 if field == "sentiment_score" else 0,
                                "maximum": 100}
    assert definitions["Catalyst"]["properties"]["date"] == {
        "anyOf": [{"type": "string", "enum": ["2026-12-17", "2027-01-02"]}, {"type": "null"}],
    }
    assert all(keyword not in json.dumps(schema) for keyword in ("minLength", "maxLength"))


def test_date_without_future_literal_is_null_only_and_schema_is_request_local():
    row = dict(ROW, title="Past 2026-11-30, today 2026-12-01, and next Friday.",
               summary="Impossible 2027-02-29 and embedded X2027-01-01A.",
               url="https://fixture.invalid/2027-02-03", source="Bulletin 2027-02-04")
    schema = wire_schema([row], NOW.date())
    assert schema["$defs"]["Catalyst"]["properties"]["date"] == {"type": "null"}
    assert schema["$defs"]["EvidenceID"]["enum"] == [row["id"]]


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


@pytest.mark.parametrize("scenario, expected", [
    ("success", None), ("null_date", None), ("bad_json", "invalid_model_schema"),
    ("oversize_claim", "invalid_model_schema"), ("oversize_explanation", "invalid_model_schema"),
    ("duplicate_field", "invalid_model_schema"), ("unknown_id", "invalid_model_citation"),
    ("padded_id", "invalid_model_citation"), ("uncited_date", "invalid_model_date"),
    ("made_up_date", "invalid_model_date"), ("url", "invalid_model_citation"),
    ("refusal", "model_refused"), ("quota", "provider_insufficient_quota"),
    ("provider_schema", "provider_schema_rejected"),
])
def test_explain_metering_diagnostics_and_cache(tmp_path, scenario, expected):
    rows = SOURCES if scenario != "null_date" else [ROW]
    claim = {"text": "Improved outlook.", "evidence_ids": [ROW["id"]]}
    changes = {
        "oversize_claim": {"potential_threats": [dict(claim, text="x" * 451)]},
        "oversize_explanation": {"explanation": "x" * 651},
        "unknown_id": {"bullish_arguments": [dict(claim, evidence_ids=["private-missing-id"])]},
        "padded_id": {"evidence_ids": [" " + ROW["id"]]},
        "url": {"explanation": "https://private.invalid"},
        "uncited_date": {"upcoming_catalysts": [dict(CATALYST, evidence_ids=[ROW["id"]])]},
        "made_up_date": {"upcoming_catalysts": [dict(CATALYST, date="2026-12-19")]},
        "null_date": {"upcoming_catalysts": [dict(claim, date=None)]},
    }
    raw = _json({**OUTPUT, "upcoming_catalysts": [CATALYST], **changes.get(scenario, {})})
    if scenario == "bad_json":
        raw = "private malformed response"
    if scenario == "duplicate_field":
        raw = '{"sentiment_score":0,' + raw[1:]
    calls = []

    def respond(request):
        body = json.loads(request.content)
        calls.append(body)
        assert body["model"] == "gpt-4.1-mini"
        fmt = body["text"]["format"]
        assert fmt["strict"] is True
        assert fmt["schema"] == wire_schema(bounded_evidence(rows, NOW), NOW.date())
        assert sum(len(x.encode()) for x in (body["instructions"], body["input"], _json(fmt))) <= 28000
        if scenario in ("quota", "provider_schema"):
            code = "insufficient_quota" if scenario == "quota" else "invalid_json_schema"
            return httpx.Response(429 if scenario == "quota" else 400,
                                  json={"error": {"message": "private upstream detail", "code": code}})
        content = ({"type": "refusal", "refusal": "private refusal"} if scenario == "refusal"
                   else {"type": "output_text", "text": raw, "annotations": []})
        return httpx.Response(200, json={
            "id": "resp_fixture", "object": "response", "status": "completed", "model": body["model"],
            "created_at": NOW.timestamp(), "output": [{"id": "msg_fixture", "type": "message",
                "role": "assistant", "status": "completed", "content": [content]}],
            "usage": {"input_tokens": 1341, "output_tokens": 731, "total_tokens": 2072},
        })

    async def run():
        async with AsyncOpenAI(api_key="mock", max_retries=0, base_url="https://fixture.invalid/v1",
                http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond))) as client:
            store = Mock(wraps=ResearchStore(tmp_path / "ledger.sqlite3"))
            service = ResearchService(Settings(True, daily=2, monthly=25), store, client, clock=lambda: NOW)
            evidence = bounded_evidence(rows, NOW)
            payload = _json({"ticker": "ABC", "algorithm": {}, "day_utc": NOW.date().isoformat(),
                             "evidence": [{k: v for k, v in r.items() if k != "url"} for r in evidence]})
            old_key = hashlib.sha256(_json(["qualitative-v1", "gpt-4.1-mini", payload, evidence]).encode()).hexdigest()
            store.put(old_key, {"raw": "old cached response", "generated_at": NOW.isoformat()})
            result = await service.analyze("ABC", rows, as_of=NOW, single_attempt=True)
            key = store.begin_attempt.call_args.args[0]
            assert key != old_key
            if expected:
                assert result == {"status": "unavailable", "assessment": None, "reason": expected}
                assert store.get(key) is None
            else:
                assert result["status"] == "ok" and result["version"] == "qualitative-v2" and not result["cached"]
                assert set(s["id"] for s in result["assessment"]["source_links"]) == {r["id"] for r in rows}
                again = await service.analyze("ABC", rows, as_of=NOW, single_attempt=True)
                assert again["cached"] and again["assessment"] == result["assessment"]
            usage = store.usage_summary()
            assert len(calls) == usage["requests_last_minute"] == 1
            assert usage["in_flight"] == 0
            metered = scenario not in ("quota", "provider_schema")
            assert (usage["input_tokens"], usage["output_tokens"]) == ((1341, 731) if metered else (0, 0))
            assert usage["daily_usd"] == pytest.approx(0.001706 if metered else 0)

    asyncio.run(run())
