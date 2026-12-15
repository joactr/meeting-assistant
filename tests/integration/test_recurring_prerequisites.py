"""Regression tests for Section 2 prerequisites: briefings, calendar upcoming, manual digests."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from meeting_assistant.domain.errors import AppError
from meeting_assistant.workspace import Workspace


class FakeInference:
    """Deterministic inference stub that records calls and returns grounded briefing sections."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def generate(
        self,
        task: str,
        evidence: list[dict[str, Any]],
        policy: dict[str, Any],
        *,
        language: str = "auto",
        context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self.calls.append(
            {
                "task": task,
                "evidence": list(evidence),
                "policy": policy,
                "language": language,
                "context": context or {},
            }
        )
        refs = [{"source_id": item["source_id"], "quote": item["text"]} for item in evidence[:2]]
        kind = (context or {}).get("kind", "pre")
        agenda_texts = [
            item["text"] for item in (context or {}).get("human_agenda", []) if item.get("text")
        ]
        body = f"Briefing ({kind}): " + (
            "; ".join(agenda_texts) if agenda_texts else "from transcript"
        )
        return {
            "prompt_version": "test-briefings-v1",
            "model_fingerprint": "fake-model",
            "result": {
                "sections": [
                    {
                        "heading": "Post-meeting delta" if kind == "post" else "Pre-meeting brief",
                        "body": body,
                        "source_refs": refs,
                    }
                ],
                "warnings": [],
            },
        }


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    fixed = int(datetime(2026, 10, 22, 12, 0, tzinfo=UTC).timestamp() * 1000)
    monkeypatch.setattr("meeting_assistant.infrastructure.sqlite.store.now_ms", lambda: fixed)
    value = Workspace(tmp_path / "workspace.sqlite")
    monkeypatch.setattr(value, "now_ms", lambda: fixed)
    yield value
    value.close()


def _create_project(workspace: Workspace, name: str = "Recurring project") -> dict[str, Any]:
    return workspace.dispatch("projects.create", {"name": name})["item"]


def _create_meeting(
    workspace: Workspace,
    *,
    title: str = "Weekly sync",
    project_id: str | None = None,
    config: dict[str, Any] | None = None,
    calendar_series_id: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"title": title, "source": "text"}
    if project_id is not None:
        payload["project_id"] = project_id
    if config is not None:
        payload["config"] = config
    if calendar_series_id is not None:
        payload["calendar_series_id"] = calendar_series_id
    return workspace.dispatch("meetings.create", payload)["item"]


