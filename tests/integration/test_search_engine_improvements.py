from __future__ import annotations

import asyncio
import sqlite3
import struct
from pathlib import Path
from typing import Any

import pytest
from meeting_assistant.application.retrieval import rebuild_index
from meeting_assistant.domain.errors import AppError
from meeting_assistant.domain.model import new_id
from meeting_assistant.infrastructure.sqlite.store import CURRENT_SCHEMA_VERSION
from meeting_assistant.workspace import Workspace

MIGRATIONS = Path(__file__).resolve().parents[2] / "engine" / "migrations"


def _ingest(
    workspace: Workspace,
    meeting_id: str,
    *,
    start_ms: int,
    end_ms: int,
    text: str,
    idx: int,
) -> dict[str, Any]:
    return workspace.dispatch(
        "transcript.ingest",
        {
            "meeting_id": meeting_id,
            "provider_stream_id": f"stream-{idx}",
            "provider_result_id": f"utt-{idx}",
            "start_ms": start_ms,
            "end_ms": end_ms,
            "text": text,
            "is_final": True,
        },
    )["item"]


def test_transcript_hit_resolves_exact_utterance_and_survives_other_line_edit(
    tmp_path: Path,
) -> None:
    workspace = Workspace(tmp_path / "workspace.sqlite3")
    try:
        meeting = workspace.dispatch(
            "meetings.create", {"title": "Contrato internacional", "source": "text"}
        )["item"]
        greeting = _ingest(
            workspace,
            meeting["id"],
            start_ms=0,
            end_ms=4000,
            text="Buenos días a todos en la sala.",
            idx=1,
        )
        contract = _ingest(
            workspace,
            meeting["id"],
            start_ms=90_000,
            end_ms=96_000,
            text="El contrato de Lisboa se firma el viernes.",
            idx=2,
        )

        # Verify both regular search and Quick find (limit: 8) resolve 01:30, not 00:00.
        for limit in (50, 8):
            result = asyncio.run(
                workspace.adispatch(
                    "search.query",
                    {"query": "Lisboa", "mode": "keyword", "limit": limit},
                )
            )
            assert len(result["items"]) == 1
            hit = result["items"][0]
            assert hit["type"] == "transcript"
            assert hit["utterance_id"] == contract["id"]
            assert hit["start_ms"] == 90_000
            assert hit["end_ms"] == 96_000
            assert hit["match_text"] == "Lisboa"
            assert hit["match_kind"] == "exact"
            assert "Buenos días" in hit["excerpt"]
            assert "Lisboa" in hit["excerpt"]

        # Edit another line and rebuild index; Lisboa still points to 01:30.
        workspace.dispatch(
            "transcript.edit",
            {
                "id": greeting["id"],
                "expected_revision": greeting["revision"],
                "text": "Buenos días equipo, empezamos puntuales.",
            },
        )
        rebuild_index(workspace, meeting["id"])

        after_edit = asyncio.run(
            workspace.adispatch(
                "search.query",
                {"query": "Lisboa", "mode": "keyword", "limit": 8},
            )
        )
        assert len(after_edit["items"]) == 1
        hit = after_edit["items"][0]
        assert hit["utterance_id"] == contract["id"]
        assert hit["start_ms"] == 90_000
        assert hit["match_text"] == "Lisboa"
    finally:
        workspace.close()


