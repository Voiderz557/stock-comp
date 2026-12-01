"""Wire schema and local checks for untrusted source material and model output."""
from __future__ import annotations

import json
import re
from datetime import date, datetime, timezone
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator

TICKER = re.compile(r"[A-Z][A-Z0-9]{0,9}(?:[.-][A-Z0-9]{1,4})?")


class StrictObject(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)


class Claim(StrictObject):
    text: str = Field(min_length=1, max_length=450)
    evidence_ids: list[str] = Field(min_length=1, max_length=5)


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
    explanation: str = Field(min_length=1, max_length=650)
    evidence_ids: list[str] = Field(min_length=1, max_length=8)

    @field_validator("explanation")
    @classmethod
    def plain_text(cls, value):
        if "://" in value:
            raise ValueError("Citations must come from the evidence registry.")
        return value


def wire_schema():
    # The SDK sends a small, portable subset of JSON Schema. Pydantic enforces
    # length/range constraints again locally, including on cached payloads.
    schema = Assessment.model_json_schema()

    def simplify(node):
        if isinstance(node, dict):
            for key in ("title", "maximum", "minimum", "maxLength", "minLength", "maxItems", "minItems"):
                node.pop(key, None)
            for value in node.values():
                simplify(value)
        elif isinstance(node, list):
            for value in node:
                simplify(value)
    simplify(schema)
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


def validate_output(raw, evidence, day):
    """Resolve references locally. The model cannot add a clickable URL."""
    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("Repeated JSON field.")
        return result
    if not isinstance(raw, str) or len(raw) > 24000:
        raise ValueError("Invalid response size.")
    value = Assessment.model_validate(json.loads(raw, object_pairs_hook=unique))
    by_id = {row["id"]: row for row in evidence}
    used = set(value.evidence_ids)
    for claim in (*value.bullish_arguments, *value.bearish_arguments, *value.upcoming_catalysts, *value.potential_threats):
        used.update(claim.evidence_ids)
        if "://" in claim.text:
            raise ValueError("Unregistered source link.")
    if used - by_id.keys():
        raise ValueError("Unknown citation.")
    for catalyst in value.upcoming_catalysts:
        if catalyst.date is not None:
            event_day = date.fromisoformat(catalyst.date)
            if event_day < day or not any(catalyst.date in (by_id[k]["title"] + " " + by_id[k]["summary"])
                                          for k in catalyst.evidence_ids):
                raise ValueError("Unsupported future event date.")
    result = value.model_dump()
    result["source_links"] = [{k: row[k] for k in ("id", "title", "source", "url", "published_at")}
                              for row in evidence if row["id"] in used]
    return result
