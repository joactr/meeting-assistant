from __future__ import annotations

import base64
import json
import math
import re
import struct
import unicodedata
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, cast

from meeting_assistant.application.inference.policies import resolve_policy
from meeting_assistant.application.routing import task_policy
from meeting_assistant.application.transcripts import active_run, all_items
from meeting_assistant.domain.errors import AppError, require
from meeting_assistant.domain.model import canonical, fingerprint, new_id, now_ms
from meeting_assistant.domain.ports import CommandRegistry
from meeting_assistant.infrastructure.providers.contracts import (
    Connection,
    ModelProfile,
    ProviderError,
)
from meeting_assistant.infrastructure.providers.registry import resolve_capabilities

if TYPE_CHECKING:
    from meeting_assistant.workspace import Workspace


def paginate(
    items: list[dict[str, Any]],
    payload: dict[str, Any],
    *,
    sort_key: Callable[[dict[str, Any]], Any],
    reverse: bool = False,
) -> dict[str, Any]:
    limit = int(payload.get("limit", 50))
    require(1 <= limit <= 200, "invalid_page", "Page size must be 1..200.", status=422)
    query_fingerprint = fingerprint(
        {k: v for k, v in payload.items() if k not in ("cursor", "limit")}
    )
    items.sort(key=sort_key, reverse=reverse)
    cursor = payload.get("cursor")
    if cursor:
        try:
            decoded = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        except (ValueError, TypeError) as exc:
            raise AppError("invalid_cursor", "Pagination cursor is invalid.", status=422) from exc
        require(
            decoded.get("fingerprint") == query_fingerprint,
            "cursor_filter_conflict",
            "Cursor belongs to different filters.",
            status=409,
        )
        last = decoded["last"]
        items = [
            item
            for item in items
            if (list(sort_key(item)) < last if reverse else list(sort_key(item)) > last)
        ]
    page = items[:limit]
    next_cursor = (
        base64.urlsafe_b64encode(
            canonical({"fingerprint": query_fingerprint, "last": sort_key(page[-1])}).encode()
        )
        .decode()
        .rstrip("=")
        if len(items) > limit and page
        else None
    )
    return {"items": page, "next_cursor": next_cursor}


def rebuild_index(w: Workspace, meeting_id: str) -> None:
    with w.transaction():
        meeting = w.require_item("meetings", meeting_id)
        run = active_run(w, meeting_id)
        # A query may have caught up this revision before its durable job ran.
        # Preserve those chunks (and their embeddings) instead of rebuilding twice.
        if w.list(
            "search_chunks",
            {
                "meeting_id": meeting_id,
                "run_id": run["id"],
                "source_revision": meeting["transcript_revision"],
                "chunker_version": "utf8-budget-256-overlap32-v1",
            },
            limit=1,
        ):
            return
        utterances = all_items(w, "utterances", {"run_id": run["id"], "is_final": 1})
        utterances.sort(key=lambda u: (u["start_ms"], u["id"]))
        w.connection.execute("DELETE FROM search_chunks WHERE meeting_id=?", (meeting_id,))
        tokens: list[tuple[str, dict[str, Any]]] = []
        for utterance in utterances:
            tokens.extend((token, utterance) for token in re.findall(r"\S+", utterance["text"]))
        # Conservative UTF-8 token proxy is versioned; E5 worker performs exact tokenizer validation.
        # Each piece caps bytes to remain safe for multilingual model token limits.
        expanded: list[tuple[str, dict[str, Any]]] = []
        for token, u in tokens:
            if len(token.encode("utf-8")) > 512:
                expanded.extend((token[i : i + 64], u) for i in range(0, len(token), 64))
            else:
                expanded.append((token, u))
        position = 0
        while position < len(expanded):
            end = position
            budget = 0
            while end < len(expanded) and end - position < 256:
                cost = max(1, math.ceil(len(expanded[end][0].encode("utf-8")) / 3))
                if budget + cost > 256 and end > position:
                    break
                budget += cost
                end += 1
            group = expanded[position:end]
            text = " ".join(token for token, _ in group)
            first = group[0][1]
            last = group[-1][1]
            chunk = w.put(
                "search_chunks",
                new_id(),
                {
                    "meeting_id": meeting_id,
                    "run_id": run["id"],
                    "start_utterance_id": first["id"],
                    "end_utterance_id": last["id"],
                    "text": text,
                    "source_revision": meeting["transcript_revision"],
                    "chunker_version": "utf8-budget-256-overlap32-v1",
                    "content_hash": fingerprint(text),
                    "start_ms": first["start_ms"],
                    "end_ms": last["end_ms"],
                },
            )
            w.connection.execute(
                "INSERT INTO search_fts(chunk_id,text) VALUES(?,?)", (chunk["id"], text)
            )
            if end == len(expanded):
                break
            position = max(position + 1, end - 32)


def date_bounds(p: dict[str, Any]) -> tuple[int | None, int | None]:
    """Inclusive ms bounds from local-date `from_date`/`to_date` (YYYY-MM-DD) or raw after_ms/before_ms."""

    def midnight(value: object) -> datetime:
        try:
            return datetime.strptime(str(value), "%Y-%m-%d")
        except ValueError:
            raise AppError("invalid_date", "Dates must be YYYY-MM-DD.", status=422) from None

    after, before = p.get("after_ms"), p.get("before_ms")
    if p.get("from_date"):
        after = int(midnight(p["from_date"]).timestamp() * 1000)
    if p.get("to_date"):
        before = int((midnight(p["to_date"]) + timedelta(days=1)).timestamp() * 1000) - 1
    return after, before


VALID_SOURCES = ("transcript", "note", "action", "minutes")
VALID_MATCH_MODES = ("any", "all", "phrase")


def _normalize_search_text(value: str) -> str:
    decomposed = unicodedata.normalize("NFD", value)
    stripped = "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")
    return stripped.casefold()