def test_quoted_phrases_and_match_modes(tmp_path: Path) -> None:
    workspace = Workspace(tmp_path / "workspace.sqlite3")
    try:
        m_lisboa = workspace.dispatch(
            "meetings.create", {"title": "Lisboa deal", "source": "text"}
        )["item"]
        _ingest(
            workspace,
            m_lisboa["id"],
            start_ms=1000,
            end_ms=3000,
            text="Cerramos el contrato de Lisboa esta semana.",
            idx=1,
        )
        m_madrid = workspace.dispatch(
            "meetings.create", {"title": "Madrid deal", "source": "text"}
        )["item"]
        _ingest(
            workspace,
            m_madrid["id"],
            start_ms=1000,
            end_ms=3000,
            text="Revisamos el contrato de Madrid ayer.",
            idx=2,
        )
        m_scattered = workspace.dispatch(
            "meetings.create", {"title": "Scattered terms", "source": "text"}
        )["item"]
        _ingest(
            workspace,
            m_scattered["id"],
            start_ms=1000,
            end_ms=3000,
            text="En Lisboa hablamos sobre otro contrato diferente.",
            idx=3,
        )

        # Quoted phrase excludes Madrid and scattered word order.
        quoted = asyncio.run(
            workspace.adispatch(
                "search.query",
                {"query": '"contrato de Lisboa"', "mode": "keyword"},
            )
        )
        assert [row["meeting_id"] for row in quoted["items"]] == [m_lisboa["id"]]
        assert quoted["items"][0]["match_text"] == "contrato de Lisboa"

        # match_mode='phrase' treats unquoted input as exact phrase.
        phrase = asyncio.run(
            workspace.adispatch(
                "search.query",
                {"query": "contrato de Lisboa", "mode": "keyword", "match_mode": "phrase"},
            )
        )
        assert [row["meeting_id"] for row in phrase["items"]] == [m_lisboa["id"]]

        # match_mode='all' requires all terms regardless of order.
        all_mode = asyncio.run(
            workspace.adispatch(
                "search.query",
                {"query": "contrato Lisboa", "mode": "keyword", "match_mode": "all"},
            )
        )
        assert {row["meeting_id"] for row in all_mode["items"]} == {
            m_lisboa["id"],
            m_scattered["id"],
        }

        # match_mode='any' matches any term (default compatible behavior).
        any_mode = asyncio.run(
            workspace.adispatch(
                "search.query",
                {"query": "contrato Lisboa", "mode": "keyword", "match_mode": "any"},
            )
        )
        assert {row["meeting_id"] for row in any_mode["items"]} == {
            m_lisboa["id"],
            m_madrid["id"],
            m_scattered["id"],
        }
    finally:
        workspace.close()


