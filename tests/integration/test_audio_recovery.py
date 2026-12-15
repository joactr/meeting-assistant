from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from meeting_assistant.workspace import Workspace


def segment(w: Workspace, *, recording: bool = True) -> dict[str, Any]:
    meeting = w.dispatch("meetings.create", {"config": {"recording": recording}})["item"]
    media_id = w.new_id()
    folder = w.root / "media"
    folder.mkdir(exist_ok=True)
    payload = b"synthetic media"
    commit = {
        "media_id": media_id,
        "meeting_id": meeting["id"],
        "relative_path": f"{media_id}.opus",
        "sha256": hashlib.sha256(payload).hexdigest(),
        "bytes": len(payload),
        "frame_count": 48000,
    }
    (folder / commit["relative_path"]).write_bytes(payload)
    (folder / f"{media_id}.commit").write_text(json.dumps(commit), encoding="utf-8")
    return commit


@pytest.mark.parametrize("operation", ["media.delete", "meetings.delete", "retention.purge"])
async def test_purge_removes_only_the_selected_recording_and_its_sidecar(
    tmp_path: Path, operation: str
) -> None:
    w = Workspace(tmp_path / "workspace.sqlite3")
    try:
        deleted = w.dispatch("media.commit", segment(w))["item"]
        survivor = segment(w)
        meeting = w.require_item("meetings", deleted["meeting_id"])
        if operation == "retention.purge":
            w.put(
                "media_segments",
                deleted["id"],
                {"retain_until": 1},
                expected_revision=deleted["revision"],
            )
            w.dispatch(operation, {"categories": ["expired_media"], "confirm": True})
        else:
            row = meeting if operation == "meetings.delete" else deleted
            await w.adispatch(
                operation, {"id": row["id"], "expected_revision": row["revision"], "confirm": True}
            )
        for job in w.list("jobs", {"kind": "purge_media"}):
            await w._execute_job(job)
        assert {p.name for p in (w.root / "media").iterdir()} == {
            survivor["relative_path"],
            f"{survivor['media_id']}.commit",
        }
        if operation != "meetings.delete":
            assert w.require_item("media_segments", deleted["id"])["state"] == "purged"
    finally:
        w.close()


async def test_restart_recovers_healthy_segment_after_native_and_catalog_errors(
    tmp_path: Path,
) -> None:
    db = tmp_path / "workspace.sqlite3"
    original = Workspace(db)
    try:
        rejected = segment(original, recording=False)
        healthy = segment(original)
    finally:
        original.close()

    def recovery(operation: str, payload: dict[str, Any]) -> dict[str, Any]:
        assert operation == "native.media.reconcile"
        return {
            "items": [rejected, healthy],
            "corrupt": [{"path": "damaged.commit", "reason": "missing payload"}],
        }

    w = Workspace(db, native_gateway=recovery)
    try:
        await w._execute_job(w.queue_job("reconcile_media", {}))
        assert w.get("media_segments", rejected["media_id"]) is None
        recovered = w.require_item("media_segments", healthy["media_id"])
        assert recovered["meeting_id"] == healthy["meeting_id"]
        assert recovered["state"] == "committed"
        diagnostics = w.dispatch("diagnostics.get", {})["item"]["media_recovery"]
        assert diagnostics["corrupt_count"] == 2
        assert {entry["path"] for entry in diagnostics["corrupt_entries"]} == {
            "damaged.commit",
            rejected["relative_path"],
        }
    finally:
        w.close()
