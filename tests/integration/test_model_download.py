from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import zipfile
from pathlib import Path

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from meeting_assistant.application.inference.catalog import CatalogService
from meeting_assistant.infrastructure.providers.contracts import ProviderError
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


async def test_legacy_runtime_uses_mirror_without_invalidating_signature(tmp_path: Path):
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as pack:
        pack.writestr("version.txt", "original")
    content = archive.getvalue()
    key = Ed25519PrivateKey.generate()
    asset = "releases/download/v1.0.0/pack.zip"
    descriptor = {
        "id": "runtime-test",
        "role": "runtime",
        "revision": "1.0.0",
        "blocked_reason": None,
        "files": [
            {
                "path": "pack.zip",
                "bytes": len(content),
                "url": f"https://github.com/vendor/app/{asset}",
                "sha256": hashlib.sha256(content).hexdigest(),
            }
        ],
    }
    signed = json.dumps(descriptor, sort_keys=True, separators=(",", ":")).encode()
    descriptor["signature"] = base64.b64encode(key.sign(signed)).decode()
    path = tmp_path / "catalog/runtimes/test.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({**descriptor, "revision": "2.0.0"}))
    requests = []

    def serve(request: httpx.Request):
        requests.append(str(request.url))
        return httpx.Response(200, content=content)

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
        service = CatalogService(
            tmp_path / "catalog",
            tmp_path / "install",
            client,
            public_key=key.public_key().public_bytes_raw(),
            app_repository="vendor/app",
            runtime_repository="vendor/packs",
        )
        with pytest.raises(ProviderError) as error:
            await service.download("runtime-test", accepted_license=True, accepted_destination=True)
        assert error.value.code == "permission" and not requests
        path.write_text(json.dumps(descriptor))
        result = await service.download(
            "runtime-test", accepted_license=True, accepted_destination=True
        )
    assert requests == [f"https://github.com/vendor/packs/{asset}"]
    installed = Path(result["path"])
    assert (installed / "version.txt").read_text() == "original"
    assert json.loads((installed / "resolved-catalog.json").read_bytes()) == descriptor