def test_local_sources_notes_actions_minutes_updates_and_purges(tmp_path: Path) -> None:
    workspace = Workspace(tmp_path / "workspace.sqlite3")
    try:
        meeting = workspace.dispatch(
            "meetings.create", {"title": "Product sync", "source": "text"}
        )["item"]
        _ingest(
            workspace,
            meeting["id"],
            start_ms=0,
            end_ms=2000,
            text="Spoken agenda check only.",
            idx=1,
        )

        # Note block
        note_id = new_id()
        saved_notes = workspace.dispatch(
            "notes.save",
            {
                "meeting_id": meeting["id"],
                "expected_revision": 0,
                "blocks": [
                    {"id": note_id, "heading": "Architecture", "body": "Adopt Quasar cache"}
                ],
            },
        )["item"]

        # Action item
        action = workspace.dispatch(
            "actions.create",
            {
                "meeting_id": meeting["id"],
                "description": "Ship Neptuno telemetry",
                "assignee_text": "Ana",
                "priority": "high",
                "status": "open",
            },
        )["item"]

        # Approved minutes
        prepared = asyncio.run(
            workspace.adispatch(
                "minutes.prepare",
                {
                    "meeting_id": meeting["id"],
                    "note_revision": saved_notes["revision"],
                    "deterministic": True,
                },
            )
        )["item"]
        edited_sections = [
            {
                "id": sec["id"],
                "title": sec["title"],
                "text": "Approved Orion rollout milestone." if idx == 0 else sec["text"],
            }
            for idx, sec in enumerate(prepared["sections"])
        ]
        minutes_item = workspace.dispatch(
            "minutes.edit",
            {
                "meeting_id": meeting["id"],
                "expected_revision": prepared["revision"],
                "sections": edited_sections,
            },
        )["item"]
        first_section_id = edited_sections[0]["id"]

        all_sources = ["transcript", "note", "action", "minutes"]

        # Default (omitted sources) stays transcript-only for backward compatibility.
        default_quasar = asyncio.run(
            workspace.adispatch("search.query", {"query": "Quasar", "mode": "keyword"})
        )
        assert default_quasar["items"] == []

        # Note hit
        note_res = asyncio.run(
            workspace.adispatch(
                "search.query",
                {"query": "Quasar", "mode": "keyword", "sources": all_sources},
            )
        )
        assert any(
            row["type"] == "note"
            and row["target_id"] == note_id
            and row["section_label"] == "Architecture"
            and row["match_text"] == "Quasar"
            for row in note_res["items"]
        )

        # Action hit
        action_res = asyncio.run(
            workspace.adispatch(
                "search.query",
                {"query": "Neptuno", "mode": "keyword", "sources": all_sources},
            )
        )
        assert len(action_res["items"]) == 1
        assert action_res["items"][0]["type"] == "action"
        assert action_res["items"][0]["target_id"] == action["id"]
        assert action_res["items"][0]["match_text"] == "Neptuno"

        # Approved minutes hit
        minutes_res = asyncio.run(
            workspace.adispatch(
                "search.query",
                {"query": "Orion", "mode": "keyword", "sources": all_sources},
            )
        )
        assert len(minutes_res["items"]) == 1
        assert minutes_res["items"][0]["type"] == "minutes"
        assert minutes_res["items"][0]["target_id"] == first_section_id
        assert minutes_res["items"][0]["match_text"] == "Orion"

        # Updating note, action, and minutes replaces stale index entries.
        workspace.dispatch(
            "notes.save",
            {
                "meeting_id": meeting["id"],
                "expected_revision": saved_notes["revision"],
                "blocks": [
                    {"id": note_id, "heading": "Architecture", "body": "Adopt Pulsar cache"}
                ],
            },
        )
        workspace.dispatch(
            "actions.update",
            {
                "id": action["id"],
                "expected_revision": action["revision"],
                "description": "Ship Saturno telemetry",
            },
        )
        minutes_item = workspace.dispatch("minutes.get", {"meeting_id": meeting["id"]})["item"]
        workspace.dispatch(
            "minutes.edit",
            {
                "meeting_id": meeting["id"],
                "expected_revision": minutes_item["revision"],
                "sections": [
                    {
                        "id": sec["id"],
                        "title": sec["title"],
                        "text": "Approved Vega rollout milestone." if idx == 0 else sec["text"],
                    }
                    for idx, sec in enumerate(minutes_item["sections"])
                ],
            },
        )

        assert (
            asyncio.run(
                workspace.adispatch(
                    "search.query",
                    {"query": "Quasar", "mode": "keyword", "sources": ["note"]},
                )
            )["items"]
            == []
        )
        assert (
            len(
                asyncio.run(
                    workspace.adispatch(
                        "search.query",
                        {"query": "Pulsar", "mode": "keyword", "sources": ["note"]},
                    )
                )["items"]
            )
            == 1
        )
        assert (
            asyncio.run(
                workspace.adispatch(
                    "search.query",
                    {"query": "Neptuno", "mode": "keyword", "sources": ["action"]},
                )
            )["items"]
            == []
        )
        assert (
            len(
                asyncio.run(
                    workspace.adispatch(
                        "search.query",
                        {"query": "Saturno", "mode": "keyword", "sources": ["action"]},
                    )
                )["items"]
            )
            == 1
        )
        assert (
            asyncio.run(
                workspace.adispatch(
                    "search.query",
                    {"query": "Orion", "mode": "keyword", "sources": ["minutes"]},
                )
            )["items"]
            == []
        )
        assert (
            len(
                asyncio.run(
                    workspace.adispatch(
                        "search.query",
                        {"query": "Vega", "mode": "keyword", "sources": ["minutes"]},
                    )
                )["items"]
            )
            == 1
        )

        # Deleting the meeting purges both FTS tables cleanly.
        current_meeting = workspace.require_item("meetings", meeting["id"])
        workspace.dispatch(
            "meetings.delete",
            {
                "id": meeting["id"],
                "expected_revision": current_meeting["revision"],
                "confirm": True,
            },
        )
        assert (
            workspace.connection.execute("SELECT COUNT(*) FROM search_documents").fetchone()[0] == 0
        )
        assert (
            workspace.connection.execute("SELECT COUNT(*) FROM search_doc_fts").fetchone()[0] == 0
        )
        assert workspace.connection.execute("SELECT COUNT(*) FROM search_fts").fetchone()[0] == 0
    finally:
        workspace.close()


