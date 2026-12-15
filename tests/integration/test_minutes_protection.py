"""Behavioral regression tests for minutes protection, versioning, per-section merge, undo, and CAS."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from meeting_assistant.domain.errors import AppError
from meeting_assistant.domain.model import new_id
from meeting_assistant.workspace import Workspace


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    clock = [int(datetime(2026, 12, 15, 10, 0, tzinfo=UTC).timestamp() * 1000)]

    def tick() -> int:
        clock[0] += 1000
        return clock[0]

    monkeypatch.setattr("meeting_assistant.infrastructure.sqlite.store.now_ms", tick)
    value = Workspace(tmp_path / "workspace.sqlite")
    monkeypatch.setattr(value, "now_ms", tick)
    yield value
    value.close()


def _meeting_with_notes(
    workspace: Workspace, blocks: list[dict[str, Any]]
) -> tuple[dict[str, Any], dict[str, Any]]:
    meeting = workspace.dispatch("meetings.create", {"title": "Weekly sync", "source": "mic"})[
        "item"
    ]
    saved = workspace.dispatch(
        "notes.save",
        {"meeting_id": meeting["id"], "expected_revision": 0, "blocks": blocks},
    )["item"]
    return meeting, saved


def _attach_utterance(workspace: Workspace, meeting_id: str, text: str) -> dict[str, Any]:
    run = workspace.list("transcript_runs", {"meeting_id": meeting_id})[0]
    source = workspace.put(
        "capture_sources",
        new_id(),
        {
            "meeting_id": meeting_id,
            "source_kind": "mic",
            "device_key": "synthetic",
            "display_name": "Mic",
            "epoch": 1,
            "state": "stopped",
            "source_index": 0,
        },
    )
    return workspace.put(
        "utterances",
        new_id(),
        {
            "meeting_id": meeting_id,
            "run_id": run["id"],
            "source_id": source["id"],
            "provider_result_id": f"utt-{new_id()}",
            "start_ms": 0,
            "end_ms": 1000,
            "text": text,
            "is_final": True,
        },
    )


@pytest.mark.asyncio
async def test_one_click_regeneration_when_no_manual_edits_and_undo_restores_previous(
    workspace: Workspace,
) -> None:
    meeting, notes = _meeting_with_notes(
        workspace,
        [
            {"id": "summary", "heading": "Summary", "body": "Initial summary"},
            {"id": "decisions", "heading": "Decisions", "body": "El viernes"},
        ],
    )
    first = await workspace.adispatch(
        "minutes.prepare", {"meeting_id": meeting["id"], "note_revision": notes["revision"]}
    )
    assert first["approved"] is True
    assert first["requires_review"] is False
    assert first["previous_version_id"] is None

    updated_notes = workspace.dispatch(
        "notes.save",
        {
            "meeting_id": meeting["id"],
            "expected_revision": notes["revision"],
            "blocks": [
                {"id": "summary", "heading": "Summary", "body": "Updated summary"},
                {"id": "decisions", "heading": "Decisions", "body": "El viernes"},
            ],
        },
    )["item"]
    second = await workspace.adispatch(
        "minutes.prepare",
        {
            "meeting_id": meeting["id"],
            "note_revision": updated_notes["revision"],
            "expected_minutes_revision": workspace.require_item("minutes_approved", meeting["id"])[
                "revision"
            ],
        },
    )
    assert second["approved"] is True
    assert second["requires_review"] is False
    assert second["previous_version_id"] is not None
    assert second["item"]["sections"][0]["text"] == "Updated summary"

    fetched = workspace.dispatch("minutes.get", {"meeting_id": meeting["id"]})
    assert fetched["pending_candidate"] is None
    assert len(fetched["versions"]) == 1
    assert fetched["versions"][0]["id"] == second["previous_version_id"]

    restored = workspace.dispatch(
        "minutes.restore",
        {
            "meeting_id": meeting["id"],
            "version_id": second["previous_version_id"],
            "expected_revision": second["item"]["revision"],
        },
    )
    assert restored["item"]["sections"][0]["text"] == "Initial summary"


@pytest.mark.asyncio
async def test_manual_edit_triggers_review_preserves_manual_by_default_and_supports_undo(
    workspace: Workspace,
) -> None:
    meeting, notes = _meeting_with_notes(
        workspace,
        [
            {"id": "summary", "heading": "Summary", "body": "Summary v1"},
            {"id": "decisions", "heading": "Decisions", "body": "El viernes"},
        ],
    )
    first = await workspace.adispatch(
        "minutes.prepare", {"meeting_id": meeting["id"], "note_revision": notes["revision"]}
    )

    edited = workspace.dispatch(
        "minutes.edit",
        {
            "meeting_id": meeting["id"],
            "expected_revision": first["item"]["revision"],
            "sections": [
                {"id": "summary", "title": "Summary", "text": "Summary v1"},
                {"id": "decisions", "title": "Decisions", "text": "El lunes"},
            ],
        },
    )
    assert edited["previous_version_id"] is not None
    by_id = {s["id"]: s for s in edited["item"]["sections"]}
    assert by_id["summary"]["manually_edited"] is False
    assert by_id["decisions"]["manually_edited"] is True

    # Regenerate with new summary while decisions still says "El viernes".
    notes_v2 = workspace.dispatch(
        "notes.save",
        {
            "meeting_id": meeting["id"],
            "expected_revision": notes["revision"],
            "blocks": [
                {"id": "summary", "heading": "Summary", "body": "Summary v2"},
                {"id": "decisions", "heading": "Decisions", "body": "El viernes"},
            ],
        },
    )["item"]
    prepared = await workspace.adispatch(
        "minutes.prepare",
        {
            "meeting_id": meeting["id"],
            "note_revision": notes_v2["revision"],
            "expected_minutes_revision": workspace.require_item("minutes_approved", meeting["id"])[
                "revision"
            ],
        },
    )
    assert prepared["requires_review"] is True
    assert prepared["approved"] is False
    assert prepared["review_reason"] == "manual_edits"
    assert prepared["item"]["sections"][1]["text"] == "El lunes"

    # Candidate is persisted and recoverable via minutes.get after navigation.
    state = workspace.dispatch("minutes.get", {"meeting_id": meeting["id"]})
    pending = state["pending_candidate"]
    assert pending is not None
    assert pending["id"] == prepared["candidate"]["id"]
    diffs = {d["id"]: d for d in pending["section_diffs"]}
    assert diffs["summary"]["manually_edited"] is False
    assert diffs["summary"]["default_choice"] == "candidate"
    assert diffs["decisions"]["manually_edited"] is True
    assert diffs["decisions"]["default_choice"] == "keep"

    # Approve with default choices: accepts new summary, keeps "El lunes" in decisions.
    approved = workspace.dispatch(
        "minutes.approve",
        {
            "id": pending["id"],
            "expected_revision": pending["approved_base_revision"],
        },
    )
    merged = {s["id"]: s for s in approved["item"]["sections"]}
    assert merged["summary"]["text"] == "Summary v2"
    assert merged["decisions"]["text"] == "El lunes"
    assert merged["decisions"]["manually_edited"] is True
    assert approved["previous_version_id"] is not None

    # Undo replacement restores the pre-replace snapshot ("Summary v1" + "El lunes").
    undone = workspace.dispatch(
        "minutes.restore",
        {
            "meeting_id": meeting["id"],
            "version_id": approved["previous_version_id"],
            "expected_revision": approved["item"]["revision"],
        },
    )
    restored_by_id = {s["id"]: s for s in undone["item"]["sections"]}
    assert restored_by_id["summary"]["text"] == "Summary v1"
    assert restored_by_id["decisions"]["text"] == "El lunes"


@pytest.mark.asyncio
async def test_legacy_approved_minutes_with_all_sections_flagged_compares_against_origin(
    workspace: Workspace,
) -> None:
    meeting, notes = _meeting_with_notes(
        workspace,
        [
            {"id": "summary", "heading": "Summary", "body": "Original summary"},
            {"id": "decisions", "heading": "Decisions", "body": "El viernes"},
        ],
    )
    first = await workspace.adispatch(
        "minutes.prepare", {"meeting_id": meeting["id"], "note_revision": notes["revision"]}
    )
    # Simulate legacy minutes.edit that marked every section manually_edited=True even when unchanged.
    legacy_sections = [
        {**first["item"]["sections"][0], "manually_edited": True},
        {**first["item"]["sections"][1], "text": "El lunes", "manually_edited": True},
    ]
    legacy = workspace.put(
        "minutes_approved",
        meeting["id"],
        {**first["item"], "sections": legacy_sections, "manually_edited": True},
        expected_revision=first["item"]["revision"],
    )

    notes_v2 = workspace.dispatch(
        "notes.save",
        {
            "meeting_id": meeting["id"],
            "expected_revision": notes["revision"],
            "blocks": [
                {"id": "summary", "heading": "Summary", "body": "New summary"},
                {"id": "decisions", "heading": "Decisions", "body": "El viernes"},
            ],
        },
    )["item"]
    prepared = await workspace.adispatch(
        "minutes.prepare",
        {
            "meeting_id": meeting["id"],
            "note_revision": notes_v2["revision"],
            "expected_minutes_revision": legacy["revision"],
        },
    )
    assert prepared["requires_review"] is True
    diffs = {d["id"]: d for d in prepared["candidate"]["section_diffs"]}
    assert diffs["summary"]["manually_edited"] is False
    assert diffs["summary"]["default_choice"] == "candidate"
    assert diffs["decisions"]["manually_edited"] is True
    assert diffs["decisions"]["default_choice"] == "keep"


@pytest.mark.asyncio
async def test_in_flight_human_edit_during_generation_blocks_silent_overwrite(
    workspace: Workspace,
) -> None:
    meeting, notes = _meeting_with_notes(workspace, [])
    utt = _attach_utterance(workspace, meeting["id"], "We decided to ship on Friday.")

    class FirstInference:
        async def generate(self, task, evidence, policy, *, language, context):
            return {
                "result": {
                    "sections": [
                        {
                            "id": "summary",
                            "heading": "Summary",
                            "body": "Initial summary",
                            "provenance": "Transcript",
                            "source_refs": [
                                {
                                    "source_id": utt["id"],
                                    "revision": utt["revision"],
                                    "start_ms": 0,
                                    "end_ms": 1000,
                                }
                            ],
                        },
                        {
                            "id": "decisions",
                            "heading": "Decisions",
                            "body": "Ship on Friday",
                            "provenance": "Transcript",
                            "source_refs": [
                                {
                                    "source_id": utt["id"],
                                    "revision": utt["revision"],
                                    "start_ms": 0,
                                    "end_ms": 1000,
                                }
                            ],
                        },
                    ]
                }
            }

    workspace.inference = FirstInference()
    first = await workspace.adispatch(
        "minutes.prepare",
        {
            "meeting_id": meeting["id"],
            "note_revision": notes["revision"],
            "policy": {"model": "fake"},
        },
    )
    assert first["approved"] is True

    started = asyncio.Event()
    release = asyncio.Event()

    class SlowInference:
        async def generate(self, task, evidence, policy, *, language, context):
            started.set()
            await release.wait()
            return {
                "result": {
                    "sections": [
                        {
                            "id": "summary",
                            "heading": "Summary",
                            "body": "Regenerated summary",
                            "provenance": "Transcript",
                            "source_refs": [
                                {
                                    "source_id": utt["id"],
                                    "revision": utt["revision"],
                                    "start_ms": 0,
                                    "end_ms": 1000,
                                }
                            ],
                        },
                        {
                            "id": "decisions",
                            "heading": "Decisions",
                            "body": "Ship on Friday",
                            "provenance": "Transcript",
                            "source_refs": [
                                {
                                    "source_id": utt["id"],
                                    "revision": utt["revision"],
                                    "start_ms": 0,
                                    "end_ms": 1000,
                                }
                            ],
                        },
                    ]
                }
            }

    workspace.inference = SlowInference()
    task = asyncio.create_task(
        workspace.adispatch(
            "minutes.prepare",
            {
                "meeting_id": meeting["id"],
                "note_revision": notes["revision"],
                "policy": {"model": "fake"},
                "expected_minutes_revision": first["item"]["revision"],
            },
        )
    )
    await started.wait()

    # Human edits minutes while regeneration is in flight.
    human = workspace.dispatch(
        "minutes.edit",
        {
            "meeting_id": meeting["id"],
            "expected_revision": first["item"]["revision"],
            "sections": [
                {"id": "summary", "title": "Summary", "text": "Initial summary"},
                {"id": "decisions", "title": "Decisions", "text": "Ship on Monday"},
            ],
        },
    )
    release.set()
    prepared = await task

    assert prepared["requires_review"] is True
    assert prepared["approved"] is False
    assert prepared["review_reason"] == "in_flight_edit"
    current = workspace.get("minutes_approved", meeting["id"])
    assert current["revision"] == human["item"]["revision"]
    assert current["sections"][1]["text"] == "Ship on Monday"

    # Stale CAS on approve is rejected; fresh revision succeeds.
    with pytest.raises(AppError) as stale_err:
        workspace.dispatch(
            "minutes.approve",
            {"id": prepared["candidate"]["id"], "expected_revision": first["item"]["revision"]},
        )
    assert stale_err.value.code == "revision_conflict"

    merged = workspace.dispatch(
        "minutes.approve",
        {
            "id": prepared["candidate"]["id"],
            "expected_revision": human["item"]["revision"],
            "section_choices": {"summary": "candidate", "decisions": "keep"},
        },
    )
    assert merged["item"]["sections"][0]["text"] == "Regenerated summary"
    assert merged["item"]["sections"][1]["text"] == "Ship on Monday"


@pytest.mark.asyncio
async def test_discard_and_cas_on_restore(workspace: Workspace) -> None:
    meeting, notes = _meeting_with_notes(
        workspace, [{"id": "decisions", "heading": "Decisions", "body": "El viernes"}]
    )
    first = await workspace.adispatch(
        "minutes.prepare", {"meeting_id": meeting["id"], "note_revision": notes["revision"]}
    )
    edited = workspace.dispatch(
        "minutes.edit",
        {
            "meeting_id": meeting["id"],
            "expected_revision": first["item"]["revision"],
            "sections": [{"id": "decisions", "title": "Decisions", "text": "El lunes"}],
        },
    )
    # Generate twice before deciding. Discarding the second must not revive the first.
    await workspace.adispatch(
        "minutes.prepare", {"meeting_id": meeting["id"], "note_revision": notes["revision"]}
    )
    prepared = await workspace.adispatch(
        "minutes.prepare", {"meeting_id": meeting["id"], "note_revision": notes["revision"]}
    )
    assert prepared["requires_review"] is True

    discarded = workspace.dispatch("minutes.discard", {"id": prepared["candidate"]["id"]})
    assert discarded["item"]["state"] == "discarded"
    assert (
        workspace.dispatch("minutes.get", {"meeting_id": meeting["id"]})["pending_candidate"]
        is None
    )

    with pytest.raises(AppError) as approve_err:
        workspace.dispatch(
            "minutes.approve",
            {"id": prepared["candidate"]["id"], "expected_revision": edited["item"]["revision"]},
        )
    assert approve_err.value.code == "invalid_state"

    with pytest.raises(AppError) as restore_err:
        workspace.dispatch(
            "minutes.restore",
            {
                "meeting_id": meeting["id"],
                "version_id": edited["previous_version_id"],
                "expected_revision": first["item"]["revision"],
            },
        )
    assert restore_err.value.code == "revision_conflict"
