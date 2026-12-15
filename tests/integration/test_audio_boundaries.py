from __future__ import annotations

import asyncio
import struct
from pathlib import Path

import pytest
from meeting_assistant.application.capture import HEADER, AudioPipeline
from meeting_assistant.domain.model import new_id
from meeting_assistant.workspace import Workspace


@pytest.mark.parametrize("rate", [16000, 48000])
def test_partial_native_tail_reaches_drain_without_sample_loss(tmp_path: Path, rate: int) -> None:
    async def scenario() -> None:
        w = Workspace(tmp_path / "workspace" / "workspace.sqlite3")
        pipeline = AudioPipeline(w, "ab" * 32)
        writer = None
        try:
            meeting = w.dispatch(
                "meetings.create", {"title": "Boundary fixture", "source": "system"}
            )["item"]
            w.put(
                "capture_sources",
                new_id(),
                {
                    "meeting_id": meeting["id"],
                    "source_kind": "system",
                    "device_key": "synthetic",
                    "display_name": "Boundary fixture",
                    "epoch": 1,
                    "state": "active",
                    "source_index": 0,
                },
            )
            port = await pipeline.start()
            _, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(bytes.fromhex("ab" * 32))
            frames = rate // 50
            values = [0.25] * frames + [0.5] * 173
            for sequence, samples in enumerate((values[:frames], values[frames:]), start=1):
                pcm = struct.pack(f"<{len(samples)}f", *samples)
                writer.write(
                    HEADER.pack(
                        44 + len(pcm),
                        1,
                        1,
                        0,
                        sequence,
                        1,
                        0,
                        rate,
                        1,
                        1,
                        len(samples),
                        (sequence - 1) * 20_000_000,
                    )
                )
                writer.write(pcm)
            await writer.drain()
            await pipeline.drain("unused", {"0": 2})
            packets = list(pipeline.buffers[(1, 0)])
            received = b"".join(packet.pcm for packet in packets)
            assert struct.unpack(f"<{len(values)}f", received) == tuple(values)
            assert [packet.frame_count for packet in packets] == [frames, 173]
        finally:
            if writer is not None:
                writer.close()
                await writer.wait_closed()
            await pipeline.close()
            w.close()

    asyncio.run(scenario())


async def test_stopped_source_rejects_packets_despite_cached_lookup(tmp_path: Path) -> None:
    # The packet loop caches its source/meeting lookup; a stop written after the first packet
    # must still reject the next one instead of serving the stale "active" copy.
    w = Workspace(tmp_path / "workspace" / "workspace.sqlite3")
    pipeline = AudioPipeline(w, "ab" * 32)
    meeting = w.dispatch("meetings.create", {"title": "Cache fixture", "source": "system"})["item"]
    source = w.put(
        "capture_sources",
        new_id(),
        {
            "meeting_id": meeting["id"],
            "source_kind": "system",
            "device_key": "synthetic",
            "display_name": "Cache fixture",
            "epoch": 1,
            "state": "active",
            "source_index": 0,
        },
    )
    pcm = struct.pack("<960f", *([0.1] * 960))

    def packet(sequence: int) -> bytes:
        header = HEADER.pack(44 + len(pcm), 1, 1, 0, sequence, 1, 0, 48000, 1, 1, 960, 0)
        return header + pcm

    port = await pipeline.start()
    _, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(bytes.fromhex("ab" * 32) + packet(1))
        await writer.drain()
        for _ in range(100):
            if pipeline.buffers.get((1, 0)):
                break
            await asyncio.sleep(0.01)
        w.put(
            "capture_sources",
            source["id"],
            {"state": "stopped"},
            expected_revision=source["revision"],
        )
        expected_version = w.capture_version
        writer.write(packet(2))
        await writer.drain()
        for _ in range(200):
            cached = pipeline.lookups.get((1, 0))
            if cached is not None and cached[0] == expected_version:
                break
            await asyncio.sleep(0.01)
        cached = pipeline.lookups.get((1, 0))
        assert cached is not None and cached[0] == expected_version and cached[1] is None
        assert [p.sequence for p in pipeline.buffers[(1, 0)]] == [1]
    finally:
        writer.close()
        await pipeline.close()
        w.close()


