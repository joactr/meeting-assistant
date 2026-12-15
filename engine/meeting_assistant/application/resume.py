from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, cast

from meeting_assistant.application.transcripts import all_items
from meeting_assistant.domain.errors import require
from meeting_assistant.domain.model import fingerprint
from meeting_assistant.domain.ports import CommandRegistry

if TYPE_CHECKING:
    from meeting_assistant.workspace import Workspace

AGENDA_BLOCK_ID_PREFIX = "resume-agenda-"
AGENDA_BLOCK_HEADING = "Agenda"
_WHITESPACE_RE = re.compile(r"\s+")
_PUNCT_RE = re.compile(r"[^\w\s]+", re.UNICODE)
_BULLET_PREFIX_RE = re.compile(r"^\s*(?:[-*•]+|\d+[.)])\s*")
_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "con",
        "de",
        "del",
        "el",
        "en",
        "for",
        "from",
        "in",
        "is",
        "la",
        "las",
        "los",
        "of",
        "on",
        "or",
        "para",
        "por",
        "que",
        "se",
        "the",
        "to",
        "un",
        "una",
        "with",
        "y",
    }
)


def _normalize_text(value: str) -> str:
    return _WHITESPACE_RE.sub(" ", value.strip()).casefold()


def _topic_key(value: str) -> str:
    cleaned = _PUNCT_RE.sub(" ", value.casefold())
    tokens = [token for token in cleaned.split() if len(token) > 2 and token not in _STOPWORDS]
    if not tokens:
        tokens = [token for token in cleaned.split() if token]
    return " ".join(tokens)


def _meeting_sort_key(meeting: dict[str, Any]) -> tuple[int, str]:
    timestamp = meeting.get("started_at") or meeting.get("created_at") or 0
    return (int(timestamp), str(meeting["id"]))


def _meeting_summary(meeting: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": meeting["id"],
        "title": meeting.get("title") or "Untitled",
        "state": meeting.get("state"),
        "started_at": meeting.get("started_at"),
        "created_at": meeting.get("created_at"),
        "project_id": meeting.get("project_id"),
        "calendar_series_id": meeting.get("calendar_series_id"),
    }


def _existing_agenda_lines(w: Workspace, meeting: dict[str, Any]) -> set[str]:
    seen: set[str] = set()
    config: dict[str, Any] = meeting.get("config_snapshot") or {}
    human_agenda = config.get("human_agenda")
    if isinstance(human_agenda, str):
        for raw in human_agenda.splitlines():
            line = _BULLET_PREFIX_RE.sub("", raw).strip()
            if line:
                seen.add(_normalize_text(line))
    notes_doc: dict[str, Any] = w.get("human_notes", meeting["id"]) or {}
    for block in notes_doc.get("blocks", []):
        heading = _normalize_text(str(block.get("heading") or ""))
        block_id = str(block.get("id") or "")
        if block_id.startswith(AGENDA_BLOCK_ID_PREFIX) or heading == "agenda":
            for raw in str(block.get("body") or "").splitlines():
                line = _BULLET_PREFIX_RE.sub("", raw).strip()
                if line:
                    seen.add(_normalize_text(line))
            for key in block.get("agenda_keys", []):
                if isinstance(key, str) and key:
                    seen.add(key)
    return seen


def _agenda_entry_key(item_kind: str, item_id: str | None, text: str) -> str:
    if item_id:
        return f"{item_kind}:{item_id}"
    return f"{item_kind}:{fingerprint(_normalize_text(text))[:12]}"


def _agenda_line(text: str, *, owner: str | None = None) -> str:
    clean = _WHITESPACE_RE.sub(" ", text.strip())
    if owner:
        clean_owner = _WHITESPACE_RE.sub(" ", owner.strip())
        if clean_owner and clean_owner.casefold() not in clean.casefold():
            return f"{clean} ({clean_owner})"
    return clean


def _source_from_entity_row(
    row: dict[str, Any], meeting_title: str, *, fallback_target: str, fallback_section: str
) -> dict[str, Any]:
    meeting_id = str(row["meeting_id"])
    if row.get("utterance_id"):
        return {
            "kind": "utterance",
            "meeting_id": meeting_id,
            "meeting_title": meeting_title,
            "utterance_id": row["utterance_id"],
            "start_ms": row.get("start_ms"),
            "end_ms": row.get("end_ms"),
            "quote": row.get("quote_snapshot") or "",
        }
    if row.get("note_id"):
        return {
            "kind": "note",
            "meeting_id": meeting_id,
            "meeting_title": meeting_title,
            "target": "note",
            "section": row["note_id"],
            "quote": row.get("quote_snapshot") or "",
        }
    return {
        "kind": fallback_target,
        "meeting_id": meeting_id,
        "meeting_title": meeting_title,
        "target": fallback_target,
        "section": fallback_section,
        "quote": row.get("quote_snapshot") or "",
    }


