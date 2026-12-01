"""Wire schema and local checks for untrusted source material and model output."""
from __future__ import annotations

import json
import re
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Annotated
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

TICKER = re.compile(r"[A-Z][A-Z0-9]{0,9}(?:[.-][A-Z0-9]{1,4})?")
ISO_DAY = re.compile(r"(?<!\w)[0-9]{4}-[0-9]{2}-[0-9]{2}(?!\w)")
EvidenceID = Annotated[str, StringConstraints(strip_whitespace=False)]
CLAIM_TEXT = StringConstraints(strip_whitespace=False, min_length=1, max_length=450,
                               pattern=r"^\S[^\r\n]{0,449}$")
EXPLANATION_TEXT = StringConstraints(strip_whitespace=False, min_length=1, max_length=650,
                                     pattern=r"^\S[^\r\n]{0,649}$")


class InvalidAssessment(ValueError):
    """A fixed diagnostic code safe to return without exposing model or source text."""

    def __init__(self, reason, issues=()):
        super().__init__(reason)
        self.issues = list(issues)


class StrictObject(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)


class Claim(StrictObject):
    text: Annotated[str, CLAIM_TEXT]
    evidence_ids: list[EvidenceID] = Field(min_length=1, max_length=5)


class Catalyst(Claim):
    date: str | None


class Assessment(StrictObject):
    sentiment_score: int = Field(ge=-100, le=100)
    catalyst_score: int = Field(ge=0, le=100)
    risk_score: int = Field(ge=0, le=100)
    confidence_score: int = Field(ge=0, le=100)
    bullish_arguments: list[Claim] = Field(max_length=4)
    bearish_arguments: list[Claim] = Field(max_length=4)
    upcoming_catalysts: list[Catalyst] = Field(max_length=4)
    potential_threats: list[Claim] = Field(max_length=4)
    explanation: Annotated[str, EXPLANATION_TEXT]
    evidence_ids: list[EvidenceID] = Field(min_length=1, max_length=8)


def _future_dates(row, day):
    dates = set()
    for field in ("title", "summary"):
        for literal in ISO_DAY.findall(row[field]):
            try:
                if date.fromisoformat(literal) > day:
                    dates.add(literal)
            except ValueError:
                continue  # Ignore impossible calendar dates in source text.
    return dates


def wire_schema(evidence, day):
    schema = Assessment.model_json_schema()

    def simplify(node):
        if isinstance(node, dict):
            for key in ("title", "maxLength", "minLength"):
                node.pop(key, None)
            for value in node.values():
                simplify(value)
        elif isinstance(node, list):
            for value in node:
                simplify(value)
    simplify(schema)
    definitions = schema["$defs"]
    definitions["EvidenceID"] = {"type": "string", "enum": [row["id"] for row in evidence]}
    for obj in (schema, definitions["Claim"], definitions["Catalyst"]):
        obj["properties"]["evidence_ids"]["items"] = {"$ref": "#/$defs/EvidenceID"}
    dates = sorted({d for row in evidence for d in _future_dates(row, day)})
    definitions["Catalyst"]["properties"]["date"] = (
        {"anyOf": [{"type": "string", "enum": dates}, {"type": "null"}]} if dates else {"type": "null"}
    )
    return schema