def _fold_with_spans(value: str) -> tuple[str, list[tuple[int, int]]]:
    folded_chars: list[str] = []
    spans: list[tuple[int, int]] = []
    for index, ch in enumerate(value):
        decomposed = unicodedata.normalize("NFD", ch)
        stripped = "".join(c for c in decomposed if unicodedata.category(c) != "Mn").casefold()
        for fc in stripped:
            folded_chars.append(fc)
            spans.append((index, index + 1))
    return "".join(folded_chars), spans


def _parse_search_query(query: str, match_mode: str) -> tuple[str | None, list[list[str]]]:
    """Build an FTS5 MATCH expression and normalized token-sequence groups for hit resolution.

    Quoted substrings (e.g. "contrato de Lisboa") always become exact phrase clauses.
    In `phrase` mode, the full query is matched as a single exact phrase.
    In `all` mode, clauses are combined with AND; in `any` mode, with OR.
    """
    if match_mode == "phrase":
        words = re.findall(r"\w+", query, flags=re.UNICODE)[:64]
        if not words:
            return None, []
        phrase = '"' + " ".join(word.replace('"', '""') for word in words) + '"'
        return phrase, [[_normalize_search_text(word) for word in words]]

    clauses: list[str] = []
    groups: list[list[str]] = []
    remaining = 64
    position = 0
    for match in re.finditer(r'"([^"]+)"', query):
        before = query[position : match.start()]
        for word in re.findall(r"\w+", before, flags=re.UNICODE):
            if remaining <= 0:
                break
            clauses.append('"' + word.replace('"', '""') + '"')
            groups.append([_normalize_search_text(word)])
            remaining -= 1
        phrase_words = re.findall(r"\w+", match.group(1), flags=re.UNICODE)
        if phrase_words and remaining > 0:
            trimmed = phrase_words[:remaining]
            clauses.append('"' + " ".join(w.replace('"', '""') for w in trimmed) + '"')
            groups.append([_normalize_search_text(w) for w in trimmed])
            remaining -= len(trimmed)
        position = match.end()
    tail = query[position:]
    for word in re.findall(r"\w+", tail, flags=re.UNICODE):
        if remaining <= 0:
            break
        clauses.append('"' + word.replace('"', '""') + '"')
        groups.append([_normalize_search_text(word)])
        remaining -= 1

    if not clauses:
        return None, []
    joiner = " AND " if match_mode == "all" else " OR "
    return joiner.join(clauses), groups


def _find_match_span(text: str, groups: list[list[str]]) -> tuple[int, int] | None:
    """Return (start, end) character span in `text` for the best matching phrase/term."""
    if not text or not groups:
        return None
    folded, spans = _fold_with_spans(text)
    if not folded:
        return None
    # Prefer multi-word phrases first, then longest single terms, then earliest occurrence.
    ordered_groups = sorted(groups, key=lambda g: (-len(g), -sum(len(w) for w in g)))
    for group in ordered_groups:
        if len(group) > 1:
            pattern = r"\b" + r"\W+".join(re.escape(w) for w in group) + r"\b"
        else:
            pattern = r"\b" + re.escape(group[0]) + r"\b"
        m = re.search(pattern, folded, flags=re.UNICODE)
        if (
            m is not None
            and m.start() < len(spans)
            and m.end() <= len(spans)
            and m.end() > m.start()
        ):
            return spans[m.start()][0], spans[m.end() - 1][1]
    # Fallback without word boundaries (e.g. CJK or punctuation-adjacent tokens).
    for group in ordered_groups:
        pattern = r"\W+".join(re.escape(w) for w in group)
        m = re.search(pattern, folded, flags=re.UNICODE)
        if (
            m is not None
            and m.start() < len(spans)
            and m.end() <= len(spans)
            and m.end() > m.start()
        ):
            return spans[m.start()][0], spans[m.end() - 1][1]
    return None


def _extract_match_text(text: str, groups: list[list[str]]) -> str | None:
    span = _find_match_span(text, groups)
    if span is None:
        return None
    return text[span[0] : span[1]]


def _count_group_hits(text: str, groups: list[list[str]]) -> tuple[int, int, str | None]:
    """Return (phrase_hits, term_hits, first_match_text) for scoring candidate utterances."""
    if not text or not groups:
        return 0, 0, None
    folded, spans = _fold_with_spans(text)
    if not folded:
        return 0, 0, None
    phrase_hits = 0
    term_hits = 0
    best_span: tuple[int, int] | None = None
    best_priority: tuple[int, int] = (-1, -1)
    for group in groups:
        pattern = (
            r"\b" + r"\W+".join(re.escape(w) for w in group) + r"\b"
            if len(group) > 1
            else r"\b" + re.escape(group[0]) + r"\b"
        )
        m = re.search(pattern, folded, flags=re.UNICODE)
        if m is not None and m.end() > m.start() and m.end() <= len(spans):
            if len(group) > 1:
                phrase_hits += 1
            else:
                term_hits += 1
            priority = (len(group), sum(len(w) for w in group))
            if priority > best_priority:
                best_priority = priority
                best_span = (spans[m.start()][0], spans[m.end() - 1][1])
    match_text = text[best_span[0] : best_span[1]] if best_span is not None else None
    return phrase_hits, term_hits, match_text


