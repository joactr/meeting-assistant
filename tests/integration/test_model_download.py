from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from meeting_assistant.application.inference.catalog import CatalogService
from meeting_assistant.workspace import Workspace

MODEL = "whisper-small-multilingual"
PAYLOAD = {"id": MODEL, "accepted_license": True, "accepted_destination": True}


@pytest.fixture
def workspace(tmp_path: Path):
    w = Workspace(tmp_path / "workspace" / "workspace.sqlite3")
    try:
        yield w
    finally:
        w.close()


async def entry_state(w: Workspace) -> dict | None:
    items = (await w.adispatch("catalog.list", {}))["items"]
    return next(item for item in items if item["id"] == MODEL).get("download")


async def settled(w: Workspace) -> dict | None:
    for _ in range(100):
        state = await entry_state(w)
        if state is None or state["state"] in {"failed"}:
            return state
        await asyncio.sleep(0.02)
    raise AssertionError("download never settled")


async def test_unexpected_error_fails_the_download_and_allows_retry(workspace, monkeypatch):
    calls = 0
    # The source catalog has no signed runtime; provide a fake one so the model
    # resolves a runtime (the handler refuses local models without one).
    from meeting_assistant.infrastructure.workers.developer import target

    real_entries = CatalogService.entries

    def entries(self):
        items = real_entries(self)
        items.append(
            {
                "id": "runtime-whisper-test",
                "role": "runtime",
                "revision": "1.0.0",
                "files": [{"bytes": 0}],
                "blocked_reason": None,
                "platforms": [target()],
                "runtime": {"family": "whisper"},
                "runtime_manifest": {"family": "whisper", "protocol_major": 1},
            }
        )
        return items

    monkeypatch.setattr(CatalogService, "entries", entries)

    async def boom(self, identity, **kwargs):
        nonlocal calls
        calls += 1
        raise RuntimeError("disk exploded")

    monkeypatch.setattr(CatalogService, "download", boom)
    assert (await workspace.adispatch("catalog.download", PAYLOAD))["started"]
    failed = await settled(workspace)
    assert failed and failed["state"] == "failed" and "disk exploded" in failed["error"]

    # A failed download must not block another attempt.
    assert (await workspace.adispatch("catalog.download", PAYLOAD))["started"]
    await settled(workspace)
    assert calls == 2
