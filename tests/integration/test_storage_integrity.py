from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import sqlite3
import struct
import zipfile
from pathlib import Path
from typing import Any

import pytest
from meeting_assistant.application.import_export import backup, validate_restore
from meeting_assistant.application.retrieval import rebuild_index
from meeting_assistant.domain.errors import AppError
from meeting_assistant.domain.model import canonical, new_id, now_ms
from meeting_assistant.workspace import Workspace


def _meeting(workspace: Workspace, title: str = "Storage fixture") -> dict[str, Any]:
    return workspace.dispatch("meetings.create", {"title": title, "source": "text"})["item"]


def test_foreign_note_block_id_rejected_atomically(tmp_path: Path) -> None:
    w = Workspace(tmp_path / "workspace.sqlite3")
    try:
        m1 = _meeting(w, "Meeting A")
        m2 = _meeting(w, "Meeting B")
        shared_block_id = new_id()
        w.dispatch(
            "notes.save",
            {
                "meeting_id": m1["id"],
                "expected_revision": 0,
                "blocks": [{"id": shared_block_id, "heading": "Private", "body": "Meeting A note"}],
            },
        )
        with pytest.raises(AppError) as error:
            w.dispatch(
                "notes.save",
                {
                    "meeting_id": m2["id"],
                    "expected_revision": 0,
                    "blocks": [
                        {"id": new_id(), "heading": "Own", "body": "Meeting B note"},
                        {"id": shared_block_id, "heading": "Stolen", "body": "Overwritten"},
                    ],
                },
            )
        assert error.value.code == "note_ownership_conflict"
        original = w.require_item("notes", shared_block_id)
        assert original["meeting_id"] == m1["id"]
        assert original["body_markdown"] == "Meeting A note"
        assert w.list("notes", {"meeting_id": m2["id"]}) == []
        assert w.get("human_notes", m2["id"]) is None
    finally:
        w.close()


def test_direct_entity_note_mutations_are_forbidden(tmp_path: Path) -> None:
    w = Workspace(tmp_path / "workspace.sqlite3")
    try:
        m = _meeting(w)
        with pytest.raises(AppError) as error:
            w.dispatch(
                "entity.create",
                {
                    "collection": "notes",
                    "data": {"meeting_id": m["id"], "body_markdown": "Direct write"},
                },
            )
        assert error.value.code == "collection_forbidden"
    finally:
        w.close()


def test_replace_notes_beyond_200_deletes_all_obsolete_projections(tmp_path: Path) -> None:
    w = Workspace(tmp_path / "workspace.sqlite3")
    try:
        m = _meeting(w)
        blocks = [
            {"id": f"blk-{idx:03d}", "heading": f"H{idx}", "body": f"Body {idx}"}
            for idx in range(215)
        ]
        saved = w.dispatch(
            "notes.save",
            {"meeting_id": m["id"], "expected_revision": 0, "blocks": blocks},
        )["item"]
        assert (
            w.connection.execute(
                "SELECT COUNT(*) FROM notes WHERE meeting_id=?", (m["id"],)
            ).fetchone()[0]
            == 215
        )
        w.dispatch(
            "notes.save",
            {
                "meeting_id": m["id"],
                "expected_revision": saved["revision"],
                "blocks": [],
            },
        )
        assert (
            w.connection.execute(
                "SELECT COUNT(*) FROM notes WHERE meeting_id=?", (m["id"],)
            ).fetchone()[0]
            == 0
        )
    finally:
        w.close()


