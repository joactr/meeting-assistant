"""Behavioral regression tests for Section 2: 'Retomar la última reunión' (local, no AI)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from meeting_assistant.domain.model import new_id
from meeting_assistant.workspace import Workspace


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    clock = [int(datetime(2026, 12, 11, 10, 0, tzinfo=UTC).timestamp() * 1000)]

    def now():
        clock[0] += 1000
        return clock[0]

    monkeypatch.setattr("meeting_assistant.infrastructure.sqlite.store.now_ms", now)
    value = Workspace(tmp_path / "workspace.sqlite")
    monkeypatch.setattr(value, "now_ms", now)
    yield value
    value.close()


def _create_meeting(
    workspace: Workspace,
    title: str,
    *,
    series_id: str | None = None,
    state: str = "complete",
    started_at: int | None = None,
) -> dict:
    created = workspace.dispatch(
        "meetings.create",
        {
            "title": title,
            "source": "mic",
            **({"calendar_series_id": series_id} if series_id else {}),
        },
    )["item"]
    if state != "draft" or started_at is not None:
        changes: dict = {"state": state}
        if started_at is not None:
            changes["started_at"] = started_at
        created = workspace.put(
            "meetings", created["id"], changes, expected_revision=created["revision"]
        )
    return created


def _add_utterance(workspace: Workspace, meeting_id: str, text: str, start_ms: int = 1000) -> dict:
    run = workspace.list("transcript_runs", {"meeting_id": meeting_id, "state": "active"})[0]
    return workspace.put(
        "utterances",
        new_id(),
        {
            "meeting_id": meeting_id,
            "run_id": run["id"],
            "start_ms": start_ms,
            "end_ms": start_ms + 4000,
            "text": text,
            "is_final": 1,
        },
    )


def test_series_resume_shows_open_action_once_and_closing_removes_from_pending_only(workspace):
    """Product test: Friday leaves 'Ana revisa el contrato' open; Monday shows it once with
    owner and source; closing it removes it from pending while preserving history."""
    series = "weekly-ops"
    friday = _create_meeting(workspace, "Weekly Ops - Friday", series_id=series, started_at=100000)
    utt = _add_utterance(workspace, friday["id"], "Ana revisa el contrato antes del lunes.", 90000)
    action = workspace.dispatch(
        "actions.create",
        {
            "meeting_id": friday["id"],
            "description": "Ana revisa el contrato",
            "assignee_text": "Ana",
            "due_date": "2026-12-14",
            "status": "open",
        },
    )["item"]
    workspace.put(
        "entity_sources",
        new_id(),
        {
            "action_id": action["id"],
            "meeting_id": friday["id"],
            "utterance_id": utt["id"],
            "source_revision": utt["text_revision"],
            "start_ms": utt["start_ms"],
            "end_ms": utt["end_ms"],
            "quote_snapshot": utt["text"],
        },
    )

    monday = _create_meeting(workspace, "Weekly Ops - Monday", series_id=series, state="draft")
    resumed = workspace.dispatch("resume.get", {"meeting_id": monday["id"]})

    assert resumed["mode"] == "series"
    assert resumed["previous_meeting"]["id"] == friday["id"]
    assert len(resumed["unresolved_actions"]) == 1
    pending = resumed["unresolved_actions"][0]
    assert pending["id"] == action["id"]
    assert pending["description"] == "Ana revisa el contrato"
    assert pending["assignee"] == "Ana"
    assert pending["sources"][0]["utterance_id"] == utt["id"]
    assert pending["sources"][0]["meeting_id"] == friday["id"]

    # Close the original action
    workspace.dispatch(
        "actions.update",
        {"id": action["id"], "expected_revision": pending["revision"], "status": "done"},
    )

    resumed_after = workspace.dispatch("resume.get", {"meeting_id": monday["id"]})
    assert resumed_after["unresolved_actions"] == []

    # Remains in original meeting history as done
    stored = workspace.require_item("actions", action["id"])
    assert stored["status"] == "done"
    assert stored["meeting_id"] == friday["id"]


def test_changed_decisions_distinguished_and_never_fabricated(workspace):
    series = "architecture-sync"
    m1 = _create_meeting(workspace, "Arch Sync 1", series_id=series, started_at=100000)
    m2 = _create_meeting(workspace, "Arch Sync 2", series_id=series, started_at=200000)
    draft = _create_meeting(workspace, "Arch Sync 3", series_id=series, state="draft")

    # Unchanged decision in m1 only -> must NOT be fabricated as changed
    workspace.put(
        "artifacts",
        new_id(),
        {
            "meeting_id": m1["id"],
            "kind": "decision",
            "title": "Use SQLite WAL mode",
            "description": "Default journal mode",
            "status": "agreed",
        },
    )

    # Identical decision repeated in m1 and m2 -> still no change
    for meeting in (m1, m2):
        workspace.put(
            "artifacts",
            new_id(),
            {
                "meeting_id": meeting["id"],
                "kind": "decision",
                "title": "Keep local storage",
                "description": "No cloud sync",
                "status": "agreed",
            },
        )

    # Decision whose details changed between m1 and m2
    d_old = workspace.put(
        "artifacts",
        new_id(),
        {
            "meeting_id": m1["id"],
            "kind": "decision",
            "title": "Contract signing date",
            "description": "Sign on Friday",
            "status": "agreed",
            "date": "2026-12-11",
        },
    )
    d_new = workspace.put(
        "artifacts",
        new_id(),
        {
            "meeting_id": m2["id"],
            "kind": "decision",
            "title": "Contract signing date",
            "description": "Sign on Monday",
            "status": "agreed",
            "date": "2026-12-14",
        },
    )

    # Explicit artifact_link supersedes
    d_prev_link = workspace.put(
        "artifacts",
        new_id(),
        {
            "meeting_id": m1["id"],
            "kind": "decision",
            "title": "Vendor A for hosting",
            "status": "superseded",
        },
    )
    d_curr_link = workspace.put(
        "artifacts",
        new_id(),
        {
            "meeting_id": m2["id"],
            "kind": "decision",
            "title": "Vendor B for hosting",
            "status": "agreed",
        },
    )
    workspace.put(
        "artifact_links",
        new_id(),
        {
            "artifact_id": d_curr_link["id"],
            "related_artifact_id": d_prev_link["id"],
            "relation": "supersedes",
            "provenance_ref": "manual",
        },
    )

    resumed = workspace.dispatch("resume.get", {"meeting_id": draft["id"]})
    changes = resumed["changed_decisions"]
    assert len(changes) == 2

    by_kind = {item["change_kind"]: item for item in changes}
    assert by_kind["linked"]["previous"]["id"] == d_prev_link["id"]
    assert by_kind["linked"]["current"]["id"] == d_curr_link["id"]
    assert by_kind["updated"]["previous"]["id"] == d_old["id"]
    assert by_kind["updated"]["current"]["id"] == d_new["id"]

    # Unchanged decision from m2 stays in recent_decisions, not changed_decisions
    recent_titles = {item["title"] for item in resumed["recent_decisions"]}
    assert "Keep local storage" in recent_titles
    assert "Contract signing date" not in recent_titles


def test_single_meeting_without_changes_does_not_fabricate_changed_decisions(workspace):
    prev = _create_meeting(workspace, "Solo Sync", started_at=100000)
    workspace.put(
        "artifacts",
        new_id(),
        {
            "meeting_id": prev["id"],
            "kind": "decision",
            "title": "Ship beta next week",
            "status": "agreed",
        },
    )
    draft = _create_meeting(workspace, "Next Sync", state="draft")

    # Without calendar series, mode is none until user picks previous meeting
    empty = workspace.dispatch("resume.get", {"meeting_id": draft["id"]})
    assert empty["mode"] == "none"
    assert empty["previous_meeting"] is None
    assert any(item["id"] == prev["id"] for item in empty["available_meetings"])

    # With manual previous_meeting_id, returns that meeting's context without fabricating changes
    manual = workspace.dispatch(
        "resume.get", {"meeting_id": draft["id"], "previous_meeting_id": prev["id"]}
    )
    assert manual["mode"] == "manual"
    assert manual["previous_meeting"]["id"] == prev["id"]
    assert manual["changed_decisions"] == []
    assert [d["title"] for d in manual["recent_decisions"]] == ["Ship beta next week"]


def test_open_questions_and_idempotent_add_to_agenda(workspace):
    series = "product-weekly"
    prev = _create_meeting(workspace, "Product Weekly 1", series_id=series, started_at=100000)
    utt = _add_utterance(workspace, prev["id"], "Who owns the Lisbon rollout?", 45000)
    q_open = workspace.put(
        "questions",
        new_id(),
        {
            "meeting_id": prev["id"],
            "utterance_id": utt["id"],
            "text": "Who owns the Lisbon rollout?",
            "status": "open",
        },
    )
    workspace.put(
        "questions",
        new_id(),
        {
            "meeting_id": prev["id"],
            "text": "Already answered?",
            "status": "answered",
        },
    )

    draft = _create_meeting(workspace, "Product Weekly 2", series_id=series, state="draft")
    resumed = workspace.dispatch("resume.get", {"meeting_id": draft["id"]})
    assert len(resumed["open_questions"]) == 1
    q = resumed["open_questions"][0]
    assert q["id"] == q_open["id"]
    assert q["sources"][0]["utterance_id"] == utt["id"]
    assert q["in_agenda"] is False

    # First add writes to meeting human_notes Agenda block and increments note_revision
    first = workspace.dispatch(
        "resume.add_agenda",
        {
            "meeting_id": draft["id"],
            "text": q["agenda_text"],
            "item_kind": "question",
            "item_id": q["id"],
            "agenda_key": q["agenda_key"],
        },
    )
    assert first["added"] is True
    assert first["duplicate"] is False

    # Second add is idempotent and does not duplicate the bullet
    second = workspace.dispatch(
        "resume.add_agenda",
        {
            "meeting_id": draft["id"],
            "text": q["agenda_text"],
            "item_kind": "question",
            "item_id": q["id"],
            "agenda_key": q["agenda_key"],
        },
    )
    assert second["added"] is False
    assert second["duplicate"] is True

    notes = workspace.dispatch("notes.get", {"meeting_id": draft["id"]})["item"]
    agenda_blocks = [b for b in notes["blocks"] if b.get("heading") == "Agenda"]
    assert len(agenda_blocks) == 1
    assert agenda_blocks[0]["body"].count("Who owns the Lisbon rollout?") == 1

    # resume.get now reports the question as already in_agenda
    refreshed = workspace.dispatch("resume.get", {"meeting_id": draft["id"]})
    assert refreshed["open_questions"][0]["in_agenda"] is True