def _resolve_transcript_hit(
    w: Workspace,
    chunk: dict[str, Any],
    groups: list[list[str]],
) -> tuple[str | None, int, int, str | None]:
    """Resolve exact utterance inside a chunk that contains the query hit.

    Returns (utterance_id, start_ms, end_ms, match_text).
    If `groups` is empty or no utterance matches, falls back to the chunk bounds.
    """
    if not groups:
        return None, int(chunk["start_ms"]), int(chunk["end_ms"]), None
    rows = w.connection.execute(
        "SELECT id, start_ms, end_ms, text FROM utterances "
        "WHERE meeting_id=? AND run_id=? AND is_final=1 "
        "AND (start_ms,id) >= (?,?) "
        "AND (start_ms,id) <= (SELECT start_ms,id FROM utterances WHERE id=?) "
        "ORDER BY start_ms, id",
        (
            chunk["meeting_id"],
            chunk["run_id"],
            chunk["start_ms"],
            chunk["start_utterance_id"],
            chunk["end_utterance_id"],
        ),
    ).fetchall()
    if not rows:
        return None, int(chunk["start_ms"]), int(chunk["end_ms"]), None
    best_row: Any = None
    best_score: tuple[int, int] = (0, 0)
    best_match_text: str | None = None
    for row in rows:
        phrase_hits, term_hits, match_text = _count_group_hits(row["text"], groups)
        score = (phrase_hits, term_hits)
        if score > best_score:
            best_score = score
            best_row = row
            best_match_text = match_text
    if best_row is not None:
        return (
            str(best_row["id"]),
            int(best_row["start_ms"]),
            int(best_row["end_ms"]),
            best_match_text,
        )
    # Cross-utterance phrase match: locate which utterance contains the start of the phrase.
    joined_parts: list[str] = []
    utterance_spans: list[tuple[int, int, Any]] = []
    cursor = 0
    for idx, row in enumerate(rows):
        if idx > 0:
            joined_parts.append(" ")
            cursor += 1
        piece = row["text"]
        start = cursor
        joined_parts.append(piece)
        cursor += len(piece)
        utterance_spans.append((start, cursor, row))
    joined = "".join(joined_parts)
    span = _find_match_span(joined, groups)
    if span is not None:
        for u_start, u_end, row in utterance_spans:
            if u_start <= span[0] < u_end:
                return (
                    str(row["id"]),
                    int(row["start_ms"]),
                    int(row["end_ms"]),
                    joined[span[0] : min(u_end, span[1])],
                )
    return None, int(chunk["start_ms"]), int(chunk["end_ms"]), None


def _parse_sources(p: dict[str, Any]) -> list[str]:
    raw = p.get("sources")
    if raw is None:
        return ["transcript"]
    if isinstance(raw, str):
        raw = [part.strip() for part in raw.split(",") if part.strip()]
    require(
        isinstance(raw, list) and bool(cast(list[object], raw)),
        "invalid_sources",
        "Search sources must be a non-empty list of transcript, note, action or minutes.",
        status=422,
    )
    deduped: list[str] = []
    for entry in cast(list[object], raw):
        require(
            isinstance(entry, str) and entry in VALID_SOURCES,
            "invalid_sources",
            "Search sources must be transcript, note, action or minutes.",
            status=422,
        )
        if entry not in deduped:
            deduped.append(str(entry))
    return deduped


def _parse_match_mode(p: dict[str, Any]) -> str:
    match_mode = str(p.get("match_mode") or "any")
    require(
        match_mode in VALID_MATCH_MODES,
        "invalid_match_mode",
        "Search match_mode must be any, all or phrase.",
        status=422,
    )
    return match_mode


