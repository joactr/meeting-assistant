from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from meeting_assistant.application.inference.catalog import CatalogService
from meeting_assistant.infrastructure.providers.contracts import (
    Connection,
    ModelProfile,
    ProviderError,
)
from meeting_assistant.infrastructure.workers import models
from meeting_assistant.workspace import Workspace

RUNTIME, MODEL = "runtime-whisper-windows-x86_64", "whisper-small-multilingual"


def pack(root: Path, identity: str, revision: str, *, manifest: dict, resolved: dict) -> Path:
    folder = root / identity
    (folder / revision).mkdir(parents=True)
    (folder / "active.json").write_text(json.dumps({"revision": revision}))
    (folder / revision / "runtime-manifest.json").write_text(json.dumps(manifest))
    (folder / revision / "resolved-catalog.json").write_text(json.dumps(resolved))
    return folder / revision


def signed_runtime(root: Path, key: Ed25519PrivateKey, *, exe_hash: str) -> Path:
    exe = b"worker bytes"
    manifest = {
        "family": "whisper",
        "protocol_major": 1,
        "executable": "w.exe",
        "executable_sha256": exe_hash,
        "files": [{"path": "w.exe", "bytes": len(exe), "sha256": hashlib.sha256(exe).hexdigest()}],
    }
    descriptor = {"id": RUNTIME, "runtime_manifest": manifest}
    canonical = json.dumps(descriptor, sort_keys=True, separators=(",", ":")).encode()
    descriptor["signature"] = base64.b64encode(key.sign(canonical)).decode()
    folder = pack(root, RUNTIME, "old", manifest=manifest, resolved=descriptor)
    (folder / "w.exe").write_bytes(exe)
    model = root / "m" / "r1"
    model.mkdir(parents=True)
    (model.parent / "active.json").write_text(json.dumps({"revision": "r1"}))
    (model / "resolved-catalog.json").write_text(json.dumps({"revision": "r1"}))
    return folder


async def test_ensure_ready_never_downloads_and_ignores_exe_hash(tmp_path, monkeypatch):
    key = Ed25519PrivateKey.generate()
    folder = signed_runtime(tmp_path, key, exe_hash="f" * 64)  # not this exe's hash
    started: list[str] = []

    class Worker:
        process = None

        def __init__(self, executable: Path, sha: str, family: str) -> None:
            started.append(family)

        async def start(self, *args: object) -> None:
            return None

    async def no_download(*args: object, **kwargs: object) -> None:
        raise AssertionError("ensure_ready must never download")

    monkeypatch.setattr(models, "WorkerClient", Worker)
    monkeypatch.setattr(CatalogService, "download", no_download)
    runtime = models.ModelRuntime(
        tmp_path,
        SimpleNamespace(worker_runtimes={}),
        lambda _: "",
        public_key=key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw),
    )
    route = SimpleNamespace(
        connection=Connection(
            id="c",
            adapter="faster-whisper",
            endpoint="local://whisper",
            auth_scheme="none",
            execution="local",
            destination="local://whisper",
        ),
        profile=ModelProfile(
            id="p", model="m", revision="r1", options={"catalog_id": "m", "runtime_id": RUNTIME}
        ),
    )
    await runtime.ensure_ready(route)
    assert started == ["whisper"] and not runtime.damaged

    # Unchanged since the last full check: trusted without re-hashing.
    runtime.registry.worker_runtimes.clear()
    with monkeypatch.context() as patched:
        patched.setattr(hashlib, "file_digest", lambda *_: pytest.fail("re-hashed unchanged pack"))
        await runtime.ensure_ready(route)
    assert started == ["whisper", "whisper"]

    exe = folder / "w.exe"
    before = exe.stat().st_mtime_ns
    exe.write_bytes(b"corrupted!!!")  # same size: only the mtime tells
    os.utime(exe, ns=(before + 2_000_000_000, before + 2_000_000_000))  # a later write
    runtime.registry.worker_runtimes.clear()
    with pytest.raises(ProviderError, match="modified"):
        await runtime.ensure_ready(route)
    assert started == ["whisper", "whisper"] and runtime.damaged == {RUNTIME}