def _sources_for_action(
    w: Workspace, action: dict[str, Any], meeting_title: str
) -> list[dict[str, Any]]:
    rows = all_items(w, "entity_sources", {"action_id": action["id"]})
    sources = [
        _source_from_entity_row(
            row, meeting_title, fallback_target="action", fallback_section=action["id"]
        )
        for row in rows
    ]
    if not sources:
        sources.append(
            {
                "kind": "action",
                "meeting_id": action["meeting_id"],
                "meeting_title": meeting_title,
                "target": "action",
                "section": action["id"],
                "quote": action.get("description") or "",
            }
        )
    return sources


def _sources_for_artifact(
    w: Workspace, artifact: dict[str, Any], meeting_title: str
) -> list[dict[str, Any]]:
    rows = all_items(w, "entity_sources", {"artifact_id": artifact["id"]})
    sources = [
        _source_from_entity_row(
            row, meeting_title, fallback_target="meeting", fallback_section=artifact["id"]
        )
        for row in rows
    ]
    if not sources and artifact.get("meeting_id"):
        sources.append(
            {
                "kind": "meeting",
                "meeting_id": artifact["meeting_id"],
                "meeting_title": meeting_title,
                "quote": artifact.get("title") or "",
            }
        )
    return sources


def _sources_for_question(
    w: Workspace, question: dict[str, Any], meeting_title: str
) -> list[dict[str, Any]]:
    sources: list[dict[str, Any]] = []
    if question.get("utterance_id"):
        utterance = w.get("utterances", question["utterance_id"])
        sources.append(
            {
                "kind": "utterance",
                "meeting_id": question["meeting_id"],
                "meeting_title": meeting_title,
                "utterance_id": question["utterance_id"],
                "start_ms": utterance.get("start_ms") if utterance else None,
                "end_ms": utterance.get("end_ms") if utterance else None,
                "quote": (utterance.get("text") if utterance else None)
                or question.get("text")
                or "",
            }
        )
    else:
        rows = all_items(w, "entity_sources", {"question_id": question["id"]})
        sources.extend(
            _source_from_entity_row(
                row, meeting_title, fallback_target="meeting", fallback_section=question["id"]
            )
            for row in rows
        )
    if not sources:
        sources.append(
            {
                "kind": "meeting",
                "meeting_id": question["meeting_id"],
                "meeting_title": meeting_title,
                "quote": question.get("text") or "",
            }
        )
    return sources


def _decision_entry(w: Workspace, artifact: dict[str, Any], meeting_title: str) -> dict[str, Any]:
    payload = cast(dict[str, Any], artifact.get("payload") or {})
    return {
        "id": artifact["id"],
        "meeting_id": artifact["meeting_id"],
        "meeting_title": meeting_title,
        "title": artifact.get("title") or "",
        "description": artifact.get("description") or payload.get("description") or "",
        "status": artifact.get("status") or "open",
        "owner": artifact.get("owner_text") or payload.get("owner"),
        "date": artifact.get("date") or payload.get("date"),
        "sources": _sources_for_artifact(w, artifact, meeting_title),
    }