def test_sql_cursor_pagination_is_stable_across_mixed_sources(tmp_path: Path) -> None:
    workspace = Workspace(tmp_path / "workspace.sqlite3")
    try:
        expected_ids: set[tuple[str, str]] = set()
        with workspace.transaction():
            for idx in range(25):
                meeting = workspace.dispatch(
                    "meetings.create", {"title": f"Sync {idx:02d}", "source": "text"}
                )["item"]
                utt = _ingest(
                    workspace,
                    meeting["id"],
                    start_ms=idx * 1000,
                    end_ms=idx * 1000 + 500,
                    text=f"Horizon milestone {idx} discussed.",
                    idx=idx,
                )
                expected_ids.add(("transcript", utt["id"]))
                if idx % 2 == 0:
                    note_id = new_id()
                    workspace.dispatch(
                        "notes.save",
                        {
                            "meeting_id": meeting["id"],
                            "expected_revision": 0,
                            "blocks": [
                                {"id": note_id, "heading": "Notes", "body": f"Horizon note {idx}"}
                            ],
                        },
                    )
                    expected_ids.add(("note", note_id))
                if idx % 3 == 0:
                    action = workspace.dispatch(
                        "actions.create",
                        {
                            "meeting_id": meeting["id"],
                            "description": f"Horizon task {idx}",
                            "status": "open",
                        },
                    )["item"]
                    expected_ids.add(("action", action["id"]))

        collected: list[dict[str, Any]] = []
        cursor: str | None = None
        pages = 0
        while True:
            page = asyncio.run(
                workspace.adispatch(
                    "search.query",
                    {
                        "query": "Horizon",
                        "mode": "keyword",
                        "sources": ["transcript", "note", "action", "minutes"],
                        "limit": 7,
                        **({"cursor": cursor} if cursor else {}),
                    },
                )
            )
            pages += 1
            collected.extend(page["items"])
            cursor = page["next_cursor"]
            if cursor is None:
                break

        assert pages > 1
        row_ids = [row["id"] for row in collected]
        assert len(row_ids) == len(set(row_ids))
        got_pairs = {
            (row["type"], row["utterance_id"] if row["type"] == "transcript" else row["target_id"])
            for row in collected
        }
        assert got_pairs == expected_ids

        # Cursor conflict when sources filter changes.
        first_page = asyncio.run(
            workspace.adispatch(
                "search.query",
                {
                    "query": "Horizon",
                    "mode": "keyword",
                    "sources": ["transcript", "note", "action", "minutes"],
                    "limit": 7,
                },
            )
        )
        with pytest.raises(AppError) as conflict:
            asyncio.run(
                workspace.adispatch(
                    "search.query",
                    {
                        "query": "Horizon",
                        "mode": "keyword",
                        "sources": ["transcript"],
                        "limit": 7,
                        "cursor": first_page["next_cursor"],
                    },
                )
            )
        assert conflict.value.code == "cursor_filter_conflict"
    finally:
        workspace.close()


