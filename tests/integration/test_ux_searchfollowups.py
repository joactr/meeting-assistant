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
                    "policy": {
                        "connection": {
                            "id": "c",
                            "adapter": "openai",
                            "endpoint": "https://api.openai.com/v1",
                            "auth_scheme": "bearer",
                            "execution": "remote",
                        },
                        "profile": {"id": "p", "model": "gpt-4o-mini", "revision": "r"},
                        "data_classes": ["historical_text", "historical_excerpts"],
                    },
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


def test_ask_preview_and_review_fingerprint_binding(tmp_path: Path) -> None:
    calls: list[dict[str, Any]] = []

    class StubInference:
        async def generate(
            self,
            task: str,
            evidence: list[dict[str, Any]],
            policy: dict[str, Any],
            *,
            context: dict[str, Any] | None = None,
        ) -> dict[str, Any]:
            calls.append({"task": task, "evidence": evidence, "policy": policy, "context": context})
            source = evidence[0]
            return {
                "prompt_version": "v1",
                "result": {
                    "answer": "Launch is next Friday.",
                    "insufficient_evidence": False,
                    "citations": [{"source_id": source["source_id"]}],
                },
            }

    workspace = Workspace(tmp_path / "workspace.sqlite3")
    workspace.inference = StubInference()  # type: ignore[assignment]
    try:
        conn = workspace.put(
            "provider_connections",
            "conn-1",
            {
                "adapter_id": "openai",
                "endpoint": "https://api.openai.com/v1",
                "display_name": "OpenAI",
                "auth_kind": "bearer",
                "declared_execution": "remote",
                "destination_fingerprint": "https://api.openai.com",
            },
        )
        profile = workspace.put(
            "model_profiles",
            "prof-1",
            {
                "connection_id": conn["id"],
                "role": "llm",
                "model_id": "gpt-4o-mini",
            },
        )
        workspace.put(
            "task_policies",
            "pol-1",
            {
                "task": "ask",
                "project_id": None,
                "model_profile_id": profile["id"],
            },
        )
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

        preview = asyncio.run(workspace.adispatch("ask.preview", {"query": "launch date"}))
        assert calls == []
        assert preview["destination"] == "https://api.openai.com"
        assert preview["model"] == "gpt-4o-mini"
        assert preview["excerpt_count"] == 1
        assert preview["excerpts"][0]["source_id"] == utt["id"]
        assert preview["excerpts"][0]["text"] == "We confirmed the launch date is next Friday."
        assert preview["review_fingerprint"]

        # Editing the transcript invalidates the reviewed fingerprint before any provider call.
        workspace.dispatch(
            "transcript.edit",
            {
                "id": utt["id"],
                "text": "We confirmed the launch date is next Monday.",
                "expected_revision": utt["revision"],
            },
        )
        with pytest.raises(AppError) as changed:
            asyncio.run(
                workspace.adispatch(
                    "ask.query",
                    {
                        "query": "launch date",
                        "historical_excerpt_consent": True,
                        "review_fingerprint": preview["review_fingerprint"],
                    },
                )
            )
        assert changed.value.code == "ask_review_changed"
        assert changed.value.status == 409
        assert calls == []

        # Re-previewing picks up the edited excerpt; changing provider also invalidates.
        preview2 = asyncio.run(workspace.adispatch("ask.preview", {"query": "launch date"}))
        assert preview2["review_fingerprint"] != preview["review_fingerprint"]
        assert preview2["excerpts"][0]["text"] == "We confirmed the launch date is next Monday."

        conn2 = workspace.put(
            "provider_connections",
            "conn-2",
            {
                "adapter_id": "anthropic",
                "endpoint": "https://api.anthropic.com/v1",
                "display_name": "Anthropic",
                "auth_kind": "api_key",
                "declared_execution": "remote",
                "destination_fingerprint": "https://api.anthropic.com",
            },
        )
        profile2 = workspace.put(
            "model_profiles",
            "prof-2",
            {
                "connection_id": conn2["id"],
                "role": "llm",
                "model_id": "claude-3-5-sonnet",
            },
        )
        pol = workspace.require_item("task_policies", "pol-1")
        workspace.put(
            "task_policies",
            "pol-1",
            {"model_profile_id": profile2["id"]},
            expected_revision=pol["revision"],
        )
        with pytest.raises(AppError) as switched:
            asyncio.run(
                workspace.adispatch(
                    "ask.query",
                    {
                        "query": "launch date",
                        "historical_excerpt_consent": True,
                        "review_fingerprint": preview2["review_fingerprint"],
                    },
                )
            )
        assert switched.value.code == "ask_review_changed"
        assert calls == []

        # Confirming the fresh preview succeeds, records consent, and returns actual destination.
        preview3 = asyncio.run(workspace.adispatch("ask.preview", {"query": "launch date"}))
        assert preview3["destination"] == "https://api.anthropic.com"
        res = asyncio.run(
            workspace.adispatch(
                "ask.query",
                {
                    "query": "launch date",
                    "historical_excerpt_consent": True,
                    "review_fingerprint": preview3["review_fingerprint"],
                },
            )
        )
        assert len(calls) == 1
        assert res["item"]["destination"] == "https://api.anthropic.com"
        assert any(
            c["destination_fingerprint"] == "https://api.anthropic.com"
            and "historical_excerpts" in c["data_classes"]
            for c in workspace.list("consents")
        )
    finally:
        workspace.close()