def _collect_decisions(
    w: Workspace, ordered_meetings: list[dict[str, Any]], titles: dict[str, str]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return (changed_decisions, recent_decisions) without fabricating changes.

    A decision is only reported in `changed_decisions` when there is real local evidence of a
    change:
      1. An explicit `artifact_links` row (e.g. supersedes/replaces/updates/changes), OR
      2. A decision artifact explicitly marked `superseded`/`changed`/`revised` alongside a newer
         decision on the same topic, OR
      3. Two distinct meetings in the series both contain a decision artifact matching the same
         normalized topic key where the text, status, owner, or date actually differs.
    When there is only one meeting or no evidence of change, `changed_decisions` is empty and
    the latest meeting's decisions are returned in `recent_decisions`.
    """
    all_decisions: list[dict[str, Any]] = []
    by_id: dict[str, dict[str, Any]] = {}
    meeting_order = {meeting["id"]: idx for idx, meeting in enumerate(ordered_meetings)}

    for meeting in ordered_meetings:
        for artifact in all_items(
            w, "artifacts", {"meeting_id": meeting["id"], "kind": "decision"}
        ):
            all_decisions.append(artifact)
            by_id[artifact["id"]] = artifact

    # Chronological oldest -> newest for comparison
    all_decisions.sort(
        key=lambda a: (
            meeting_order.get(str(a.get("meeting_id")), 0),
            int(a.get("created_at") or 0),
            str(a["id"]),
        )
    )

    changed: list[dict[str, Any]] = []
    paired_ids: set[tuple[str, str]] = set()
    changed_current_ids: set[str] = set()

    # 1. Explicit artifact_links between scoped decision artifacts
    if by_id:
        for link in all_items(w, "artifact_links"):
            left = by_id.get(str(link.get("artifact_id")))
            right = by_id.get(str(link.get("related_artifact_id")))
            if not left or not right or left["id"] == right["id"]:
                continue
            relation = str(link.get("relation") or "").casefold()
            if relation not in {
                "supersedes",
                "superseded_by",
                "replaces",
                "replaced_by",
                "updates",
                "updated_by",
                "changes",
                "changed_by",
                "revises",
                "revised_by",
            }:
                continue
            if relation.endswith("_by"):
                prev_art, curr_art = left, right
            else:
                curr_art, prev_art = left, right
            pair = (prev_art["id"], curr_art["id"])
            if pair in paired_ids:
                continue
            paired_ids.add(pair)
            changed_current_ids.add(curr_art["id"])
            changed.append(
                {
                    "id": f"link:{prev_art['id']}:{curr_art['id']}",
                    "change_kind": "linked",
                    "relation": relation,
                    "previous": _decision_entry(
                        w, prev_art, titles.get(str(prev_art["meeting_id"]), "Previous meeting")
                    ),
                    "current": _decision_entry(
                        w, curr_art, titles.get(str(curr_art["meeting_id"]), "Previous meeting")
                    ),
                }
            )

    # 2. Cross-meeting topic match with actual difference (title/description/status/owner/date)
    by_topic: dict[str, list[dict[str, Any]]] = {}
    for artifact in all_decisions:
        key = _topic_key(str(artifact.get("title") or ""))
        if not key:
            continue
        by_topic.setdefault(key, []).append(artifact)

    for group in by_topic.values():
        if len(group) < 2:
            continue
        prev_art = group[-2]
        curr_art = group[-1]
        if prev_art["meeting_id"] == curr_art["meeting_id"]:
            continue
        pair = (prev_art["id"], curr_art["id"])
        if pair in paired_ids:
            continue
        prev_entry = _decision_entry(
            w, prev_art, titles.get(str(prev_art["meeting_id"]), "Previous meeting")
        )
        curr_entry = _decision_entry(
            w, curr_art, titles.get(str(curr_art["meeting_id"]), "Previous meeting")
        )
        differs = (
            _normalize_text(prev_entry["title"]) != _normalize_text(curr_entry["title"])
            or _normalize_text(prev_entry["description"])
            != _normalize_text(curr_entry["description"])
            or prev_entry["status"] != curr_entry["status"]
            or _normalize_text(str(prev_entry.get("owner") or ""))
            != _normalize_text(str(curr_entry.get("owner") or ""))
            or str(prev_entry.get("date") or "") != str(curr_entry.get("date") or "")
        )
        if not differs:
            continue
        paired_ids.add(pair)
        changed_current_ids.add(curr_art["id"])
        changed.append(
            {
                "id": f"diff:{prev_art['id']}:{curr_art['id']}",
                "change_kind": "updated",
                "relation": "updated",
                "previous": prev_entry,
                "current": curr_entry,
            }
        )

    # 3. Single decision explicitly marked superseded/changed/revised (known change, no paired replacement)
    for artifact in all_decisions:
        status = str(artifact.get("status") or "").casefold()
        if status not in {"superseded", "changed", "revised", "reopened", "cancelled"}:
            continue
        if any(artifact["id"] in pair for pair in paired_ids):
            continue
        entry = _decision_entry(
            w, artifact, titles.get(str(artifact["meeting_id"]), "Previous meeting")
        )
        changed.append(
            {
                "id": f"status:{artifact['id']}",
                "change_kind": "status_changed",
                "relation": status,
                "previous": entry,
                "current": None,
            }
        )

    # Recent decisions from the most recent scoped meeting (for context when nothing changed)
    latest_meeting_id = ordered_meetings[-1]["id"] if ordered_meetings else None
    recent_decisions = [
        _decision_entry(w, artifact, titles.get(str(artifact["meeting_id"]), "Previous meeting"))
        for artifact in reversed(all_decisions)
        if artifact["meeting_id"] == latest_meeting_id and artifact["id"] not in changed_current_ids
    ]

    # Return changed decisions newest-first
    changed.reverse()
    return changed, recent_decisions


def _select_previous_meetings(
    all_meetings: list[dict[str, Any]], meeting: dict[str, Any], previous_meeting_id: str | None
) -> tuple[str, list[dict[str, Any]]]:
    if previous_meeting_id:
        chosen = next((m for m in all_meetings if m["id"] == previous_meeting_id), None)
        require(
            chosen is not None,
            "not_found",
            "Selected previous meeting was not found.",
            status=404,
        )
        assert chosen is not None
        series_id = chosen.get("calendar_series_id")
        if series_id:
            chosen_key = _meeting_sort_key(chosen)
            scoped = [
                m
                for m in all_meetings
                if m.get("calendar_series_id") == series_id and _meeting_sort_key(m) <= chosen_key
            ]
        else:
            scoped = [chosen]
        scoped.sort(key=_meeting_sort_key)
        return "manual", scoped

    series_id = meeting.get("calendar_series_id")
    if series_id:
        scoped = [m for m in all_meetings if m.get("calendar_series_id") == series_id]
        scoped.sort(key=_meeting_sort_key)
        return "series", scoped

    return "none", []


def register_resume(w: Workspace, r: CommandRegistry) -> None:
    def resume_get(p: dict[str, Any]) -> dict[str, Any]:
        meeting = w.require_item("meetings", cast(str, p["meeting_id"]))
        previous_id = p.get("previous_meeting_id")
        if previous_id is not None:
            previous_id = str(previous_id).strip() or None

        candidates = [
            other
            for other in all_items(w, "meetings")
            if other["id"] != meeting["id"] and other["state"] != "draft"
        ]
        candidates.sort(key=_meeting_sort_key, reverse=True)
        mode, ordered = _select_previous_meetings(candidates, meeting, previous_id)
        titles = {m["id"]: str(m.get("title") or "Untitled") for m in ordered}
        agenda_seen = _existing_agenda_lines(w, meeting)

        # Unresolved actions across scoped prior meetings (deduplicated by id, newest meeting first)
        unresolved_actions: list[dict[str, Any]] = []
        for prior in reversed(ordered):
            for action in all_items(w, "actions", {"meeting_id": prior["id"]}):
                if action.get("status") in ("done", "dismissed"):
                    continue
                owner = action.get("assignee_text") or action.get("assignee")
                desc = str(action.get("description") or "").strip()
                key = _agenda_entry_key("action", action["id"], desc)
                line = _agenda_line(desc, owner=owner)
                in_agenda = (
                    key in agenda_seen
                    or _normalize_text(line) in agenda_seen
                    or _normalize_text(desc) in agenda_seen
                )
                unresolved_actions.append(
                    {
                        "id": action["id"],
                        "revision": action["revision"],
                        "meeting_id": action["meeting_id"],
                        "meeting_title": titles.get(action["meeting_id"], "Previous meeting"),
                        "description": desc,
                        "assignee": owner,
                        "due_date": action.get("due_date"),
                        "priority": action.get("priority", "normal"),
                        "status": action.get("status", "open"),
                        "sources": _sources_for_action(
                            w, action, titles.get(action["meeting_id"], "Previous meeting")
                        ),
                        "agenda_key": key,
                        "agenda_text": line,
                        "in_agenda": in_agenda,
                    }
                )

        # Decisions (changed vs recent)
        changed_decisions, recent_decisions = _collect_decisions(w, ordered, titles)
        for entry in changed_decisions:
            current: dict[str, Any] = entry.get("current") or entry["previous"]
            title = str(current.get("title") or "").strip()
            key = _agenda_entry_key("decision", str(current.get("id") or ""), title)
            line = _agenda_line(f"Decision: {title}") if title else ""
            entry["agenda_key"] = key
            entry["agenda_text"] = line
            entry["in_agenda"] = bool(
                key in agenda_seen
                or (line and _normalize_text(line) in agenda_seen)
                or (title and _normalize_text(title) in agenda_seen)
            )

        # Open questions across scoped prior meetings (newest meeting first)
        open_questions: list[dict[str, Any]] = []
        for prior in reversed(ordered):
            for question in all_items(w, "questions", {"meeting_id": prior["id"]}):
                if question.get("status", "open") != "open":
                    continue
                q_text = str(question.get("text") or "").strip()
                key = _agenda_entry_key("question", question["id"], q_text)
                line = _agenda_line(q_text)
                in_agenda = key in agenda_seen or _normalize_text(line) in agenda_seen
                open_questions.append(
                    {
                        "id": question["id"],
                        "revision": question["revision"],
                        "meeting_id": question["meeting_id"],
                        "meeting_title": titles.get(question["meeting_id"], "Previous meeting"),
                        "text": q_text,
                        "status": question.get("status", "open"),
                        "sources": _sources_for_question(
                            w, question, titles.get(question["meeting_id"], "Previous meeting")
                        ),
                        "agenda_key": key,
                        "agenda_text": line,
                        "in_agenda": in_agenda,
                    }
                )

        return {
            "meeting_id": meeting["id"],
            "mode": mode,
            "calendar_series_id": meeting.get("calendar_series_id"),
            "previous_meeting": _meeting_summary(ordered[-1]) if ordered else None,
            "series_meetings": [_meeting_summary(m) for m in reversed(ordered)],
            "available_meetings": [_meeting_summary(m) for m in candidates],
            "unresolved_actions": unresolved_actions,
            "changed_decisions": changed_decisions,
            "recent_decisions": recent_decisions,
            "open_questions": open_questions,
        }

    def resume_add_agenda(p: dict[str, Any]) -> dict[str, Any]:
        meeting = w.require_item("meetings", cast(str, p["meeting_id"]))
        raw_text = str(p.get("text") or "").strip()
        require(
            bool(raw_text) and len(raw_text) <= 2000,
            "invalid_agenda_item",
            "Agenda item text is required and must be at most 2,000 characters.",
            status=422,
        )
        item_kind = str(p.get("item_kind") or "item").strip() or "item"
        item_id = str(p["item_id"]).strip() if p.get("item_id") else None
        key = str(p.get("agenda_key") or "").strip() or _agenda_entry_key(
            item_kind, item_id, raw_text
        )
        normalized = _normalize_text(_BULLET_PREFIX_RE.sub("", raw_text))
        line_text = _BULLET_PREFIX_RE.sub("", raw_text).strip()
        bullet = f"- {line_text}"

        notes_doc: dict[str, Any] = w.get("human_notes", meeting["id"]) or {
            "id": meeting["id"],
            "meeting_id": meeting["id"],
            "revision": 0,
            "blocks": [],
        }
        existing_seen = _existing_agenda_lines(w, meeting)
        if key in existing_seen or normalized in existing_seen:
            return {
                "added": False,
                "duplicate": True,
                "agenda_key": key,
                "notes": notes_doc,
            }

        blocks: list[dict[str, Any]] = [dict(block) for block in notes_doc["blocks"]]
        agenda_block_id = f"{AGENDA_BLOCK_ID_PREFIX}{meeting['id']}"
        agenda_index: int | None = None
        for idx, block in enumerate(blocks):
            if (
                block.get("id") == agenda_block_id
                or _normalize_text(str(block.get("heading") or "")) == "agenda"
            ):
                agenda_index = idx
                break

        if agenda_index is not None:
            block = dict(blocks[agenda_index])
            body = str(block.get("body") or "").rstrip()
            block["body"] = f"{body}\n{bullet}" if body else bullet
            keys: list[str] = list(block.get("agenda_keys", []))
            if key not in keys:
                keys.append(key)
            block["agenda_keys"] = keys
            blocks[agenda_index] = block
        else:
            blocks.insert(
                0,
                {
                    "id": agenda_block_id,
                    "heading": AGENDA_BLOCK_HEADING,
                    "body": bullet,
                    "agenda_keys": [key],
                },
            )

        saved = w.connected.notes.save(
            {
                "meeting_id": meeting["id"],
                "expected_revision": notes_doc.get("revision", 0),
                "blocks": blocks,
            }
        )
        return {
            "added": True,
            "duplicate": False,
            "agenda_key": key,
            "notes": saved["item"],
        }

    r["resume.get"] = resume_get
    r["resume.add_agenda"] = resume_add_agenda