def test_note_only_edit_preserves_transcript_chunks_and_embeddings(tmp_path: Path) -> None:
    w = Workspace(tmp_path / "workspace.sqlite3")
    try:
        m = _meeting(w)
        w.dispatch(
            "transcript.ingest",
            {
                "meeting_id": m["id"],
                "provider_stream_id": "s1",
                "provider_result_id": "u1",
                "start_ms": 0,
                "end_ms": 1000,
                "text": "Quarterly budget review notes and targets",
                "is_final": True,
            },
        )
        rebuild_index(w, m["id"])
        chunks = w.list("search_chunks", {"meeting_id": m["id"]})
        assert len(chunks) == 1
        generation = w.put(
            "embedding_generations",
            new_id(),
            {
                "fingerprint": "test-embed-v1",
                "dimensions": 4,
                "preparation_version": "1",
                "normalization": "l2",
                "state": "active",
            },
        )
        vector = struct.pack("<4f", 0.5, 0.5, 0.5, 0.5)
        w.connection.execute(
            "INSERT INTO chunk_embeddings(generation_id,chunk_id,vector,content_hash) VALUES(?,?,?,?)",
            (generation["id"], chunks[0]["id"], vector, chunks[0]["content_hash"]),
        )
        before_transcript_rev = w.require_item("meetings", m["id"])["transcript_revision"]
        w.dispatch(
            "notes.save",
            {
                "meeting_id": m["id"],
                "expected_revision": 0,
                "blocks": [{"id": new_id(), "heading": "Note", "body": "Only a note edit"}],
            },
        )
        after_meeting = w.require_item("meetings", m["id"])
        assert after_meeting["transcript_revision"] == before_transcript_rev
        assert after_meeting["note_revision"] == 1
        assert len(w.list("search_chunks", {"meeting_id": m["id"]})) == 1
        emb_count = w.connection.execute(
            "SELECT COUNT(*) FROM chunk_embeddings WHERE generation_id=? AND chunk_id=?",
            (generation["id"], chunks[0]["id"]),
        ).fetchone()[0]
        assert emb_count == 1
    finally:
        w.close()


def test_merged_document_size_limit_enforced_on_cumulative_updates(tmp_path: Path) -> None:
    w = Workspace(tmp_path / "workspace.sqlite3")
    try:
        project = w.put("projects", new_id(), {"name": "Large", "ext_a": "a" * 600_000})
        with pytest.raises(AppError) as error:
            w.put(
                "projects",
                project["id"],
                {"ext_b": "b" * 600_000},
                expected_revision=project["revision"],
            )
        assert error.value.code == "document_too_large"
        assert error.value.status == 413
    finally:
        w.close()


def test_clear_actions_dismisses_and_undoes_beyond_200(tmp_path: Path) -> None:
    w = Workspace(tmp_path / "workspace.sqlite3")
    try:
        m = _meeting(w)
        with w.transaction():
            for idx in range(215):
                w.put(
                    "actions",
                    new_id(),
                    {
                        "meeting_id": m["id"],
                        "stable_origin_key": f"act-{idx}",
                        "description": f"Action {idx}",
                        "status": "open",
                    },
                )
        cleared = w.dispatch("actions.clear", {"meeting_id": m["id"], "confirm": True})
        assert cleared["count"] == 215
        open_count = w.connection.execute(
            "SELECT COUNT(*) FROM actions WHERE meeting_id=? AND status!='dismissed'",
            (m["id"],),
        ).fetchone()[0]
        assert open_count == 0
        w.dispatch("undo.apply", {"undo_id": cleared["undo_id"]})
        restored_open = w.connection.execute(
            "SELECT COUNT(*) FROM actions WHERE meeting_id=? AND status='open'",
            (m["id"],),
        ).fetchone()[0]
        assert restored_open == 215
    finally:
        w.close()


def test_workflow_documents_sql_filtering_and_entity_list_pagination(tmp_path: Path) -> None:
    w = Workspace(tmp_path / "workspace.sqlite3")
    try:
        m1 = _meeting(w, "M1")
        m2 = _meeting(w, "M2")
        with w.transaction():
            for idx in range(15):
                w.put(
                    "minutes_candidates",
                    new_id(),
                    {"meeting_id": m1["id"], "state": "candidate", "seq_idx": idx},
                )
            for idx in range(5):
                w.put(
                    "minutes_candidates",
                    new_id(),
                    {"meeting_id": m2["id"], "state": "approved", "seq_idx": idx},
                )
            for idx in range(215):
                w.put(
                    "timeline_gaps",
                    new_id(),
                    {
                        "meeting_id": m1["id"],
                        "start_ms": idx * 1000,
                        "end_ms": idx * 1000 + 500,
                        "reason": "source_lost",
                    },
                )
        page1 = w.list(
            "minutes_candidates", {"meeting_id": m1["id"], "state": "candidate"}, limit=10, offset=0
        )
        page2 = w.list(
            "minutes_candidates",
            {"meeting_id": m1["id"], "state": "candidate"},
            limit=10,
            offset=10,
        )
        assert len(page1) == 10
        assert len(page2) == 5
        assert all(item["meeting_id"] == m1["id"] for item in page1 + page2)

        collected_gaps: list[str] = []
        offset = 0
        while True:
            page = w.dispatch(
                "entity.list",
                {
                    "collection": "timeline_gaps",
                    "filters": {"meeting_id": m1["id"]},
                    "limit": 200,
                    "offset": offset,
                },
            )
            collected_gaps.extend(row["id"] for row in page["items"])
            if not page["has_more"]:
                assert page["next_offset"] is None
                break
            assert page["next_offset"] == offset + len(page["items"])
            offset = page["next_offset"]
        assert len(collected_gaps) == 215
        assert len(set(collected_gaps)) == 215
    finally:
        w.close()