async def test_idle_workers_stay_loaded_while_a_meeting_is_live(tmp_path, monkeypatch):
    import asyncio
    import time

    closed: list[str] = []

    class Worker:
        def __init__(self, name: str, idle: float) -> None:
            self.name, self.lock, self.last_used = name, asyncio.Lock(), time.monotonic() - idle
            self.session_lock = asyncio.Lock()

        async def close(self) -> None:
            closed.append(self.name)

    live = [True]
    workers = {"idle": Worker("idle", 10_000), "recent": Worker("recent", 0)}
    runtime = models.ModelRuntime(
        tmp_path,
        SimpleNamespace(worker_runtimes=workers),
        lambda _: "",
        meeting_live=lambda: live[0],
    )
    sweeps = 0

    async def tick(_seconds: float) -> None:
        nonlocal sweeps
        sweeps += 1
        if sweeps == 2:
            assert closed == []  # first sweep ran during the live meeting
            live[0] = False
        if sweeps == 3:
            workers.pop("recent")  # end the loop after the second real sweep

    monkeypatch.setattr(models, "asyncio", SimpleNamespace(sleep=tick))
    await runtime._release_idle()  # pyright: ignore[reportPrivateUsage]
    assert closed == ["idle"] and runtime._reaper is None  # pyright: ignore[reportPrivateUsage]


@pytest.fixture
async def workspace(tmp_path: Path):
    w = Workspace(tmp_path / "workspace" / "workspace.sqlite3")
    try:
        yield w
    finally:
        w.close()


async def test_model_needing_a_newer_pack_is_not_installed_with_the_old_one(workspace, monkeypatch):
    root = workspace.root / "inference"

    async def listed() -> dict:
        items = (await workspace.adispatch("catalog.list", {}))["items"]
        return {i["id"]: i for i in items}

    items = await listed()
    peel, parakeet = items["peel-listen-1"], items["parakeet-tdt-v3-int8"]
    if not peel["runtime_id"]:
        pytest.skip("no signed runtime for this platform")
    assert peel["runtime_id"] == parakeet["runtime_id"] and not peel["runtime_outdated"]
    for model in (peel, parakeet):
        (root / model["id"] / model["revision"]).mkdir(parents=True)
    want = items[peel["runtime_id"]]["runtime_manifest"]
    old = {**want, "version": "1.0.0-rc.2"}
    pack(root, peel["runtime_id"], "1.0.0-rc.2", manifest=old, resolved={})
    items = await listed()
    assert items["parakeet-tdt-v3-int8"]["installed"] is True
    assert items["peel-listen-1"]["installed"] is False
    assert items["peel-listen-1"]["runtime_outdated"] is True

    fetched: list[str] = []

    async def fake_download(self, identity: str, **_: object) -> dict:
        fetched.append(identity)
        return {"id": identity, "revision": "x"}

    monkeypatch.setattr(CatalogService, "download", fake_download)
    consent = {"accepted_license": True, "accepted_destination": True}
    await workspace.adispatch("catalog.download", {"id": "parakeet-tdt-v3-int8", **consent})
    await workspace.adispatch("catalog.download", {"id": "peel-listen-1", **consent})
    await asyncio.sleep(0.05)
    assert fetched == [peel["runtime_id"]]  # only the shared pack, and only for Peel
    pack(root, peel["runtime_id"], "1.0.3", manifest={**want, "version": "1.0.3"}, resolved={})
    items = await listed()
    assert items["parakeet-tdt-v3-int8"]["installed"] is True
    assert items["peel-listen-1"]["installed"] is True


async def test_older_compatible_pack_counts_as_installed_until_damaged(workspace):
    root = workspace.root / "inference"
    items = (await workspace.adispatch("catalog.list", {}))["items"]
    model = next(i for i in items if i["id"] == MODEL)
    if not model["runtime_id"]:
        pytest.skip("no signed runtime for this platform")
    descriptor = next(i for i in items if i["id"] == model["runtime_id"])
    want = descriptor["runtime_manifest"]
    stale = {**want, "executable_sha256": "0" * 64, "files": []}  # an older build of the same pack
    pack(root, descriptor["id"], "older-revision", manifest=stale, resolved={})
    shared = {i["id"]: i for i in (await workspace.adispatch("catalog.list", {}))["items"]}
    assert shared[descriptor["id"]]["installed"] is True
    assert shared[MODEL]["files_installed"] is False
    assert shared[MODEL]["installed"] is False
    (root / MODEL / model["revision"]).mkdir(parents=True)

    async def listed() -> dict:
        return next(
            i for i in (await workspace.adispatch("catalog.list", {}))["items"] if i["id"] == MODEL
        )

    assert (await listed())["installed"] is True
    workspace.inference.model_runtime.damaged.add(descriptor["id"])
    damaged = await listed()
    assert damaged["installed"] is False
    assert damaged["files_installed"] is True
    protocol = json.dumps({**stale, "protocol_major": 2})
    (root / descriptor["id"] / "older-revision" / "runtime-manifest.json").write_text(protocol)
    workspace.inference.model_runtime.damaged.clear()
    assert (await listed())["installed"] is False