def instant(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("A timestamp with timezone is required.")
    return value.astimezone(timezone.utc)


def bounded_evidence(rows, cutoff):
    picked = []
    for item in rows:
        try:
            if not isinstance(item, dict):
                continue
            timestamp = instant(item["published_at"])
            url = item["url"]
            parts = urlsplit(url)
            if (timestamp > cutoff or parts.scheme != "https" or not parts.hostname or parts.username
                    or parts.password or len(url) > 1200 or re.search(r"[\s\\]", url)):
                continue
            def clean(name, size):
                value = item.get(name)
                return " ".join(value.split())[:size] if isinstance(value, str) else ""
            row = {"id": clean("id", 160), "source": clean("source", 100), "title": clean("title", 240),
                   "summary": clean("summary", 450), "kind": clean("kind", 50), "url": url,
                   "published_at": timestamp.isoformat()}
            if row["id"] and row["source"] and row["title"]:
                picked.append(row)
        except (ValueError, TypeError, KeyError, OverflowError):
            continue
    seen_ids, seen_urls, selected = set(), set(), []
    for row in sorted(picked, key=lambda r: (r["published_at"], r["id"]), reverse=True):
        if row["id"] not in seen_ids and row["url"] not in seen_urls:
            selected.append(row)
            seen_ids.add(row["id"])
            seen_urls.add(row["url"])
        if len(selected) == 12:
            break
    return selected


def _decode_output(raw):
    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise InvalidAssessment("invalid_model_json", [{"type": "duplicate_key", "loc": []}])
        return result

    def reject_constant(_):
        raise InvalidAssessment("invalid_model_json", [{"type": "nonfinite_number", "loc": []}])

    if not isinstance(raw, str) or not raw.strip(" \r\n\t"):
        raise InvalidAssessment("model_empty_output")
    if len(raw) > 24000:
        raise InvalidAssessment("invalid_model_json", [{"type": "response_too_long", "loc": []}])
    document = raw.strip(" \r\n\t")
    if document.startswith("```"):
        fence = re.fullmatch(r"```(?:json)?\r?\n(.*?)\r?\n```", document, re.DOTALL)
        if not fence:
            raise InvalidAssessment("invalid_model_json", [{"type": "invalid_fence", "loc": []}])
        document = fence[1]
    try:
        return json.loads(document, object_pairs_hook=unique, parse_float=Decimal, parse_constant=reject_constant)
    except InvalidAssessment:
        raise
    except (ValueError, InvalidOperation, RecursionError):
        raise InvalidAssessment("invalid_model_json", [{"type": "json_decode", "loc": []}]) from None


_VALIDATION_TYPES = {
    "model_type", "missing", "extra_forbidden", "list_type", "too_short", "too_long", "int_type",
    "greater_than_equal", "less_than_equal", "string_type", "string_too_short", "string_too_long",
    "string_pattern_mismatch", "string_unicode",
}


def _safe_issue(error):
    fields = Assessment.model_fields.keys() | Catalyst.model_fields.keys()
    loc = [p if type(p) is int or p in fields else "<unknown>" for p in error["loc"]]
    return {"type": error["type"] if error["type"] in _VALIDATION_TYPES else "other_validation_error", "loc": loc}


def validate_output(raw, evidence, day, *, diagnostic=None):
    """Validate every field and resolve citations. Only allowlisted metadata leaves this boundary."""
    document = _decode_output(raw)
    if isinstance(document, dict):
        if diagnostic is not None:
            diagnostic["known_keys"] = sorted(Assessment.model_fields.keys() & document.keys())
        # JSON Schema considers 3.0 an integer. Decimal preserves the literal's
        # exact value; bounding before int() avoids expanding a huge exponent.
        for field in ("sentiment_score", "catalyst_score", "risk_score", "confidence_score"):
            score = document.get(field)
            if isinstance(score, Decimal) and score == score.to_integral_value():
                if score > 100 or score < (-100 if field == "sentiment_score" else 0):
                    constraint = "less_than_equal" if score > 100 else "greater_than_equal"
                    raise InvalidAssessment("invalid_model_schema", [{"type": constraint, "loc": [field]}])
                document[field] = int(score)
    try:
        value = Assessment.model_validate(document)
    except ValidationError as exc:
        issues = [_safe_issue(e) for e in exc.errors(include_url=False, include_context=False, include_input=False)[:5]]
        reason = "invalid_model_schema"
        for issue in issues:
            if issue["type"] != "extra_forbidden":
                if "evidence_ids" in issue["loc"]:
                    reason = "invalid_model_citation"
                    break
                if "date" in issue["loc"]:
                    reason = "invalid_model_date"
                    break
        raise InvalidAssessment(reason, issues) from None
    by_id = {row["id"]: row for row in evidence}
    used = set(value.evidence_ids)
    if "://" in value.explanation:
        raise InvalidAssessment("invalid_model_citation", [{"type": "unregistered_link", "loc": ["explanation"]}])
    if used - by_id.keys():
        raise InvalidAssessment("invalid_model_citation", [{"type": "unknown_id", "loc": ["evidence_ids"]}])
    for field in ("bullish_arguments", "bearish_arguments", "upcoming_catalysts", "potential_threats"):
        for i, claim in enumerate(getattr(value, field)):
            if "://" in claim.text:
                raise InvalidAssessment("invalid_model_citation", [{"type": "unregistered_link", "loc": [field,i,"text"]}])
            if any(k not in by_id for k in claim.evidence_ids):
                raise InvalidAssessment("invalid_model_citation", [{"type": "unknown_id", "loc": [field,i,"evidence_ids"]}])
            used.update(claim.evidence_ids)
            if isinstance(claim, Catalyst) and claim.date is not None and not any(
                claim.date in _future_dates(by_id[k], day) for k in claim.evidence_ids
            ):
                raise InvalidAssessment("invalid_model_date", [{"type": "unsupported_date", "loc": [field,i,"date"]}])
    result = value.model_dump()
    result["source_links"] = [{k: row[k] for k in ("id", "title", "source", "url", "published_at")}
                              for row in evidence if row["id"] in used]
    return result