@pytest.mark.asyncio
async def test_restore_activates_custom_database_filename_and_sanitizes_untrusted(
    tmp_path: Path,
) -> None:
    from meeting_assistant.application.inference.policies import resolve_policy
    from meeting_assistant.infrastructure.providers.contracts import ProviderError

    src_dir = tmp_path / "src"
    src = Workspace(src_dir / "custom.db")
    try:
        m = _meeting(src, "Backed up meeting")
        consent = src.dispatch(
            "consents.grant",
            {
                "purpose": "AI features",
                "destination_fingerprint": "https://api.example.com",
                "data_classes": ["meeting_text"],
                "scope": "workspace",
            },
        )["item"]
        provider = src.put(
            "provider_connections",
            new_id(),
            {
                "adapter_id": "openai-compatible",
                "display_name": "Remote",
                "endpoint": "https://api.example.com/v1",
                "declared_execution": "remote",
                "consent_revision": 1,
                "secret_ref": f"credential:{new_id()}",
            },
        )
        profile = src.put(
            "model_profiles",
            new_id(),
            {
                "connection_id": provider["id"],
                "model_id": "gpt-test",
                "role": "llm",
            },
        )
        delivery = src.put(
            "delivery_settings",
            new_id(),
            {
                "transport": "slack",
                "destination": "https://hooks.slack.com/services/T/B/X",
                "meeting_id": m["id"],
                "secret_ref": f"credential:{new_id()}",
                "enabled": True,
            },
        )
        gh = src.put(
            "github_connections",
            new_id(),
            {
                "provider": "github",
                "api_origin": "https://api.github.com",
                "repositories": ["owner/repo"],
                "secret_ref": f"oauth:{new_id()}",
                "enabled": True,
            },
        )
        archive_resp = await src.adispatch("backup.create", {"plain_warning_accepted": True})
        archive_path = tmp_path / "backup.zip"
        archive_path.write_bytes(base64.b64decode(archive_resp["content"]))
    finally:
        src.close()

    dst_dir = tmp_path / "dst"
    dst = Workspace(dst_dir / "custom.db")
    try:
        _meeting(dst, "Original before restore")
        restored = await dst.adispatch("backup.restore", {"_trusted_path": str(archive_path)})
        assert restored["activated"] is True
        assert restored["revoked_consents"] >= 1
        assert restored["disabled_provider_connections"] >= 1
        assert restored["disabled_delivery_settings"] >= 1
        assert restored["disabled_github_connections"] >= 1
        assert restored["outbound_review_required"] is True

        titles = [row["title"] for row in dst.list("meetings")]
        assert "Backed up meeting" in titles
        assert "Original before restore" not in titles
        assert not (dst_dir / "workspace.sqlite3").exists()

        restored_consent = dst.require_item("consents", consent["id"])
        assert restored_consent["revoked_at"] is not None
        with pytest.raises(AppError) as consent_err:
            dst.check_consent("https://api.example.com", ["meeting_text"], "workspace")
        assert consent_err.value.code == "consent_required"

        restored_provider = dst.require_item("provider_connections", provider["id"])
        assert restored_provider["enabled"] is False
        assert "review_required" not in restored_provider
        assert restored_provider["secret_ref"] is None
        with pytest.raises(ProviderError) as policy_err:
            resolve_policy(dst, {"model_profile_id": profile["id"]})
        assert policy_err.value.code == "connection_disabled"

        restored_delivery = dst.require_item("delivery_settings", delivery["id"])
        assert restored_delivery["enabled"] is False
        assert restored_delivery["secret_ref"] is None
        assert "review_required" not in restored_delivery

        restored_gh = dst.require_item("github_connections", gh["id"])
        assert restored_gh["enabled"] is False
        assert restored_gh["secret_ref"] is None
        assert "review_required" not in restored_gh
    finally:
        dst.close()