def test_ask_preview_never_calls_remote_embeddings(tmp_path: Path) -> None:
    import struct

    from meeting_assistant.application.retrieval import rebuild_index
    from meeting_assistant.domain.model import new_id

    embed_calls: list[dict[str, Any]] = []

    class GuardedInference:
        def embedding_descriptor(self, _policy: dict[str, Any]) -> dict[str, Any]:
            return {"fingerprint": "remote-embed-v1", "dimensions": 4, "execution": "remote"}

        async def embed(self, req: dict[str, Any], policy: dict[str, Any]) -> dict[str, Any]:
            embed_calls.append({"req": req, "policy": policy})
            return {"fingerprint": "remote-embed-v1", "vectors": [[1.0, 0.0, 0.0, 0.0]]}

    workspace = Workspace(tmp_path / "workspace.sqlite3")
    workspace.inference = GuardedInference()  # type: ignore[assignment]
    try:
        conn = workspace.put(
            "provider_connections",
            "conn-remote",
            {
                "adapter_id": "openai",
                "endpoint": "https://api.openai.com/v1",
                "display_name": "OpenAI",
                "auth_kind": "bearer",
                "declared_execution": "remote",
                "destination_fingerprint": "https://api.openai.com",
            },
        )
        llm_profile = workspace.put(
            "model_profiles",
            "prof-llm",
            {"connection_id": conn["id"], "role": "llm", "model_id": "gpt-4o-mini"},
        )
        embed_profile = workspace.put(
            "model_profiles",
            "prof-embed",
            {
                "connection_id": conn["id"],
                "role": "embeddings",
                "model_id": "text-embedding-3-small",
            },
        )
        workspace.put(
            "task_policies",
            "pol-ask",
            {"task": "ask", "project_id": None, "model_profile_id": llm_profile["id"]},
        )
        workspace.put(
            "task_policies",
            "pol-embed",
            {"task": "embeddings", "project_id": None, "model_profile_id": embed_profile["id"]},
        )
        meeting = workspace.dispatch(
            "meetings.create", {"title": "Privacy Review", "source": "text"}
        )["item"]
        workspace.dispatch(
            "transcript.ingest",
            {
                "meeting_id": meeting["id"],
                "provider_stream_id": "s1",
                "provider_result_id": "u1",
                "start_ms": 1000,
                "end_ms": 4000,
                "text": "The launch deadline is Friday.",
                "is_final": True,
            },
        )
        rebuild_index(workspace, meeting["id"])
        chunk = workspace.list("search_chunks", {"meeting_id": meeting["id"]})[0]
        generation = workspace.put(
            "embedding_generations",
            new_id(),
            {
                "fingerprint": "remote-embed-v1",
                "dimensions": 4,
                "preparation_version": "1",
                "normalization": "l2",
                "state": "active",
            },
        )
        workspace.connection.execute(
            "INSERT INTO chunk_embeddings(generation_id,chunk_id,vector,content_hash) VALUES(?,?,?,?)",
            (
                generation["id"],
                chunk["id"],
                struct.pack("<4f", 1.0, 0.0, 0.0, 0.0),
                chunk["content_hash"],
            ),
        )

        local = asyncio.run(
            workspace.adispatch(
                "search.query", {"query": "launch deadline", "mode": "semantic", "local_only": True}
            )
        )
        assert local["retrieval_mode"] == "keyword"
        preview = asyncio.run(
            workspace.adispatch("ask.preview", {"query": "launch deadline", "mode": "semantic"})
        )
        assert embed_calls == []
        assert preview["retrieval_mode"] == "keyword"
        assert preview["excerpt_count"] == 1
        assert preview["fallback_reason"]
    finally:
        workspace.close()