@pytest.mark.asyncio
async def test_post_briefing_agenda_cache_invalidation(workspace: Workspace) -> None:
    fake = FakeInference()
    workspace.inference = fake  # type: ignore[assignment]
    proj = _create_project(workspace)
    meeting = _create_meeting(
        workspace,
        title="Contract review",
        project_id=proj["id"],
        config={"human_agenda": "Saved config agenda: verify renewal dates"},
    )
    workspace.dispatch(
        "transcript.ingest",
        {
            "meeting_id": meeting["id"],
            "start_ms": 0,
            "end_ms": 2000,
            "text": "We agreed to sign the Lisbon contract on Friday.",
            "is_final": True,
        },
    )
    policy = {"model_profile_id": "test-profile"}

    # analysis.generate with kind='post' and request human_agenda
    first = await workspace.adispatch(
        "analysis.generate",
        {
            "task": "briefings",
            "meeting_id": meeting["id"],
            "project_id": proj["id"],
            "kind": "post",
            "human_agenda": "Discuss contract terms",
            "policy": policy,
        },
    )
    assert first["cached"] is False
    assert first["item"]["kind"] == "post"
    assert first["result"]["payload"]["sections"][0]["heading"] == "Post-meeting delta"
    assert len(fake.calls) == 1
    sent_agenda = [item["text"] for item in fake.calls[0]["context"]["human_agenda"]]
    assert "Saved config agenda: verify renewal dates" in sent_agenda
    assert "Discuss contract terms" in sent_agenda
    assert any(item["kind"] == "transcript" for item in fake.calls[0]["evidence"])

    # Identical evidence reuses the previous post-meeting briefing.
    cached = await workspace.adispatch(
        "analysis.generate",
        {
            "task": "briefings",
            "meeting_id": meeting["id"],
            "kind": "post",
            "human_agenda": "Discuss contract terms",
            "policy": policy,
        },
    )
    assert cached["cached"] is True
    assert cached["item"]["id"] == first["item"]["id"]
    assert len(fake.calls) == 1

    # Changing human_agenda busts cache and passes the new agenda to inference
    second = await workspace.adispatch(
        "analysis.generate",
        {
            "task": "briefings",
            "meeting_id": meeting["id"],
            "kind": "post",
            "human_agenda": "Discuss procurement budget",
            "policy": policy,
        },
    )
    assert second["cached"] is False
    assert second["item"]["id"] != first["item"]["id"]
    assert second["item"]["kind"] == "post"
    assert len(fake.calls) == 2
    sent_agenda_2 = [item["text"] for item in fake.calls[1]["context"]["human_agenda"]]
    assert "Discuss procurement budget" in sent_agenda_2
    assert "Discuss contract terms" not in sent_agenda_2

    # Notes saved via notes.save (how ResumeMeeting adds agenda items) are included and bust cache
    workspace.dispatch(
        "notes.save",
        {
            "meeting_id": meeting["id"],
            "expected_revision": 0,
            "blocks": [
                {"id": "agenda-block-1", "heading": "Agenda", "body": "- Ana reviews contract"}
            ],
        },
    )
    third = await workspace.adispatch(
        "briefings.prepare",
        {
            "meeting_id": meeting["id"],
            "kind": "pre",
            "policy": policy,
        },
    )
    assert third["cached"] is False
    assert third["item"]["kind"] == "pre"
    sent_agenda_3 = [item["text"] for item in fake.calls[2]["context"]["human_agenda"]]
    assert any("Ana reviews contract" in text for text in sent_agenda_3)
    assert "Saved config agenda: verify renewal dates" in sent_agenda_3


def test_calendar_events_upcoming_filters_past_and_cancelled_keeps_in_progress_and_series(
    workspace: Workspace,
) -> None:
    series_id = "series-weekly-sync"
    older = _create_meeting(workspace, title="Last week sync", calendar_series_id=series_id)
    newer = _create_meeting(workspace, title="Yesterday sync", calendar_series_id=series_id)

    # Past event (2000)
    past = workspace.dispatch(
        "calendar.manual.save",
        {
            "title": "Past event",
            "start": "2000-01-01T10:00:00Z",
            "end": "2000-01-01T11:00:00Z",
            "series_id": series_id,
        },
    )["item"]
    # Currently in-progress event (now is 2026-10-22T12:00:00Z)
    in_progress = workspace.dispatch(
        "calendar.manual.save",
        {
            "title": "In progress sync",
            "start": "2026-10-22T11:30:00Z",
            "end": "2026-10-22T12:30:00Z",
            "series_id": series_id,
        },
    )["item"]
    # Future event (2035)
    future = workspace.dispatch(
        "calendar.manual.save",
        {
            "title": "Future sync",
            "start": "2035-05-01T10:00:00Z",
            "end": "2035-05-01T11:00:00Z",
            "series_id": series_id,
        },
    )["item"]
    # Cancelled future event
    cancelled = workspace.dispatch(
        "calendar.manual.save",
        {
            "title": "Cancelled sync",
            "start": "2035-06-01T10:00:00Z",
            "end": "2035-06-01T11:00:00Z",
        },
    )["item"]
    workspace.put(
        "calendar_events",
        cancelled["id"],
        {**cancelled, "cancelled": True},
        expected_revision=cancelled["revision"],
    )

    upcoming = workspace.dispatch("calendar.events", {"upcoming": True})["items"]
    assert [item["id"] for item in upcoming] == [in_progress["id"], future["id"]]
    assert upcoming[0]["prior_meeting_ids"] == [newer["id"], older["id"]] or set(
        upcoming[0]["prior_meeting_ids"]
    ) == {older["id"], newer["id"]}
    assert {m["title"] for m in upcoming[0]["prior_meetings"]} == {
        "Last week sync",
        "Yesterday sync",
    }

    # Without upcoming filter, all events remain visible
    all_events = workspace.dispatch("calendar.events", {})["items"]
    assert {item["id"] for item in all_events} == {
        past["id"],
        in_progress["id"],
        future["id"],
        cancelled["id"],
    }

    # calendar.select also exposes prior_meetings
    selected = workspace.dispatch("calendar.select", {"id": future["id"]})
    assert set(selected["prior_meeting_ids"]) == {older["id"], newer["id"]}
    assert len(selected["prior_meetings"]) == 2