def test_ask_and_semantic_stay_strictly_transcript_only(tmp_path: Path) -> None:
    workspace = Workspace(tmp_path / "workspace.sqlite3")
    try:
        meeting = workspace.dispatch(
            "meetings.create", {"title": "Private note test", "source": "text"}
        )["item"]
        _ingest(
            workspace,
            meeting["id"],
            start_ms=0,
            end_ms=2000,
            text="Routine status update without secrets.",
            idx=1,
        )
        workspace.dispatch(
            "notes.save",
            {
                "meeting_id": meeting["id"],
                "expected_revision": 0,
                "blocks": [
                    {"id": new_id(), "heading": "Private", "body": "OnlyInNoteToken secret"}
                ],
            },
        )
        workspace.dispatch(
            "actions.create",
            {
                "meeting_id": meeting["id"],
                "description": "OnlyInActionToken followup",
                "status": "open",
            },
        )

        # Ask must not see note-only or action-only terms even if caller passes sources.
        ask_note = asyncio.run(
            workspace.adispatch(
                "ask.query",
                {
                    "query": "OnlyInNoteToken",
                    "sources": ["transcript", "note", "action", "minutes"],
                },
            )
        )
        assert ask_note["item"]["insufficient_evidence"] == 1
        assert ask_note["citations"] == []

        # Semantic-only retrieval marks interval without fabricating exact utterance_id.
        rebuild_index(workspace, meeting["id"])
        chunk = workspace.list("search_chunks", {"meeting_id": meeting["id"]})[0]
        generation = workspace.put(
            "embedding_generations",
            new_id(),
            {
                "fingerprint": "stub-embed-v1",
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

        class StubEmbedInference:
            def embedding_descriptor(self, _policy: dict[str, Any]) -> dict[str, Any]:
                return {"fingerprint": "stub-embed-v1", "dimensions": 4}

            async def embed(self, _req: dict[str, Any], _policy: dict[str, Any]) -> dict[str, Any]:
                return {"fingerprint": "stub-embed-v1", "vectors": [[1.0, 0.0, 0.0, 0.0]]}

        workspace.inference = StubEmbedInference()  # type: ignore[assignment]
        sem = asyncio.run(
            workspace.adispatch(
                "search.query",
                {
                    "query": "OnlyInNoteToken",
                    "mode": "semantic",
                    "sources": ["transcript", "note", "action", "minutes"],
                    "embedding_policy": {"provider_id": "stub", "model": "stub"},
                },
            )
        )
        assert sem["retrieval_mode"] == "semantic"
        assert len(sem["items"]) == 1
        assert sem["items"][0]["type"] == "transcript"
        assert sem["items"][0]["match_kind"] == "semantic_interval"
        assert sem["items"][0]["utterance_id"] is None
        assert sem["items"][0]["match_text"] is None
        assert sem["items"][0]["start_ms"] == 0
        assert sem["items"][0]["end_ms"] == 2000

        hybrid = asyncio.run(
            workspace.adispatch(
                "search.query",
                {
                    "query": "status",
                    "mode": "hybrid",
                    "embedding_policy": {"provider_id": "stub", "model": "stub"},
                },
            )
        )
        assert hybrid["retrieval_mode"] == "hybrid"
        (hit,) = hybrid["items"]
        assert hit["match_text"] == "status"
        assert hit["utterance_id"] == chunk["start_utterance_id"]
        assert hit["score"] > sem["items"][0]["score"]
    finally:
        workspace.close()


def test_migration_009_creates_freshness_index_and_backfills_existing_notes(
    tmp_path: Path,
) -> None:
    path = tmp_path / "upgrade.sqlite3"
    db = sqlite3.connect(path)
    for migration in sorted(MIGRATIONS.glob("*.sql")):
        if int(migration.name.split("_")[0]) <= 8:
            db.executescript(migration.read_text(encoding="utf-8"))
    db.execute("PRAGMA foreign_keys=ON")
    db.execute(
        "INSERT INTO meetings(id,title,state,created_at,updated_at) VALUES('m1','Legacy','draft',1,1)"
    )
    db.execute(
        "INSERT INTO notes(id,meeting_id,heading,body_markdown,ordinal,provenance,created_at,updated_at)"
        " VALUES('n1','m1','Old','Pre-migration Quasar note',0,'human',1,1)"
    )
    db.commit()
    db.close()

    workspace = Workspace(path)
    try:
        assert (
            workspace.connection.execute("PRAGMA user_version").fetchone()[0]
            == CURRENT_SCHEMA_VERSION
        )
        indexes = {
            row[0]
            for row in workspace.connection.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            )
        }
        assert "search_chunks_freshness" in indexes
        res = asyncio.run(
            workspace.adispatch(
                "search.query",
                {"query": "Quasar", "mode": "keyword", "sources": ["note"]},
            )
        )
        assert len(res["items"]) == 1
        assert res["items"][0]["target_id"] == "n1"
    finally:
        workspace.close()