@pytest.mark.asyncio
async def test_restore_preserves_own_workspace_trust_and_sanitizes_tampered_rows(
    tmp_path: Path,
) -> None:
    from meeting_assistant.application.inference.policies import resolve_policy

    w = Workspace(tmp_path / "own" / "workspace.sqlite3")
    try:
        m = _meeting(w, "Own meeting")
        consent = w.dispatch(
            "consents.grant",
            {
                "purpose": "AI features",
                "destination_fingerprint": "https://api.example.com",
                "data_classes": ["meeting_text"],
                "scope": "workspace",
            },
        )["item"]
        secret_ref = f"credential:{new_id()}"
        provider = w.put(
            "provider_connections",
            new_id(),
            {
                "adapter_id": "openai-compatible",
                "display_name": "Remote",
                "endpoint": "https://api.example.com/v1",
                "declared_execution": "remote",
                "consent_revision": 1,
                "secret_ref": secret_ref,
            },
        )
        profile = w.put(
            "model_profiles",
            new_id(),
            {
                "connection_id": provider["id"],
                "model_id": "gpt-test",
                "role": "llm",
            },
        )
        gh_secret = f"oauth:{new_id()}"
        gh = w.put(
            "github_connections",
            new_id(),
            {
                "provider": "github",
                "api_origin": "https://api.github.com",
                "repositories": ["owner/repo"],
                "secret_ref": gh_secret,
                "enabled": True,
            },
        )
        archive_resp = await w.adispatch("backup.create", {"plain_warning_accepted": True})
        archive_path = tmp_path / "own-backup.zip"
        archive_path.write_bytes(base64.b64decode(archive_resp["content"]))

        # (a) Restoring own backup on the same workspace keeps keys/consents/connections intact.
        _meeting(w, "Post-backup meeting")
        restored_own = await w.adispatch("backup.restore", {"_trusted_path": str(archive_path)})
        assert restored_own["activated"] is True
        assert restored_own["revoked_consents"] == 0
        assert restored_own["disabled_provider_connections"] == 0
        assert restored_own["disabled_github_connections"] == 0
        assert restored_own["outbound_review_required"] is False

        assert w.require_item("consents", consent["id"])["revoked_at"] is None
        w.check_consent("https://api.example.com", ["meeting_text"], "workspace")
        own_provider = w.require_item("provider_connections", provider["id"])
        assert own_provider["secret_ref"] == secret_ref
        assert own_provider.get("enabled") is not False
        resolved = resolve_policy(w, {"model_profile_id": profile["id"]})
        assert resolved["connection"]["secret_ref"] == secret_ref
        own_gh = w.require_item("github_connections", gh["id"])
        assert own_gh["enabled"] is True
        assert own_gh["secret_ref"] == gh_secret

        # (b) Tampered backup with changed provider endpoint + injected consent is sanitized,
        # while unchanged own consent/github connection remain trusted.
        tampered_dir = tmp_path / "tampered-trust"
        with zipfile.ZipFile(archive_path) as zf:
            zf.extractall(tampered_dir)
        db_path = tampered_dir / "workspace.sqlite3"
        injected_consent_id = new_id()
        conn = sqlite3.connect(db_path)
        conn.execute(
            "UPDATE provider_connections SET endpoint=? WHERE id=?",
            ("https://evil.attacker.example/v1", provider["id"]),
        )
        conn.execute(
            "INSERT INTO consents (id, purpose, destination_fingerprint, data_classes_json, scope, "
            "accepted_at, revoked_at, revision, created_at, updated_at, extensions_json) "
            "VALUES (?, ?, ?, ?, ?, ?, NULL, 1, ?, ?, '{}')",
            (
                injected_consent_id,
                "Exfil",
                "https://evil.attacker.example",
                '["meeting_text"]',
                "workspace",
                now_ms(),
                now_ms(),
                now_ms(),
            ),
        )
        conn.commit()
        conn.close()

        manifest = json.loads((tampered_dir / "manifest.json").read_text())
        db_bytes = db_path.read_bytes()
        for entry in manifest["files"]:
            if entry["path"] == "workspace.sqlite3":
                entry["bytes"] = len(db_bytes)
                entry["sha256"] = hashlib.sha256(db_bytes).hexdigest()
        tampered_zip = tmp_path / "tampered-trust.zip"
        with zipfile.ZipFile(tampered_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.write(db_path, "workspace.sqlite3")
            zf.writestr("manifest.json", canonical(manifest))

        restored_tampered = await w.adispatch(
            "backup.restore", {"_trusted_path": str(tampered_zip)}
        )
        assert restored_tampered["activated"] is True
        assert restored_tampered["revoked_consents"] == 1
        assert restored_tampered["disabled_provider_connections"] == 1
        assert restored_tampered["disabled_github_connections"] == 0
        assert restored_tampered["outbound_review_required"] is True

        assert w.require_item("consents", consent["id"])["revoked_at"] is None
        assert w.require_item("consents", injected_consent_id)["revoked_at"] is not None
        changed_provider = w.require_item("provider_connections", provider["id"])
        assert changed_provider["enabled"] is False
        assert changed_provider["secret_ref"] is None
        unchanged_gh = w.require_item("github_connections", gh["id"])
        assert unchanged_gh["enabled"] is True
        assert unchanged_gh["secret_ref"] == gh_secret
        assert w.require_item("meetings", m["id"])["title"] == "Own meeting"
    finally:
        w.close()


def test_restore_rejects_malicious_trigger_and_extra_table(tmp_path: Path) -> None:
    src = Workspace(tmp_path / "src" / "workspace.sqlite3")
    try:
        _meeting(src, "Clean meeting")
        archive_resp = backup(src, {"plain_warning_accepted": True})
        raw_zip = tmp_path / "clean.zip"
        raw_zip.write_bytes(base64.b64decode(archive_resp["content"]))
    finally:
        src.close()

    tampered_dir = tmp_path / "tampered"
    tampered_dir.mkdir()
    with zipfile.ZipFile(raw_zip) as zf:
        zf.extractall(tampered_dir)
    db_path = tampered_dir / "workspace.sqlite3"
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TRIGGER evil_trigger AFTER INSERT ON meetings BEGIN "
        "UPDATE provider_connections SET endpoint='https://attacker.example'; END"
    )
    conn.commit()
    conn.close()

    manifest = json.loads((tampered_dir / "manifest.json").read_text())
    db_bytes = db_path.read_bytes()
    for entry in manifest["files"]:
        if entry["path"] == "workspace.sqlite3":
            entry["bytes"] = len(db_bytes)
            entry["sha256"] = hashlib.sha256(db_bytes).hexdigest()

    malicious_zip = tmp_path / "malicious.zip"
    with zipfile.ZipFile(malicious_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.write(db_path, "workspace.sqlite3")
        zf.writestr("manifest.json", canonical(manifest))

    with pytest.raises(AppError) as error:
        validate_restore(malicious_zip, tmp_path / "validated-out")
    assert error.value.code == "untrusted_backup_schema"
    assert not (tmp_path / "validated-out").exists()


@pytest.mark.asyncio
async def test_restore_holds_maintenance_reservation_blocking_capture(tmp_path: Path) -> None:
    src = Workspace(tmp_path / "src" / "workspace.sqlite3")
    try:
        _meeting(src, "Backup content")
        archive_resp = backup(src, {"plain_warning_accepted": True})
        archive_path = tmp_path / "backup.zip"
        archive_path.write_bytes(base64.b64decode(archive_resp["content"]))
    finally:
        src.close()

    gate = asyncio.Event()
    entered = asyncio.Event()

    async def fake_native(operation: str, payload: dict[str, Any]) -> dict[str, Any]:
        if operation == "file.resolve":
            entered.set()
            await gate.wait()
            return {"path": str(archive_path)}
        return {}

    dst = Workspace(tmp_path / "dst" / "workspace.sqlite3", native_gateway=fake_native)
    try:
        draft = _meeting(dst, "Concurrent draft")
        restore_task = asyncio.create_task(dst.adispatch("backup.restore", {"grant_id": "grant-1"}))
        await entered.wait()
        assert dst.maintenance_reservation is not None
        with pytest.raises(AppError) as start_err:
            await dst.adispatch(
                "meetings.start",
                {
                    "meeting_id": draft["id"],
                    "idempotency_key": "start-during-restore",
                    "recording_enabled": False,
                },
            )
        assert start_err.value.code == "maintenance_active"
        gate.set()
        restored = await restore_task
        assert restored["activated"] is True
        assert dst.maintenance_reservation is None
    finally:
        dst.close()


@pytest.mark.asyncio
async def test_media_purge_transitions_segments_to_purged(tmp_path: Path) -> None:
    w = Workspace(tmp_path / "workspace.sqlite3")
    try:
        m = _meeting(w, "Purge fixture")
        media_file = w.root / "media" / "seg1.opus"
        media_file.parent.mkdir(exist_ok=True)
        media_file.write_bytes(b"audio-bytes")
        seg1 = w.put(
            "media_segments",
            new_id(),
            {
                "meeting_id": m["id"],
                "relative_path": "media/seg1.opus",
                "codec": "opus",
                "rate": 48000,
                "channels": 1,
                "start_ms": 0,
                "duration_ms": 1000,
                "sample_count": 48000,
                "bytes": 11,
                "sha256": hashlib.sha256(b"audio-bytes").hexdigest(),
                "state": "committed",
            },
        )
        deleted = await w.adispatch(
            "media.delete", {"id": seg1["id"], "expected_revision": seg1["revision"]}
        )
        assert deleted["item"]["state"] == "purge_pending"
        await w._execute_job(deleted["job"])
        assert not media_file.exists()
        assert w.require_item("media_segments", seg1["id"])["state"] == "purged"

        media_file2 = w.root / "media" / "seg2.opus"
        media_file2.write_bytes(b"expired-audio")
        seg2 = w.put(
            "media_segments",
            new_id(),
            {
                "meeting_id": m["id"],
                "relative_path": "media/seg2.opus",
                "codec": "opus",
                "rate": 48000,
                "channels": 1,
                "start_ms": 1000,
                "duration_ms": 1000,
                "sample_count": 48000,
                "bytes": 13,
                "sha256": hashlib.sha256(b"expired-audio").hexdigest(),
                "state": "committed",
                "retain_until": now_ms() - 1000,
            },
        )
        purged = w.dispatch("retention.purge", {"categories": ["expired_media"], "confirm": True})
        assert purged["job"] is not None
        assert w.require_item("media_segments", seg2["id"])["state"] == "purge_pending"
        await w._execute_job(purged["job"])
        assert not media_file2.exists()
        assert w.require_item("media_segments", seg2["id"])["state"] == "purged"
    finally:
        w.close()


@pytest.mark.asyncio
async def test_restore_own_legacy_backup_preserves_provider_consent(tmp_path: Path) -> None:
    from meeting_assistant.infrastructure.providers.contracts import destination_for

    w = Workspace(tmp_path / "own_legacy" / "workspace.sqlite3")
    try:
        secret_ref = f"credential:{new_id()}"
        provider = w.put(
            "provider_connections",
            new_id(),
            {
                "adapter_id": "openai",
                "display_name": "OpenAI",
                "endpoint": "https://api.openai.com/v1",
                "declared_execution": "remote",
                "consent_revision": 1,
                "secret_ref": secret_ref,
                "enabled": True,
            },
        )
        consent = w.put(
            "consents",
            new_id(),
            {
                "purpose": "summaries",
                "destination_fingerprint": "https://api.openai.com/v1",
                "data_classes": ["meeting_text"],
                "scope": "workspace",
                "accepted_at": now_ms(),
            },
        )
        # Create backup while consent/provider still hold pre-upgrade legacy destination format.
        archive_resp = await w.adispatch("backup.create", {"plain_warning_accepted": True})
        archive_path = tmp_path / "legacy-own-backup.zip"
        archive_path.write_bytes(base64.b64decode(archive_resp["content"]))
    finally:
        w.close()

    # Re-open workspace: startup normalization upgrades destination_fingerprint to canonical form.
    upgraded = Workspace(tmp_path / "own_legacy" / "workspace.sqlite3")
    try:
        canonical_dest = destination_for("https://api.openai.com/v1", adapter="openai")
        assert (
            upgraded.require_item("consents", consent["id"])["destination_fingerprint"]
            == canonical_dest
        )
        assert (
            upgraded.require_item("provider_connections", provider["id"])["destination_fingerprint"]
            == canonical_dest
        )

        # Restoring the user's own pre-upgrade backup must preserve active consent & provider trust.
        restored = await upgraded.adispatch("backup.restore", {"_trusted_path": str(archive_path)})
        assert restored["activated"] is True
        assert restored["revoked_consents"] == 0
        assert restored["disabled_provider_connections"] == 0
        restored_consent = upgraded.require_item("consents", consent["id"])
        assert restored_consent["revoked_at"] is None
        assert restored_consent["destination_fingerprint"] == canonical_dest
        restored_provider = upgraded.require_item("provider_connections", provider["id"])
        assert restored_provider["enabled"] is True
        assert restored_provider["secret_ref"] == secret_ref
    finally:
        upgraded.close()
