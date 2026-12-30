"""Ticket parsing, cleaning, and thread reconstruction.

Cleaning never normalises or rewrites the kept characters. Every retained
character maps back to its exact raw message offset.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from .models import (
    CLEANING_VERSION,
    AccountingSettings,
    OffsetChunk,
    SourceMessage,
    TicketSegment,
)
from .normalisation import NORMALISATION_POLICY_VERSION

QUOTE_HEADER_RE = re.compile(
    r"^\s*(?:On .+ wrote:|-----Original Message-----|From:\s+.+@.+|"
    r"Am .+ schrieb .+:)\s*$",
    re.IGNORECASE,
)
SIGNATURE_SEPARATOR_RE = re.compile(r"^\s*(?:--\s*|_{3,}|-{3,})\s*$")
MOBILE_SIGNATURE_RE = re.compile(r"^\s*Sent from my .+$", re.IGNORECASE)
QUOTE_LINE_RE = re.compile(r"^\s*>")


@dataclass(frozen=True, slots=True)
class _Range:
    start: int
    end: int


def _strip_signature_and_quotes(raw: str) -> list[_Range]:
    """Return exact retained raw ranges after removing signatures/quotes."""

    lines: list[tuple[int, int, str]] = []
    offset = 0
    for line in raw.splitlines(keepends=True):
        content = line.rstrip("\r\n")
        lines.append((offset, offset + len(line), content))
        offset += len(line)
    if not lines and raw:
        lines.append((0, len(raw), raw))

    cutoff = len(raw)
    for start, _end, content in lines:
        if (
            SIGNATURE_SEPARATOR_RE.match(content)
            or MOBILE_SIGNATURE_RE.match(content)
            or QUOTE_HEADER_RE.match(content)
        ):
            cutoff = start
            break

    ranges: list[_Range] = []
    for start, end, content in lines:
        if start >= cutoff:
            break
        if QUOTE_LINE_RE.match(content):
            # Drop quoted lines only; keep unquoted reply text that follows.
            continue
        if ranges and ranges[-1].end == start:
            ranges[-1] = _Range(ranges[-1].start, end)
        else:
            ranges.append(_Range(start, end))

    # Trim trailing whitespace from the last retained range.
    while ranges:
        last = ranges[-1]
        trimmed = raw[last.start : last.end].rstrip(" \t\r\n")
        if trimmed:
            ranges[-1] = _Range(last.start, last.start + len(trimmed))
            break
        ranges.pop()
    if not ranges:
        return []
    return ranges


def _apply_redaction_with_raw_map(
    raw_body: str,
    retained_ranges: list[_Range],
    settings: AccountingSettings,
) -> tuple[str, str, tuple[OffsetChunk, ...]]:
    """Build cleaned and redacted text with a composed map back to raw."""

    from memory.redaction import RedactionPolicy, redact_text_with_map

    kept_parts: list[str] = []
    kept_map: list[OffsetChunk] = []
    clean_cursor = 0
    for item in retained_ranges:
        text = raw_body[item.start : item.end]
        if not text:
            continue
        kept_parts.append(text)
        kept_map.append(
            OffsetChunk(
                start=clean_cursor,
                end=clean_cursor + len(text),
                raw_start=item.start,
                raw_end=item.end,
                kind="kept",
            )
        )
        clean_cursor += len(text)
    cleaned_text = "".join(kept_parts)

    policy = RedactionPolicy(
        enabled=settings.redaction_enabled,
        categories=tuple(settings.redaction_categories),
    )
    redaction = redact_text_with_map(cleaned_text, policy)
    composed: list[OffsetChunk] = []
    for chunk in redaction.offset_map:
        # redaction chunk.raw_start/raw_end are coordinates in cleaned_text.
        if chunk.kind == "kept":
            # Split kept output at every retained-range boundary so removed
            # quoted lines do not shift the raw mapping for later text.
            for kept in kept_map:
                overlap_start = max(chunk.raw_start, kept.start)
                overlap_end = min(chunk.raw_end, kept.end)
                if overlap_start >= overlap_end:
                    continue
                out_start = chunk.start + (overlap_start - chunk.raw_start)
                out_end = chunk.start + (overlap_end - chunk.raw_start)
                raw_start = kept.raw_start + (overlap_start - kept.start)
                raw_end = kept.raw_start + (overlap_end - kept.start)
                composed.append(
                    OffsetChunk(
                        start=out_start,
                        end=out_end,
                        raw_start=raw_start,
                        raw_end=raw_end,
                        kind="kept",
                    )
                )
            continue
        raw_start, raw_end = _map_cleaned_range_to_raw(
            chunk.raw_start,
            chunk.raw_end,
            kept_map,
        )
        composed.append(
            OffsetChunk(
                start=chunk.start,
                end=chunk.end,
                raw_start=raw_start,
                raw_end=raw_end,
                kind=chunk.kind,
            )
        )
    return cleaned_text, redaction.text, tuple(composed)


def _map_cleaned_range_to_raw(
    start: int,
    end: int,
    kept_map: list[OffsetChunk],
) -> tuple[int, int]:
    """Map a cleaned-text range to raw coordinates through kept chunks."""

    mapped: list[tuple[int, int]] = []
    for chunk in kept_map:
        overlap_start = max(start, chunk.start)
        overlap_end = min(end, chunk.end)
        if overlap_start >= overlap_end:
            continue
        delta = chunk.raw_start - chunk.start
        mapped.append((overlap_start + delta, overlap_end + delta))
    if mapped:
        return min(item[0] for item in mapped), max(item[1] for item in mapped)
    if not kept_map:
        return 0, 0
    for chunk in kept_map:
        if chunk.start <= start <= chunk.end:
            delta = chunk.raw_start - chunk.start
            return start + delta, end + delta
    return kept_map[-1].raw_end, kept_map[-1].raw_end


def _parse_datetime(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        raw = str(value).strip()
        if not raw:
            return None
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def parse_ticket_messages(
    payload: dict[str, Any],
) -> tuple[dict[str, Any], list[SourceMessage]]:
    """Parse normalized ticket JSON and reconstruct messages as a thread.

    Supported input shapes:
    - Normalized connector payload with a ``messages`` list.
    - Zendesk-like payload with ``description`` and ``comments``.
    - Plain text/description ticket with no messages list.
    """

    if not isinstance(payload, dict):
        raise ValueError("Ticket payload must be a JSON object")

    messages_raw = payload.get("messages")
    if messages_raw is None:
        messages_raw = payload.get("comments")
    messages: list[SourceMessage] = []

    if isinstance(messages_raw, list) and messages_raw:
        parsed: list[tuple[datetime, int, dict[str, Any]]] = []
        for index, item in enumerate(messages_raw):
            if not isinstance(item, dict):
                raise ValueError("Ticket message must be an object")
            author = item.get("author")
            if isinstance(author, dict):
                author_type = str(
                    author.get("type") or author.get("role") or "customer"
                )
                author_name = author.get("name")
                author_email = author.get("email")
            else:
                author_type = str(item.get("author_type") or "customer")
                author_name = item.get("author_name")
                author_email = item.get("author_email")
            occurred = _parse_datetime(
                item.get("created_at")
                or item.get("createdAt")
                or item.get("occurred_at")
            )
            if occurred is None:
                occurred = datetime.min.replace(tzinfo=UTC)
            parsed.append(
                (
                    occurred,
                    index,
                    {
                        "message_id": item.get("id"),
                        "body": str(
                            item.get("body")
                            or item.get("text")
                            or item.get("plain_body")
                            or ""
                        ),
                        "author_type": author_type,
                        "author_name": str(author_name) if author_name else None,
                        "author_email": str(author_email) if author_email else None,
                        "created_at": occurred if occurred.year > 1 else None,
                        "is_internal": bool(
                            item.get("is_internal")
                            or item.get("public") is False
                            or item.get("internal")
                        ),
                        "thread_key": item.get("thread_key"),
                    },
                )
            )
        parsed.sort(key=lambda item: (item[0], item[1]))
        for index, (_, _, values) in enumerate(parsed):
            messages.append(
                SourceMessage(
                    message_index=index,
                    message_id=(
                        str(values["message_id"])
                        if values["message_id"] is not None
                        else None
                    ),
                    body=values["body"],
                    author_type=values["author_type"],
                    author_name=values["author_name"],
                    author_email=values["author_email"],
                    created_at=values["created_at"],
                    channel=payload.get("channel"),
                    is_internal=values["is_internal"],
                    thread_key=values["thread_key"] or str(payload.get("id") or ""),
                )
            )
    else:
        body = str(
            payload.get("body")
            or payload.get("description")
            or payload.get("text")
            or ""
        )
        messages.append(
            SourceMessage(
                message_index=0,
                message_id="0",
                body=body,
                author_type=str(payload.get("requester_type") or "customer"),
                author_name=payload.get("requester_name"),
                author_email=payload.get("requester_email"),
                created_at=_parse_datetime(payload.get("created_at")),
                channel=payload.get("channel"),
                thread_key=str(payload.get("id") or "0"),
            )
        )

    metadata = {
        "external_id": payload.get("id") or payload.get("external_id"),
        "subject": payload.get("subject"),
        "status": payload.get("status"),
        "account_external_id": payload.get("account_external_id"),
        "account_name": payload.get("account_name"),
        "account_id": payload.get("account_id"),
        "person_id": payload.get("person_id"),
        "requester_email": payload.get("requester_email"),
        "requester_name": payload.get("requester_name"),
        "source": payload.get("source") or payload.get("source_type"),
        "channel": payload.get("channel"),
        "created_at": payload.get("created_at"),
        "updated_at": payload.get("updated_at"),
        "messages": messages,
    }
    return metadata, messages


def build_ticket_segments(
    *,
    raw_item_id: str,
    payload: dict[str, Any],
    settings: AccountingSettings,
    raw_item_occurred_at: datetime | None = None,
    source_id: str | None = None,
) -> tuple[dict[str, Any], list[TicketSegment]]:
    """Clean and redact one ticket into versioned message segments."""

    metadata, messages = parse_ticket_messages(payload)
    text_version = f"{CLEANING_VERSION}+{settings.redaction_policy_version}"
    source_key = source_id or str(metadata.get("external_id") or raw_item_id)
    external_ticket_id = str(metadata.get("external_id") or "")
    segments: list[TicketSegment] = []

    for message in messages:
        retained = _strip_signature_and_quotes(message.body)
        cleaned, redacted, offset_map = _apply_redaction_with_raw_map(
            message.body, retained, settings
        )
        if not redacted.strip():
            continue
        message_key = message.message_id or str(message.message_index)
        segment_id = (
            f"ticket:{external_ticket_id}:m{message.message_index}:{message_key}:"
            f"{text_version}"
        )
        raw_start = min((c.raw_start for c in offset_map), default=0)
        raw_end = max((c.raw_end for c in offset_map), default=len(message.body))
        occurred = message.created_at or raw_item_occurred_at
        segments.append(
            TicketSegment(
                segment_id=segment_id,
                message_index=message.message_index,
                text_version=text_version,
                cleaning_version=CLEANING_VERSION,
                redaction_policy_version=settings.redaction_policy_version,
                channel=message.channel or metadata.get("channel"),
                author_role=message.author_type,
                occurred_at=occurred,
                raw_char_start=raw_start,
                raw_char_end=raw_end,
                cleaned_text=cleaned,
                redacted_text=redacted,
                offset_map=tuple(offset_map),
                thread_key=message.thread_key or external_ticket_id or source_key,
            )
        )

    metadata["normalisation_policy_version"] = NORMALISATION_POLICY_VERSION
    metadata["text_version"] = text_version
    return metadata, segments


def segment_content_hash(segment: TicketSegment) -> str:
    return hashlib.sha256(segment.redacted_text.encode("utf-8")).hexdigest()
