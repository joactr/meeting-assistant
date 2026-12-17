from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import httpx
import pytest
from meeting_assistant.application.inference.catalog import CatalogService
from meeting_assistant.application.inference.setup import is_ollama_cloud_model, ollama_chat_models
from meeting_assistant.domain.errors import AppError
from meeting_assistant.infrastructure.providers.contracts import ProviderError
from meeting_assistant.infrastructure.workers.developer import target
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


def _patch_fake_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    real_entries = CatalogService.entries

    def entries(self: CatalogService) -> list[dict[str, Any]]:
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


async def _entry_download(w: Workspace) -> dict[str, Any] | None:
    items = (await w.adispatch("catalog.list", {}))["items"]
    return next(item for item in items if item["id"] == MODEL).get("download")


async def test_f1_cancel_in_flight_download_and_restart_cleanly(
    workspace: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_fake_runtime(monkeypatch)
    started_first = asyncio.Event()
    calls = 0

    async def slow_download(
        self: CatalogService,
        identity: str,
        *,
        cancelled: asyncio.Event | None = None,
        progress: Any = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if calls == 1:
            if progress:
                progress(10, 100)
            started_first.set()
            assert cancelled is not None
            await cancelled.wait()
            raise ProviderError("cancelled", "Download cancelled")
        if progress:
            progress(100, 100)
        return {"id": identity, "revision": "1.0.0", "activated": True}

    monkeypatch.setattr(CatalogService, "download", slow_download)

    assert (await workspace.adispatch("catalog.download", PAYLOAD))["started"] is True
    await asyncio.wait_for(started_first.wait(), timeout=2.0)

    # While in-flight, a duplicate download without cancel is rejected.
    with pytest.raises(AppError, match="already downloading"):
        await workspace.adispatch("catalog.download", PAYLOAD)
    # Cancel the in-flight download cleanly.
    cancel_result = await workspace.adispatch("catalog.cancel_download", {"id": MODEL})
    assert cancel_result == {"cancelled": True, "id": MODEL}
    assert await _entry_download(workspace) is None

    # Idempotent cancel when not downloading returns cancelled=False.
    assert (await workspace.adispatch("catalog.cancel_download", {"id": MODEL})) == {
        "cancelled": False,
        "id": MODEL,
    }

    # Restarting after cancel succeeds instead of hitting "already downloading".
    assert (await workspace.adispatch("catalog.download", PAYLOAD))["started"] is True
    for _ in range(100):
        if await _entry_download(workspace) is None:
            break
        await asyncio.sleep(0.02)
    assert calls >= 2


async def test_f1_catalog_download_resumes_from_partial_file_after_cancel(tmp_path: Path) -> None:
    import hashlib

    payload = b"0123456789abcdef" * (128 * 1024)  # 2 MiB so aiter_bytes(1 MiB) yields two chunks
    chunk_size = 1024 * 1024
    digest = hashlib.sha256(payload).hexdigest()
    range_headers: list[str | None] = []

    class ChunkedStream(httpx.AsyncByteStream):
        def __init__(self, chunks: list[bytes]) -> None:
            self._chunks = chunks

        async def __aiter__(self):
            for chunk in self._chunks:
                yield chunk

    async def handler(request: httpx.Request) -> httpx.Response:
        range_header = request.headers.get("range")
        range_headers.append(range_header)
        if range_header and range_header.startswith("bytes="):
            start = int(range_header.removeprefix("bytes=").rstrip("-"))
            return httpx.Response(
                206,
                headers={"content-range": f"bytes {start}-{len(payload) - 1}/{len(payload)}"},
                stream=ChunkedStream([payload[start:]]),
            )
        return httpx.Response(
            200, stream=ChunkedStream([payload[:chunk_size], payload[chunk_size:]])
        )

    catalog_root = tmp_path / "catalog"
    (catalog_root / "models").mkdir(parents=True)
    (catalog_root / "runtimes").mkdir(parents=True)
    entry = {
        "id": "resume-model",
        "role": "asr",
        "revision": "rev1",
        "files": [
            {
                "path": "model.bin",
                "url": "https://huggingface.co/test/model.bin",
                "bytes": len(payload),
                "sha256": digest,
            }
        ],
    }
    (catalog_root / "models" / "resume-model.json").write_text(
        __import__("json").dumps(entry), encoding="utf-8"
    )

    cancelled = asyncio.Event()

    def on_progress(done: int, total: int) -> None:
        if done >= chunk_size:
            cancelled.set()

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        service = CatalogService(catalog_root, tmp_path / "install", client)
        with pytest.raises(ProviderError) as exc_info:
            await service.download(
                "resume-model",
                accepted_license=True,
                accepted_destination=True,
                cancelled=cancelled,
                progress=on_progress,
            )
        assert exc_info.value.code == "cancelled"

        # Partial file should be retained at chunk_size bytes.
        part = tmp_path / "install" / ".parts" / "resume-model" / "rev1" / "model.bin.part"
        assert part.exists() and part.stat().st_size == chunk_size

        # Second download resumes from chunk_size with Range header and verifies full SHA256.
        result = await service.download(
            "resume-model",
            accepted_license=True,
            accepted_destination=True,
        )
        assert result["activated"] is True
        assert range_headers == [None, f"bytes={chunk_size}-"]


@pytest.mark.parametrize(
    ("model_name", "expected"),
    [
        ("deepseek-v3.1:671b-cloud", True),
        ("qwen3-coder:480b-cloud", True),
        ("gpt-oss:120b:cloud", True),
        ("llama3-cloud", True),
        ("some-model-CLOUD", True),
        ("llama3.2:latest", False),
        ("qwen2.5:7b", False),
        ("mistral", False),
    ],
)
def test_f2_ollama_cloud_model_detection(model_name: str, expected: bool) -> None:
    assert is_ollama_cloud_model(model_name) is expected


async def test_f2_ollama_cloud_model_requires_consent_and_saves_after_consent(
    workspace: Workspace,
) -> None:
    # Without consent, an Ollama cloud model is rejected with consent_required.
    with pytest.raises(AppError) as exc_info:
        await workspace.adispatch(
            "setup.llm",
            {"adapter": "ollama", "model": "deepseek-v3.1:671b-cloud"},
        )
    assert exc_info.value.code == "consent_required"

    # With accepted_destination=True, saving succeeds and records consent.
    saved = await workspace.adispatch(
        "setup.llm",
        {
            "adapter": "ollama",
            "model": "deepseek-v3.1:671b-cloud",
            "accepted_destination": True,
        },
    )
    assert saved["connection_id"] and saved["profile_id"]
    consents = (await workspace.adispatch("consents.list", {}))["items"]
    assert any(c.get("purpose") == "summaries" and c.get("revoked_at") is None for c in consents)

    # A local Ollama model saves without needing accepted_destination.
    local_saved = await workspace.adispatch(
        "setup.llm",
        {"adapter": "ollama", "model": "llama3.2:latest"},
    )
    assert local_saved["profile_id"]


def test_ollama_default_is_largest_chat_model_and_skips_embeddings() -> None:
    # Get started proposes the first listed model, so embedding-only models must never lead.
    tags = [
        {"name": "qwen2.5:0.5b", "size": 397_000_000, "details": {"family": "qwen2"}},
        {"name": "nomic-embed-text:latest", "size": 9_000_000_000, "details": {}},
        {"name": "bge-m3:latest", "size": 8_000_000_000, "details": {"families": ["bert"]}},
        {"name": "llama3.1:8b", "size": 4_900_000_000, "details": {"family": "llama"}},
        {"name": "phi3:mini", "details": {"family": "phi3"}},
    ]
    assert ollama_chat_models(tags) == ["llama3.1:8b", "qwen2.5:0.5b", "phi3:mini"]