@pytest.mark.asyncio
async def test_manual_digest_run_persists_idempotently_without_advancing_schedule_or_sending(
    workspace: Workspace,
) -> None:
    proj = _create_project(workspace)
    meeting = _create_meeting(workspace, title="Sprint review", project_id=proj["id"])
    action = workspace.dispatch(
        "actions.create", {"meeting_id": meeting["id"], "description": "Review the contract"}
    )["item"]

    # Works even when no schedule exists / schedule is disabled
    first = await workspace.adispatch(
        "digest.run",
        {"project_id": proj["id"], "manual": True, "idempotency_key": "manual-key-1"},
    )
    run_1 = first["item"]
    assert run_1["state"] == "generated"
    assert run_1["manual"] is True
    assert run_1["preview"] is False
    assert "Review the contract" in run_1["content"]["markdown"]
    await workspace.connected.digest.tick()
    assert not workspace.require_item("digest_runs", run_1["id"])["stale"]
    workspace.dispatch(
        "actions.update",
        {"id": action["id"], "expected_revision": action["revision"], "status": "done"},
    )
    await workspace.connected.digest.tick()
    assert workspace.require_item("digest_runs", run_1["id"])["stale"]

    # Same idempotency_key is idempotent (no duplicate run)
    replay = await workspace.adispatch(
        "digest.run",
        {"project_id": proj["id"], "manual": True, "idempotency_key": "manual-key-1"},
    )
    assert replay["item"]["id"] == run_1["id"]
    assert len(workspace.list("digest_runs", {"project_id": proj["id"]})) == 1

    # Distinct idempotency_key at the same timestamp persists a distinct manual run
    second = await workspace.adispatch(
        "digest.run",
        {"project_id": proj["id"], "manual": True, "idempotency_key": "manual-key-2"},
    )
    run_2 = second["item"]
    assert run_2["id"] != run_1["id"]
    assert run_2["state"] == "generated"
    assert run_2["manual"] is True
    assert len(workspace.list("digest_runs", {"project_id": proj["id"]})) == 2

    # Persisted to inbox & history, no deliveries automatically sent
    assert len(workspace.dispatch("digest.inbox", {"project_id": proj["id"]})["items"]) == 2
    assert len(workspace.dispatch("digest.history", {"project_id": proj["id"]})["items"]) == 2
    assert workspace.list("delivery_operations") == []

    # Enable schedule before its boundary: manual run still succeeds and does not advance boundary
    saved = workspace.dispatch(
        "digest.schedule.save",
        {
            "project_id": proj["id"],
            "enabled": True,
            "weekday": 4,
            "time": "16:00",
            "timezone": "UTC",
            "expected_revision": workspace.get("digest_schedules", proj["id"])["revision"],
        },
    )["item"]
    before_next = saved["next_boundary"]
    before_last = saved.get("last_success_boundary")

    third = await workspace.adispatch(
        "digest.run",
        {"project_id": proj["id"], "manual": True, "idempotency_key": "manual-key-3"},
    )
    assert third["item"]["state"] == "generated"
    after = workspace.get("digest_schedules", proj["id"])
    assert after is not None
    assert after["next_boundary"] == before_next
    assert after.get("last_success_boundary") == before_last

    # Scheduled run (manual=False) still respects schedule_not_due
    with pytest.raises(AppError) as error:
        await workspace.adispatch("digest.run", {"project_id": proj["id"]})
    assert error.value.code == "schedule_not_due"