def _scope_filters(p: dict[str, Any], meeting_alias: str = "m") -> tuple[list[str], list[Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if p.get("project_id"):
        clauses.append(f"{meeting_alias}.project_id=?")
        params.append(p["project_id"])
    meeting_ids = p.get("meeting_ids") or ([p["meeting_id"]] if p.get("meeting_id") else [])
    require(
        len(meeting_ids) <= 200,
        "scope_too_large",
        "At most 200 explicit meetings per query.",
        status=422,
    )
    if meeting_ids:
        clauses.append(f"{meeting_alias}.id IN(" + ",".join("?" for _ in meeting_ids) + ")")
        params.extend(meeting_ids)
    after_ms, before_ms = date_bounds(p)
    if after_ms is not None:
        clauses.append(f"COALESCE({meeting_alias}.started_at,{meeting_alias}.created_at)>=?")
        params.append(after_ms)
    if before_ms is not None:
        clauses.append(f"COALESCE({meeting_alias}.started_at,{meeting_alias}.created_at)<=?")
        params.append(before_ms)
    return clauses, params


def _ensure_transcript_freshness(
    w: Workspace, scope_clauses: list[str], scope_params: list[Any]
) -> None:
    freshness_sql = (
        "SELECT DISTINCT m.id FROM meetings m "
        "JOIN transcript_runs t ON t.meeting_id=m.id "
        "JOIN utterances u ON u.run_id=t.id "
        "WHERE t.state='active' AND u.is_final=1 "
        "AND NOT EXISTS("
        "SELECT 1 FROM search_chunks current "
        "WHERE current.meeting_id=m.id AND current.run_id=t.id "
        "AND current.source_revision=m.transcript_revision)"
    )
    if scope_clauses:
        freshness_sql += " AND " + " AND ".join(scope_clauses)
    for meeting in w.connection.execute(freshness_sql, scope_params).fetchall():
        rebuild_index(w, meeting["id"])


def _search_query_fingerprint(p: dict[str, Any]) -> str:
    return fingerprint({k: v for k, v in p.items() if k not in ("cursor", "limit")})


def _decode_search_cursor(cursor: str | None, query_fingerprint: str) -> list[Any] | None:
    if not cursor:
        return None
    try:
        decoded = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
    except (ValueError, TypeError) as exc:
        raise AppError("invalid_cursor", "Pagination cursor is invalid.", status=422) from exc
    require(
        isinstance(decoded, dict)
        and cast(dict[str, Any], decoded).get("fingerprint") == query_fingerprint,
        "cursor_filter_conflict",
        "Cursor belongs to different filters.",
        status=409,
    )
    last: Any = cast(dict[str, Any], decoded).get("last")
    require(
        isinstance(last, list) and len(cast(list[Any], last)) == 3,
        "invalid_cursor",
        "Pagination cursor is invalid.",
        status=422,
    )
    return cast(list[Any], last)


def _encode_search_cursor(query_fingerprint: str, last: tuple[float, int, str]) -> str:
    return (
        base64.urlsafe_b64encode(
            canonical({"fingerprint": query_fingerprint, "last": list(last)}).encode()
        )
        .decode()
        .rstrip("=")
    )


def _format_transcript_item(
    w: Workspace,
    row: dict[str, Any],
    groups: list[list[str]],
    *,
    score: float,
    semantic_only: bool = False,
) -> dict[str, Any]:
    item = dict(row)
    excerpt = item.pop("text", item.get("excerpt", ""))
    item["excerpt"] = excerpt
    item["type"] = "transcript"
    item["score"] = score
    chunk_start_ms = int(item["start_ms"])
    chunk_end_ms = int(item["end_ms"])
    if semantic_only:
        item["utterance_id"] = None
        item["match_text"] = None
        item["match_kind"] = "semantic_interval"
        item["start_ms"] = chunk_start_ms
        item["end_ms"] = chunk_end_ms
        citation_utterance_id = item["start_utterance_id"]
    else:
        utt_id, hit_start_ms, hit_end_ms, match_text = _resolve_transcript_hit(w, item, groups)
        item["utterance_id"] = utt_id
        item["match_text"] = match_text
        item["match_kind"] = "exact" if match_text is not None else "semantic_interval"
        item["start_ms"] = hit_start_ms
        item["end_ms"] = hit_end_ms
        citation_utterance_id = utt_id or item["start_utterance_id"]
    item["chunk_start_ms"] = chunk_start_ms
    item["chunk_end_ms"] = chunk_end_ms
    item["target_id"] = None
    item["section_label"] = None
    item["citation"] = {
        "meeting_id": item["meeting_id"],
        "meeting_title": item["meeting_title"],
        "utterance_id": citation_utterance_id,
        "start_ms": item["start_ms"],
        "end_ms": item["end_ms"],
        "source_revision": item["source_revision"],
    }
    item.pop("extensions_json", None)
    return item


def _format_document_item(
    row: dict[str, Any], groups: list[list[str]], *, score: float
) -> dict[str, Any]:
    source_type = str(row["source_type"])
    excerpt = str(row["text"])
    match_text = _extract_match_text(excerpt, groups)
    section_label = str(row["section_label"] or "") or None
    return {
        "id": str(row["id"]),
        "type": source_type,
        "meeting_id": str(row["meeting_id"]),
        "meeting_title": row["meeting_title"],
        "target_id": str(row["target_id"]),
        "section_label": section_label,
        "utterance_id": row["anchor_utterance_id"],
        "start_ms": row["anchor_ms"],
        "end_ms": None,
        "excerpt": excerpt,
        "match_text": match_text,
        "match_kind": "exact",
        "score": score,
        "keyword_rank": float(row["keyword_rank"]),
        "source_revision": int(row["source_revision"]),
    }


def _validate_search_request(p: dict[str, Any]) -> tuple[str, str, str, list[str], int]:
    query = str(p.get("query", "")).strip()
    require(
        0 < len(query) <= 2000,
        "invalid_query",
        "Search query must contain 1..2000 characters.",
        status=422,
    )
    mode = str(p.get("mode", "hybrid"))
    require(
        mode in ("keyword", "semantic", "hybrid"),
        "invalid_mode",
        "Search mode must be keyword, semantic or hybrid.",
        status=422,
    )
    match_mode = _parse_match_mode(p)
    sources = _parse_sources(p)
    limit = int(p.get("limit", 50))
    require(1 <= limit <= 100, "invalid_page", "Search limit must be 1..100.", status=422)
    return query, mode, match_mode, sources, limit


def _keyword_page_sql(
    w: Workspace,
    p: dict[str, Any],
    *,
    match_expr: str,
    groups: list[list[str]],
    sources: list[str],
    limit: int,
    mode: str,
    fallback_reason: str | None = None,
) -> dict[str, Any]:
    scope_clauses, scope_params = _scope_filters(p, "m")
    if "transcript" in sources:
        _ensure_transcript_freshness(w, scope_clauses, scope_params)

    query_fingerprint = _search_query_fingerprint(p)
    last = _decode_search_cursor(p.get("cursor"), query_fingerprint)

    union_parts: list[str] = []
    union_params: list[Any] = []

    if "transcript" in sources:
        t_filters = [
            "search_fts MATCH ?",
            "c.source_revision=m.transcript_revision",
            "t.state='active'",
            *scope_clauses,
        ]
        union_parts.append(
            "SELECT "
            "'transcript' AS row_kind, "
            "c.id AS row_id, "
            "c.meeting_id AS meeting_id, "
            "m.title AS meeting_title, "
            "bm25(search_fts) AS keyword_rank, "
            "c.start_ms AS sort_ms, "
            "c.id AS sort_id, "
            "c.run_id AS run_id, "
            "c.start_utterance_id AS start_utterance_id, "
            "c.end_utterance_id AS end_utterance_id, "
            "c.text AS text, "
            "c.source_revision AS source_revision, "
            "c.chunker_version AS chunker_version, "
            "c.content_hash AS content_hash, "
            "c.start_ms AS start_ms, "
            "c.end_ms AS end_ms, "
            "c.created_at AS created_at, "
            "c.updated_at AS updated_at, "
            "c.revision AS revision, "
            "NULL AS target_id, "
            "NULL AS section_label, "
            "NULL AS anchor_utterance_id, "
            "NULL AS anchor_ms "
            "FROM search_fts "
            "JOIN search_chunks c ON c.id=search_fts.chunk_id "
            "JOIN meetings m ON m.id=c.meeting_id "
            "JOIN transcript_runs t ON t.id=c.run_id "
            "WHERE " + " AND ".join(t_filters)
        )
        union_params.extend([match_expr, *scope_params])

    non_transcript = [s for s in sources if s != "transcript"]
    if non_transcript:
        src_placeholders = ",".join("?" for _ in non_transcript)
        d_filters = [
            "search_doc_fts MATCH ?",
            f"d.source_type IN ({src_placeholders})",
            *scope_clauses,
        ]
        union_parts.append(
            "SELECT "
            "d.source_type AS row_kind, "
            "d.id AS row_id, "
            "d.meeting_id AS meeting_id, "
            "m.title AS meeting_title, "
            "bm25(search_doc_fts) AS keyword_rank, "
            "COALESCE(d.anchor_ms, 0) AS sort_ms, "
            "d.id AS sort_id, "
            "NULL AS run_id, "
            "NULL AS start_utterance_id, "
            "NULL AS end_utterance_id, "
            "d.text AS text, "
            "d.source_revision AS source_revision, "
            "NULL AS chunker_version, "
            "NULL AS content_hash, "
            "NULL AS start_ms, "
            "NULL AS end_ms, "
            "NULL AS created_at, "
            "d.updated_at AS updated_at, "
            "NULL AS revision, "
            "d.target_id AS target_id, "
            "d.section_label AS section_label, "
            "d.anchor_utterance_id AS anchor_utterance_id, "
            "d.anchor_ms AS anchor_ms "
            "FROM search_doc_fts "
            "JOIN search_documents d ON d.id=search_doc_fts.doc_id "
            "JOIN meetings m ON m.id=d.meeting_id "
            "WHERE " + " AND ".join(d_filters)
        )
        union_params.extend([match_expr, *non_transcript, *scope_params])

    combined_sql = "SELECT * FROM (" + " UNION ALL ".join(union_parts) + ") AS hits"
    params = list(union_params)
    if last is not None:
        last_rank, last_ms, last_id = float(last[0]), int(last[1]), str(last[2])
        combined_sql += (
            " WHERE (keyword_rank > ?) "
            "OR (keyword_rank = ? AND sort_ms > ?) "
            "OR (keyword_rank = ? AND sort_ms = ? AND sort_id > ?)"
        )
        params.extend([last_rank, last_rank, last_ms, last_rank, last_ms, last_id])
    combined_sql += " ORDER BY keyword_rank, sort_ms, sort_id LIMIT ?"
    params.append(limit + 1)

    rows = w.connection.execute(combined_sql, params).fetchall()
    has_more = len(rows) > limit
    page_rows = rows[:limit]
    items: list[dict[str, Any]] = []
    for rank, row in enumerate(page_rows, 1):
        raw = dict(row)
        score = 1 / (60 + rank)
        if raw["row_kind"] == "transcript":
            chunk_dict = {
                "id": raw["row_id"],
                "meeting_id": raw["meeting_id"],
                "meeting_title": raw["meeting_title"],
                "run_id": raw["run_id"],
                "start_utterance_id": raw["start_utterance_id"],
                "end_utterance_id": raw["end_utterance_id"],
                "text": raw["text"],
                "source_revision": raw["source_revision"],
                "chunker_version": raw["chunker_version"],
                "content_hash": raw["content_hash"],
                "start_ms": raw["start_ms"],
                "end_ms": raw["end_ms"],
                "created_at": raw["created_at"],
                "updated_at": raw["updated_at"],
                "revision": raw["revision"],
                "keyword_rank": float(raw["keyword_rank"]),
            }
            items.append(_format_transcript_item(w, chunk_dict, groups, score=score))
        else:
            doc_dict = {
                "id": raw["row_id"],
                "source_type": raw["row_kind"],
                "meeting_id": raw["meeting_id"],
                "meeting_title": raw["meeting_title"],
                "target_id": raw["target_id"],
                "section_label": raw["section_label"],
                "text": raw["text"],
                "anchor_utterance_id": raw["anchor_utterance_id"],
                "anchor_ms": raw["anchor_ms"],
                "source_revision": raw["source_revision"],
                "keyword_rank": float(raw["keyword_rank"]),
            }
            items.append(_format_document_item(doc_dict, groups, score=score))

    next_cursor: str | None = None
    if has_more and page_rows:
        tail = page_rows[-1]
        next_cursor = _encode_search_cursor(
            query_fingerprint,
            (float(tail["keyword_rank"]), int(tail["sort_ms"]), str(tail["sort_id"])),
        )

    if fallback_reason is None and mode != "keyword":
        fallback_reason = (
            "No active compatible embedding generation is configured. "
            "Keyword-only results are shown; no semantic score was fabricated."
        )
    return {
        "items": items,
        "next_cursor": next_cursor,
        "retrieval_mode": "keyword",
        "requested_mode": mode,
        "fallback_reason": fallback_reason,
    }


def _keyword_matches(
    w: Workspace, match_expr: str, scope_clauses: list[str], scope_params: list[Any]
) -> list[dict[str, Any]]:
    """Keep the full keyword ranking for fusion; locate exact hits only on the returned page."""
    filters = [
        "search_fts MATCH ?",
        "c.source_revision=m.transcript_revision",
        "t.state='active'",
        *scope_clauses,
    ]
    params: list[Any] = [match_expr, *scope_params]
    sql = (
        "SELECT c.*,m.title AS meeting_title,bm25(search_fts) AS keyword_rank "
        "FROM search_fts "
        "JOIN search_chunks c ON c.id=search_fts.chunk_id "
        "JOIN meetings m ON m.id=c.meeting_id "
        "JOIN transcript_runs t ON t.id=c.run_id "
        "WHERE " + " AND ".join(filters) + " ORDER BY keyword_rank,c.start_ms,c.id"
    )
    return [dict(row) for row in w.connection.execute(sql, params)]


def register_retrieval(w: Workspace, r: CommandRegistry) -> None:
    async def search(p: dict[str, Any], *, local_only: bool = False) -> dict[str, Any]:
        query, mode, match_mode, sources, limit = _validate_search_request(p)
        match_expr, groups = _parse_search_query(query, match_mode)

        def _keyword_fallback(reason: str | None = None) -> dict[str, Any]:
            if not match_expr:
                return {
                    "items": [],
                    "next_cursor": None,
                    "retrieval_mode": "keyword",
                    "requested_mode": mode,
                    "fallback_reason": reason or "Query contains no searchable terms.",
                }
            return _keyword_page_sql(
                w,
                p,
                match_expr=match_expr,
                groups=groups,
                sources=sources,
                limit=limit,
                mode=mode,
                fallback_reason=reason,
            )

        if mode == "keyword":
            return _keyword_fallback()

        sources = ["transcript"]
        # Semantic/hybrid retrieval is strictly transcript-only (never sends local notes/actions/minutes to cloud).
        policy = p.get("embedding_policy") or task_policy(
            w, "embeddings", {"project_id": p.get("project_id")}
        )
        if not policy or w.inference is None:
            return _keyword_fallback()
        try:
            descriptor = w.inference.embedding_descriptor(policy)
        except (AppError, ProviderError) as exc:
            return _keyword_fallback("Embedding configuration is unavailable: " + exc.code)
        if (local_only or p.get("local_only")) and descriptor.get("execution") != "local":
            return _keyword_fallback("Showing exact matches to keep your search on this computer.")
        generations = w.list(
            "embedding_generations", {"state": "active", "fingerprint": descriptor["fingerprint"]}
        )
        if not generations:
            return _keyword_fallback()
        generation = generations[0]
        try:
            batch = await w.inference.embed(
                {
                    "purpose": "query",
                    "texts": [query],
                    "model_fingerprint": generation["fingerprint"],
                },
                policy,
            )
            vectors: list[dict[str, Any] | list[float]] = batch.get(
                "vectors", batch.get("vectors_by_input_index", [])
            )
            vector = cast(
                list[float],
                vectors[0].get("vector", vectors[0])
                if isinstance(vectors[0], dict)
                else vectors[0],
            )
            require(
                len(vector) == generation["dimensions"],
                "embedding_mismatch",
                "Embedding dimensions do not match the active index.",
                status=409,
            )
            fp = batch.get("fingerprint")
            require(
                fp == generation["fingerprint"],
                "embedding_mismatch",
                "Embedding model fingerprint differs from the active index.",
                status=409,
            )
            packed = struct.pack("<" + "f" * len(vector), *vector)
            try:
                import sqlite_vec

                w.connection.enable_load_extension(True)
                sqlite_vec.load(w.connection)
            finally:
                w.connection.enable_load_extension(False)
            scope_clauses, scope_params = _scope_filters(p, "m")
            _ensure_transcript_freshness(w, scope_clauses, scope_params)
            filters = [
                "e.generation_id=?",
                "c.source_revision=m.transcript_revision",
                "t.state='active'",
                *scope_clauses,
            ]
            params: list[Any] = [packed, generation["id"], *scope_params]
            rows = w.connection.execute(
                "SELECT c.*,m.title AS meeting_title,vec_distance_cosine(e.vector,?) distance "
                "FROM chunk_embeddings e "
                "JOIN search_chunks c ON c.id=e.chunk_id "
                "JOIN meetings m ON m.id=c.meeting_id "
                "JOIN transcript_runs t ON t.id=c.run_id "
                "WHERE " + " AND ".join(filters) + " ORDER BY distance,c.start_ms,c.id",
                params,
            ).fetchall()
            # Rank by chunk, not by the eventual matched utterance, so cursors stay stable.
            merged: dict[str, dict[str, Any]] = {}
            if mode == "hybrid" and match_expr:
                for rank, item in enumerate(
                    _keyword_matches(w, match_expr, scope_clauses, scope_params), 1
                ):
                    item["score"] = 1 / (60 + rank)
                    merged[item["id"]] = item
            for rank, row in enumerate(rows, 1):
                contribution = 1 / (60 + rank)
                if row["id"] in merged:
                    merged[row["id"]]["score"] += contribution
                else:
                    merged[row["id"]] = {**row, "score": contribution}
            paged = paginate(
                list(merged.values()),
                {**p, "limit": limit},
                sort_key=lambda i: (
                    -float(i["score"]),
                    int(i["start_ms"]),
                    str(i["id"]),
                ),
            )
            return {
                "items": [
                    _format_transcript_item(
                        w,
                        item,
                        groups,
                        score=item["score"],
                        semantic_only="keyword_rank" not in item,
                    )
                    for item in paged["items"]
                ],
                "next_cursor": paged["next_cursor"],
                "retrieval_mode": mode,
                "requested_mode": mode,
                "fallback_reason": None,
            }
        except (ImportError, AttributeError, IndexError, AppError, ProviderError) as exc:
            return _keyword_fallback(
                "Embedding runtime or authorization is unavailable: "
                + getattr(exc, "code", type(exc).__name__)
            )

    r["search.query"] = search

    async def _prepare_ask(p: dict[str, Any], *, local_only: bool = False) -> dict[str, Any]:
        # Ask is strictly transcript-only; never send local notes/actions/minutes into Ask evidence.
        result = await search({**p, "sources": ["transcript"], "limit": 100}, local_only=local_only)
        selected: list[dict[str, Any]] = []
        budget = int(p.get("context_char_budget", 24000))
        seen: set[tuple[str, int, int]] = set()
        require(
            1000 <= budget <= 100000,
            "invalid_budget",
            "Ask evidence budget must be 1000..100000 characters.",
            status=422,
        )
        for item in result["items"]:
            item_start = int(item.get("chunk_start_ms", item["start_ms"]))
            item_end = int(item.get("chunk_end_ms", item["end_ms"]))
            key = (item["meeting_id"], item_start, item_end)
            if any(
                key[0] == other[0] and max(key[1], other[1]) <= min(key[2], other[2])
                for other in seen
            ):
                continue
            if len(selected) >= 12 or len(item["excerpt"]) > budget:
                continue
            budget -= len(item["excerpt"])
            seen.add(key)
            selected.append(item)
        allowed: dict[str, dict[str, Any]] = {}
        snapshot_revisions: dict[str, tuple[int, str | None]] = {}
        deduped: list[dict[str, Any]] = []
        for item in selected:
            sid = str(item["utterance_id"] or item["start_utterance_id"])
            if sid in allowed:
                continue
            utterance = w.require_item("utterances", sid)
            source = {**item, "source_id": sid, "source_revision": utterance["text_revision"]}
            allowed[sid] = source
            deduped.append(source)
            meeting_row = w.get("meetings", item["meeting_id"])
            active_run_row = w.connection.execute(
                "SELECT id FROM transcript_runs WHERE meeting_id=? AND state='active'",
                (item["meeting_id"],),
            ).fetchone()
            snapshot_revisions[item["meeting_id"]] = (
                meeting_row["transcript_revision"] if meeting_row else -1,
                active_run_row["id"] if active_run_row else None,
            )
        selected = deduped
        evidence: list[dict[str, Any]] = [
            {
                "id": item["source_id"],
                "source_id": item["source_id"],
                "meeting_id": item["meeting_id"],
                "meeting_title": item.get("meeting_title"),
                "text": item["excerpt"],
                "start_ms": int(item.get("chunk_start_ms", item["start_ms"])),
                "end_ms": int(item.get("chunk_end_ms", item["end_ms"])),
                "revision": item["source_revision"],
                "source_revision": item["source_revision"],
            }
            for item in selected
        ]
        return {
            "result": result,
            "selected": selected,
            "allowed": allowed,
            "snapshot_revisions": snapshot_revisions,
            "evidence": evidence,
        }

    def _resolve_ask_route(p: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        require(
            w.inference is not None,
            "ai_unconfigured",
            "Ask requires a selected AI provider; keyword search remains available.",
            status=503,
        )
        policy = p.get("policy") or task_policy(w, "ask", {"project_id": p.get("project_id")})
        require(
            bool(policy),
            "policy_required",
            "Choose a model for questions in Settings.",
            status=422,
        )
        assert policy is not None
        try:
            resolved = resolve_policy(w, policy)
            conn = resolved["connection"]
            prof = resolved["profile"]
            execution = resolve_capabilities(
                Connection.model_validate(conn), ModelProfile.model_validate(prof)
            ).execution
            route_info = {
                "destination": conn.get("destination"),
                "model": prof.get("model"),
                "adapter": conn.get("adapter"),
                "execution": execution,
                "policy_revision": resolved.get("revision"),
                "scope": resolved.get("scope", "workspace"),
                "data_classes": list(resolved.get("data_classes", [])),
                "fallbacks": [
                    {
                        "destination": fb["connection"].get("destination"),
                        "model": fb["profile"].get("model"),
                        "adapter": fb["connection"].get("adapter"),
                    }
                    for fb in resolved.get("fallbacks", [])
                ],
            }
        except ProviderError as exc:
            status = 503 if exc.code in ("model_missing", "connection_disabled") else 422
            raise AppError(exc.code, exc.message, status=status) from None
        return policy, route_info

    def _ask_review_fingerprint(
        p: dict[str, Any], evidence: list[dict[str, Any]], route_info: dict[str, Any]
    ) -> str:
        return fingerprint(
            {
                "query": p["query"],
                "scope": {
                    key: p[key]
                    for key in ("project_id", "meeting_ids", "from_date", "to_date", "mode")
                    if key in p and p[key] not in (None, "", [])
                },
                "route": route_info,
                "evidence": evidence,
            }
        )

    def _has_active_consent(route_info: dict[str, Any]) -> bool:
        if route_info.get("execution") == "local":
            return True
        destination = route_info.get("destination")
        if not destination:
            return False
        scope = route_info.get("scope", "workspace")
        classes = set(route_info.get("data_classes") or ["historical_text", "historical_excerpts"])
        return any(
            c["destination_fingerprint"] == destination
            and c.get("revoked_at") is None
            and c["scope"] == scope
            and classes <= set(c["data_classes"])
            for c in w.list("consents")
        )

    async def ask_preview(p: dict[str, Any]) -> dict[str, Any]:
        prepared = await _prepare_ask(p, local_only=True)
        _, route_info = _resolve_ask_route(p)
        evidence = prepared["evidence"]
        result = prepared["result"]
        effective_p = {**p, "mode": result["retrieval_mode"]}
        review_fp = _ask_review_fingerprint(effective_p, evidence, route_info)
        return {
            "query": p["query"],
            "destination": route_info["destination"],
            "model": route_info["model"],
            "adapter": route_info["adapter"],
            "execution": route_info["execution"],
            "fallbacks": route_info["fallbacks"],
            "consent_granted": _has_active_consent(route_info),
            "data_classes": route_info["data_classes"],
            "scope": route_info["scope"],
            "excerpts": [
                {
                    "source_id": item["source_id"],
                    "meeting_id": item["meeting_id"],
                    "meeting_title": item.get("meeting_title") or "",
                    "start_ms": item["start_ms"],
                    "end_ms": item["end_ms"],
                    "source_revision": item["source_revision"],
                    "text": item["text"],
                }
                for item in evidence
            ],
            "excerpt_count": len(evidence),
            "total_chars": sum(len(item["text"]) for item in evidence),
            "review_fingerprint": review_fp,
            "retrieval_mode": result["retrieval_mode"],
            "fallback_reason": result.get("fallback_reason"),
        }

    async def ask(p: dict[str, Any]) -> dict[str, Any]:
        # When confirming a reviewed preview, use local-only retrieval so no unreviewed remote
        # embedding call happens before review_fingerprint validation.
        expected_fp = p.get("review_fingerprint")
        prepared = await _prepare_ask(p, local_only=expected_fp is not None)
        result = prepared["result"]
        selected = prepared["selected"]
        allowed = prepared["allowed"]
        snapshot_revisions = prepared["snapshot_revisions"]
        evidence = prepared["evidence"]
        destination_label: str | None = None
        if not selected:
            answer = "Insufficient evidence: no relevant passages were found in the selected scope."
            insufficient = True
            output: dict[str, Any] = {}
            citations: list[dict[str, Any] | str] = []
        else:
            policy, route_info = _resolve_ask_route(p)
            destination_label = route_info.get("destination")
            if expected_fp is not None:
                effective_p = {**p, "mode": result["retrieval_mode"]}
                current_fp = _ask_review_fingerprint(effective_p, evidence, route_info)
                require(
                    isinstance(expected_fp, str) and expected_fp == current_fp,
                    "ask_review_changed",
                    "The destination or matching excerpts changed since you reviewed them. Review again before sending.",
                    status=409,
                )
            if (
                p.get("historical_excerpt_consent") is True
                and route_info.get("execution") != "local"
                and route_info.get("destination")
                and not _has_active_consent(route_info)
            ):
                with w.transaction():
                    w.put(
                        "consents",
                        new_id(),
                        {
                            "purpose": "ask",
                            "destination_fingerprint": route_info["destination"],
                            "data_classes": route_info["data_classes"]
                            or ["historical_text", "historical_excerpts"],
                            "scope": route_info["scope"],
                            "accepted_at": now_ms(),
                        },
                    )
            assert w.inference is not None
            output = await w.inference.generate(
                "ask",
                evidence,
                policy,
                context={
                    "query": p["query"],
                    "scope": {key: p[key] for key in ("project_id", "meeting_ids") if key in p},
                },
            )
            destination_label = output.get("destination", destination_label)
            response = output.get("result", output)
            answer = response.get("answer", "")
            insufficient = bool(response.get("insufficient_evidence", False))
            citations = response.get("citations", [])
            require(
                isinstance(answer, str) and bool(answer),
                "invalid_answer",
                "Provider returned no grounded answer.",
                status=422,
            )
            require(
                insufficient or bool(citations),
                "missing_citations",
                "Grounded Ask answer must cite selected evidence.",
                status=422,
            )
            for citation in citations:
                cid = str(
                    citation.get("source_id", citation.get("id", citation.get("citation_id", "")))
                    if isinstance(citation, dict)
                    else citation
                )
                require(
                    cid in allowed,
                    "unknown_citation",
                    "Ask answer cited evidence outside the selected passages.",
                    status=422,
                )
                if isinstance(citation, dict) and citation.get("start_ms") is not None:
                    source = allowed[cid]
                    src_start = int(source.get("chunk_start_ms", source["start_ms"]))
                    src_end = int(source.get("chunk_end_ms", source["end_ms"]))
                    require(
                        src_start
                        <= citation["start_ms"]
                        <= citation.get("end_ms", citation["start_ms"])
                        <= src_end,
                        "invalid_citation_range",
                        "Citation range is outside its selected evidence.",
                        status=422,
                    )
        with w.transaction():
            stale_meetings: set[str] = set()
            for meeting_id, (snap_rev, snap_run) in snapshot_revisions.items():
                meeting_row = w.get("meetings", meeting_id)
                active_run_row = w.connection.execute(
                    "SELECT id FROM transcript_runs WHERE meeting_id=? AND state='active'",
                    (meeting_id,),
                ).fetchone()
                current_rev = meeting_row["transcript_revision"] if meeting_row else -1
                current_run = active_run_row["id"] if active_run_row else None
                if current_rev != snap_rev or current_run != snap_run:
                    stale_meetings.add(meeting_id)
            stale_utterances: set[str] = set()
            for sid, source in allowed.items():
                utt = w.get("utterances", sid)
                if utt is None or utt["text_revision"] != source["source_revision"]:
                    stale_utterances.add(sid)
            answer_stale = bool(stale_meetings or stale_utterances)
            item = w.put(
                "ask_answers",
                new_id(),
                {
                    "query": p["query"],
                    "scope": {key: p[key] for key in ("project_id", "meeting_ids") if key in p},
                    "retrieval_fingerprint": fingerprint([i["id"] for i in selected]),
                    "answer": answer,
                    "insufficient_evidence": int(insufficient),
                    "prompt_version": output.get("prompt_version", "none"),
                    **({"stale": True} if answer_stale else {}),
                },
            )
            stored: list[dict[str, Any]] = []
            for citation in citations:
                cid = str(
                    citation.get("source_id", citation.get("id", citation.get("citation_id", "")))
                    if isinstance(citation, dict)
                    else citation
                )
                source = allowed[cid]
                is_stale = source["meeting_id"] in stale_meetings or cid in stale_utterances
                stored_row = w.put(
                    "citations",
                    new_id(),
                    {
                        "owner_ask_answer_id": item["id"],
                        "meeting_id": source["meeting_id"],
                        "source_utterance_id": cid,
                        "source_revision": source["source_revision"],
                        "start_ms": int(source.get("chunk_start_ms", source["start_ms"])),
                        "end_ms": int(source.get("chunk_end_ms", source["end_ms"])),
                        "quote_snapshot": source["excerpt"],
                        "stale": int(is_stale),
                    },
                )
                stored.append({**stored_row, "meeting_title": source.get("meeting_title") or ""})
            return {
                "item": {
                    **item,
                    **({"destination": destination_label} if destination_label else {}),
                },
                "citations": stored,
                "stale": answer_stale,
                "destination": destination_label,
                "retrieval_mode": result["retrieval_mode"],
                "fallback_reason": result.get("fallback_reason"),
            }

    r["ask.preview"] = ask_preview
    r["ask.query"] = ask
