from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from meeting_assistant.domain.errors import AppError
from meeting_assistant.workspace import Workspace


def test_search_cursor_pagination_reaches_beyond_50_results(tmp_path: Path) -> None:
    workspace = Workspace(tmp_path / "workspace.sqlite3")
    try:
        # Create 65 meetings each with a distinct matching chunk so total results exceed 50.
        meeting_ids: list[str] = []
        with workspace.transaction():
            for index in range(65):
                meeting = workspace.dispatch(
                    "meetings.create",
                    {"title": f"Quarterly sync {index:02d}", "source": "text"},
                )["item"]
                meeting_ids.append(meeting["id"])
                workspace.dispatch(
                    "transcript.ingest",
                    {
                        "meeting_id": meeting["id"],
                        "provider_stream_id": f"stream-{index}",
                        "provider_result_id": f"utt-{index}",
                        "start_ms": index * 1000,
                        "end_ms": index * 1000 + 900,
                        "text": f"Roadmap milestone {index} reviewed on schedule.",
                        "is_final": True,
                    },
                )

        page1 = asyncio.run(
            workspace.adispatch(
                "search.query", {"query": "Roadmap", "mode": "keyword", "limit": 50}
            )
        )
        assert len(page1["items"]) == 50
        assert page1["next_cursor"] is not None

        page2 = asyncio.run(
            workspace.adispatch(
                "search.query",
                {
                    "query": "Roadmap",
                    "mode": "keyword",
                    "limit": 50,
                    "cursor": page1["next_cursor"],
                },
            )
        )
        assert len(page2["items"]) == 15
        assert page2["next_cursor"] is None

        seen_meetings = [row["meeting_id"] for row in page1["items"] + page2["items"]]
        assert len(seen_meetings) == 65
        assert set(seen_meetings) == set(meeting_ids)

        # Cursor bound to a different filter must raise cursor_filter_conflict.
        with pytest.raises(AppError) as conflict:
            asyncio.run(
                workspace.adispatch(
                    "search.query",
                    {
                        "query": "Roadmap",
                        "mode": "keyword",
                        "limit": 50,
                        "cursor": page1["next_cursor"],
                        "meeting_ids": [meeting_ids[0]],
                    },
                )
            )
        assert conflict.value.code == "cursor_filter_conflict"
    finally:
        workspace.close()


def test_followups_assignee_case_insensitive_and_dismissed_state(tmp_path: Path) -> None:
    workspace = Workspace(tmp_path / "workspace.sqlite3")
    try:
        meeting = workspace.dispatch(
            "meetings.create", {"title": "Design review", "source": "text"}
        )["item"]
        open_action = workspace.dispatch(
            "actions.create",
            {
                "meeting_id": meeting["id"],
                "description": "Share updated mockups",
                "assignee_text": "Alice Morgan",
                "priority": "high",
                "status": "open",
            },
        )["item"]
        dismissed_action = workspace.dispatch(
            "actions.create",
            {
                "meeting_id": meeting["id"],
                "description": "Archive legacy prototype",
                "assignee_text": "Bob Chen",
                "priority": "low",
                "status": "dismissed",
            },
        )["item"]

        # Case-insensitive substring match for assignee.
        by_assignee = workspace.dispatch("followups.list", {"status": "open", "assignee": "alice"})
        assert [row["id"] for row in by_assignee["items"]] == [open_action["id"]]

        # Explicit dismissed status returns dismissed follow-ups.
        dismissed = workspace.dispatch("followups.list", {"status": "dismissed"})
        assert [row["id"] for row in dismissed["items"]] == [dismissed_action["id"]]

        # Default "All" (no status) still hides dismissed items.
        all_active = workspace.dispatch("followups.list", {})
        assert [row["id"] for row in all_active["items"]] == [open_action["id"]]
    finally:
        workspace.close()


def test_ask_citations_include_meeting_title(tmp_path: Path) -> None:
    class StubInference:
        async def generate(
            self,
            task: str,
            evidence: list[dict[str, Any]],
            policy: dict[str, Any],
            context: dict[str, Any] | None = None,
        ) -> dict[str, Any]:
            assert task == "ask"
            src = evidence[0]
            assert src["meeting_title"] == "Launch readiness review"
            return {
                "result": {
                    "answer": "The launch date is next Friday.",
                    "insufficient_evidence": False,
                    "citations": [
                        {
                            "source_id": src["source_id"],
                            "revision": src["revision"],
                            "start_ms": src["start_ms"],
                            "end_ms": src["end_ms"],
                            "quote": "launch date is next Friday",
                        }
                    ],
                },
                "prompt_version": "test-v1",
            }

    workspace = Workspace(tmp_path / "workspace.sqlite3")
    workspace.inference = StubInference()  # type: ignore[assignment]
    try:
        meeting = workspace.dispatch(
            "meetings.create", {"title": "Launch readiness review", "source": "text"}
        )["item"]
        utt = workspace.dispatch(
            "transcript.ingest",
            {
                "meeting_id": meeting["id"],
                "provider_stream_id": "s1",
                "provider_result_id": "u1",
                "start_ms": 12000,
                "end_ms": 15000,
                "text": "We confirmed the launch date is next Friday.",
                "is_final": True,
            },
        )["item"]
        result = asyncio.run(
            workspace.adispatch(
                "ask.query",
                {
                    "query": "launch date",
                    "policy": {"provider_id": "stub", "model": "stub"},
                },
            )
        )
        assert len(result["citations"]) == 1
        citation = result["citations"][0]
        assert citation["meeting_id"] == meeting["id"]
        assert citation["source_utterance_id"] == utt["id"]
        assert citation["meeting_title"] == "Launch readiness review"
    finally:
        workspace.close()