async def test_diarization_after_cold_start_covers_the_meetings_first_audio(
    tmp_path: Path,
) -> None:
    # The speaker model unloads when idle, so the first window of a meeting can wait ~60s for a
    # cold start. The next window must reach back to the audio that first window missed, or
    # the meeting's first utterances are never labelled.
    w = Workspace(tmp_path / "workspace" / "workspace.sqlite3")
    pipeline = AudioPipeline(w, "ab" * 32)
    meeting = w.dispatch("meetings.create", {"title": "Cold start", "source": "system"})["item"]
    w.put(
        "meetings",
        meeting["id"],
        {"config_snapshot": {**meeting["config_snapshot"], "diarization_policy": {"task": "x"}}},
        expected_revision=meeting["revision"],
    )
    w.put(
        "capture_sources",
        new_id(),
        {
            "meeting_id": meeting["id"],
            "source_kind": "system",
            "device_key": "synthetic",
            "display_name": "Cold start",
            "epoch": 1,
            "state": "active",
            "source_index": 0,
        },
    )
    cold = asyncio.Event()
    windows: list[tuple[int, float]] = []

    class Inference:
        async def diarize(self, *, pcm_float32: bytes, origin_ms: int, **_: object) -> dict:
            windows.append((origin_ms, len(pcm_float32) / 4 / 16000))
            if len(windows) == 1:
                await cold.wait()
            return {}

    w.inference = Inference()  # type: ignore[assignment]
    w.speaker_evidence.apply = lambda *_: {}  # type: ignore[method-assign]
    pcm = struct.pack("<960f", *([0.1] * 960))

    def packets(first: int, last: int) -> bytes:
        return b"".join(
            HEADER.pack(44 + len(pcm), 1, 1, 0, s, 1, 0, 48000, 1, 1, 960, (s - 1) * 20_000_000)
            + pcm
            for s in range(first, last + 1)
        )

    port = await pipeline.start()
    _, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        # 40s of audio arrive while the first window waits on the cold model.
        writer.write(bytes.fromhex("ab" * 32) + packets(1, 2000))
        await writer.drain()
        for _ in range(500):
            if pipeline.last_sequences.get((1, 0)) == 2000:
                break
            await asyncio.sleep(0.01)
        cold.set()
        assert pipeline.diarization_task is not None
        await pipeline.diarization_task
        writer.write(packets(2001, 2010))
        await writer.drain()
        for _ in range(500):
            if len(windows) == 2:
                break
            await asyncio.sleep(0.01)
        assert pipeline.diarization_task is not None
        await pipeline.diarization_task
        # The second window starts where the first ended and reaches the newest audio.
        (first_origin, first_seconds), (origin_ms, seconds) = windows
        assert origin_ms <= first_origin + first_seconds * 1000, windows
        assert origin_ms + seconds * 1000 >= 40_000, windows
    finally:
        writer.close()
        await pipeline.close()
        w.close()


async def test_live_captions_wait_for_headroom_and_never_outlive_their_final(
    tmp_path: Path,
) -> None:
    w = Workspace(tmp_path / "workspace" / "workspace.sqlite3")
    pipeline = AudioPipeline(w, "ab" * 32)
    meeting = w.dispatch("meetings.create", {"title": "Captions", "source": "system"})["item"]
    meeting = w.put(
        "meetings",
        meeting["id"],
        {
            "capture_epoch": 1,
            "config_snapshot": {**meeting["config_snapshot"], "asr_policy": {"task": "asr"}},
        },
        expected_revision=meeting["revision"],
    )
    source = w.put(
        "capture_sources",
        new_id(),
        {
            "meeting_id": meeting["id"],
            "source_kind": "system",
            "device_key": "synthetic",
            "display_name": "Captions",
            "epoch": 1,
            "state": "active",
            "source_index": 0,
        },
    )
    gate = asyncio.Event()

    class Inference:
        async def transcribe(self, _pcm: bytes, *, origin_ms: int, chunk_id: str, **_: object):
            if chunk_id == "live":
                await gate.wait()
            return [{"text": f"{chunk_id} words", "start_ms": origin_ms, "end_ms": origin_ms + 500}]

    ingested: list[dict] = []
    live: list[tuple[str, dict]] = []

    async def ingest(operation: str, payload: dict) -> dict:
        assert operation == "transcript.ingest"
        ingested.append(payload)
        if payload.get("is_final") is False:
            w.interim_ids[(payload["source_id"], payload["provider_stream_id"], "live")] = "cap"
        return {}

    w.inference = Inference()  # type: ignore[assignment]
    w.adispatch = ingest  # type: ignore[method-assign]
    w.emit_live = lambda kind, data, **_: live.append((kind, data))  # type: ignore[method-assign]
    pcm = struct.pack("<960f", *([0.1] * 960))
    port = await pipeline.start()
    _, writer = await asyncio.open_connection("127.0.0.1", port)
    span = {"capture_epoch": 1, "source_index": 0}
    try:
        writer.write(
            bytes.fromhex("ab" * 32)
            + b"".join(
                HEADER.pack(44 + len(pcm), 1, 1, 0, s, 1, 0, 48000, 1, 1, 960, (s - 1) * 20_000_000)
                + pcm
                for s in range(1, 501)  # 10 s
            )
        )
        await writer.drain()
        for _ in range(500):
            if pipeline.last_sequences.get((1, 0)) == 500:
                break
            await asyncio.sleep(0.01)
        # Transcription speed is unknown until a final has been measured: no caption yet.
        assert pipeline.partial({**span, "start_ms": 0, "end_ms": 1500}) == {"accepted": False}
        await pipeline.utterance({**span, "start_ms": 0, "end_ms": 2000, "utterance_id": "u1"})
        await asyncio.gather(*pipeline.tasks)
        # A caption is shown live, never stored as a final line.
        assert pipeline.partial({**span, "start_ms": 3000, "end_ms": 4500}) == {"accepted": True}
        gate.set()
        await pipeline.partials[(1, 0)]
        caption = ingested[-1]
        assert caption["is_final"] is False and caption["text"] == "live words"
        # A final accepted while a caption pass runs makes that caption stale: it is dropped,
        # and the final clears the caption already on screen.
        gate.clear()
        assert pipeline.partial({**span, "start_ms": 3000, "end_ms": 5500}) == {"accepted": True}
        await asyncio.sleep(0)
        await pipeline.utterance({**span, "start_ms": 3000, "end_ms": 6000, "utterance_id": "u2"})
        await asyncio.gather(*pipeline.tasks)
        gate.set()
        if task := pipeline.partials.get((1, 0)):
            await task
        assert [p["text"] for p in ingested] == ["u1 words", "live words", "u2 words"]
        assert live == [
            (
                "transcript.utterance_final",
                {"id": "cap", "source_id": source["id"], "filtered": True},
            )
        ]
    finally:
        writer.close()
        await pipeline.close()
        w.close()
