from __future__ import annotations

import asyncio
import importlib.util
import json
import struct
import sys
import types
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from meeting_assistant.application.analysis import execute_analysis
from meeting_assistant.application.capture import HEADER, AudioPipeline
from meeting_assistant.application.transcripts import active_run, all_items
from meeting_assistant.domain.errors import AppError
from meeting_assistant.domain.model import new_id
from meeting_assistant.infrastructure.providers.local import AzureSDKSession
from meeting_assistant.infrastructure.workers.client import WorkerClient
from meeting_assistant.workspace import Workspace


def _load_azure_worker_module() -> Any:
    path = Path(__file__).resolve().parents[2] / "workers" / "azure-speech" / "worker.py"
    spec = importlib.util.spec_from_file_location("azure_speech_worker_under_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _install_fake_azure_sdk(
    *,
    fail_first_start: bool = False,
    offset_ticks: int = 10_000_000,
) -> tuple[dict[str, Any], dict[str, Any]]:
    state: dict[str, Any] = {
        "starts": 0,
        "stops": 0,
        "push_closed": 0,
        "recognizers": [],
    }

    class EventSignal:
        def __init__(self) -> None:
            self.callbacks: list[Any] = []

        def connect(self, cb: Any) -> None:
            self.callbacks.append(cb)

        def fire(self, event: Any) -> None:
            for cb in list(self.callbacks):
                cb(event)

    class AsyncOp:
        def __init__(self, fn: Any) -> None:
            self._fn = fn

        def get(self) -> None:
            self._fn()

    class FakePushStream:
        def __init__(self, stream_format: Any = None) -> None:
            self.closed = False
            self.written = bytearray()

        def write(self, data: bytes) -> None:
            self.written.extend(data)

        def close(self) -> None:
            if not self.closed:
                self.closed = True
                state["push_closed"] += 1

    class FakeProperties:
        def __init__(self, payload: str) -> None:
            self._payload = payload

        def get_property(self, _prop: Any) -> str:
            return self._payload

    class FakeResult:
        def __init__(self, text: str, offset: int) -> None:
            self.reason = "RecognizedSpeech"
            self.offset = offset
            self.text = text
            self.properties = FakeProperties(
                json.dumps(
                    {
                        "Offset": offset,
                        "Duration": 5_000_000,
                        "NBest": [{"Confidence": 0.95, "Words": []}],
                    }
                )
            )

    class FakeRecognizer:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs
            self.recognizing = EventSignal()
            self.recognized = EventSignal()
            self.transcribing = EventSignal()
            self.transcribed = EventSignal()
            self.session_started = EventSignal()
            self.session_stopped = EventSignal()
            self.canceled = EventSignal()
            state["recognizers"].append(self)

        def start_continuous_recognition_async(self) -> AsyncOp:
            def run() -> None:
                state["starts"] += 1
                if fail_first_start and state["starts"] == 1:
                    self.canceled.fire(types.SimpleNamespace(error_code="AuthenticationFailure"))
                else:
                    self.session_started.fire(types.SimpleNamespace())

            return AsyncOp(run)

        def stop_continuous_recognition_async(self) -> AsyncOp:
            def run() -> None:
                state["stops"] += 1
                self.recognized.fire(
                    types.SimpleNamespace(
                        result=FakeResult(f"session-{state['starts']}", offset_ticks)
                    )
                )
                self.session_stopped.fire(types.SimpleNamespace())

            return AsyncOp(run)

        start_transcribing_async = start_continuous_recognition_async
        stop_transcribing_async = stop_continuous_recognition_async

    sdk = types.ModuleType("azure.cognitiveservices.speech")
    sdk.SpeechConfig = lambda subscription, region: types.SimpleNamespace(  # type: ignore[attr-defined]
        subscription=subscription,
        region=region,
        output_format=None,
        request_word_level_timestamps=lambda: None,
        set_property=lambda *a, **k: None,
    )
    sdk.OutputFormat = types.SimpleNamespace(Detailed="Detailed")  # type: ignore[attr-defined]
    sdk.ResultReason = types.SimpleNamespace(NoMatch="NoMatch")  # type: ignore[attr-defined]
    sdk.PropertyId = types.SimpleNamespace(  # type: ignore[attr-defined]
        SpeechServiceResponse_JsonResult="json",
        SpeechServiceConnection_LanguageIdMode="lang_mode",
        SpeechServiceResponse_DiarizeIntermediateResults="diar",
    )
    sdk.audio = types.SimpleNamespace(  # type: ignore[attr-defined]
        PushAudioInputStream=FakePushStream,
        AudioStreamFormat=lambda **kw: kw,
        AudioConfig=lambda stream: stream,
    )
    sdk.languageconfig = types.SimpleNamespace(  # type: ignore[attr-defined]
        AutoDetectSourceLanguageConfig=lambda languages: languages
    )
    sdk.transcription = types.SimpleNamespace(ConversationTranscriber=FakeRecognizer)  # type: ignore[attr-defined]
    sdk.SpeechRecognizer = FakeRecognizer  # type: ignore[attr-defined]
    azure_mod = types.ModuleType("azure")
    cog_mod = types.ModuleType("azure.cognitiveservices")
    azure_mod.cognitiveservices = cog_mod  # type: ignore[attr-defined]
    cog_mod.speech = sdk  # type: ignore[attr-defined]
    return {
        "azure": azure_mod,
        "azure.cognitiveservices": cog_mod,
        "azure.cognitiveservices.speech": sdk,
    }, state


async def test_delayed_final_utterance_accepted_while_stopping_and_awaited_by_stop(
    tmp_path: Path,
) -> None:
    w = Workspace(tmp_path / "workspace" / "workspace.sqlite3")
    pipeline = AudioPipeline(w, "ab" * 32)
    w.audio_pipeline = pipeline
    meeting = w.dispatch("meetings.create", {"title": "Stop barrier", "source": "system"})["item"]
    meeting = w.put(
        "meetings",
        meeting["id"],
        {
            "state": "recording",
            "capture_epoch": 1,
            "started_at": 1000,
            "active_since": 1000,
            "config_snapshot": {
                **meeting["config_snapshot"],
                "asr_policy": {"model_profile_id": "test"},
            },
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
            "display_name": "System",
            "epoch": 1,
            "state": "active",
            "source_index": 0,
        },
    )

    asr_started = asyncio.Event()
    release_asr = asyncio.Event()

    class SlowASR:
        async def transcribe(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
            asr_started.set()
            await release_asr.wait()
            return [
                {
                    "provider_stream_id": kwargs["stream_id"],
                    "provider_result_id": kwargs["chunk_id"],
                    "revision": 0,
                    "is_final": True,
                    "start_ms": 0,
                    "end_ms": 200,
                    "text": "final spoken sentence before stop",
                    "timing_provenance": "chunk_only",
                }
            ]

    w.inference = SlowASR()  # type: ignore[assignment]

    port = await pipeline.start()
    _, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(bytes.fromhex("ab" * 32))
        pcm = struct.pack("<320f", *([0.1] * 320))
        for seq in range(1, 11):
            writer.write(
                HEADER.pack(
                    44 + len(pcm),
                    1,
                    1,
                    0,
                    seq,
                    1,
                    0,
                    16000,
                    1,
                    1,
                    320,
                    (seq - 1) * 20_000_000,
                )
                + pcm
            )
        await writer.drain()
        for _ in range(100):
            if pipeline.last_sequences.get((1, 0), 0) >= 10:
                break
            await asyncio.sleep(0.01)
        assert pipeline.last_sequences.get((1, 0)) == 10

        async def fake_native(operation: str, payload: dict[str, Any]) -> dict[str, Any]:
            # Source is now in stopping state; native submits final utterance before acknowledging.
            assert w.require_item("capture_sources", source["id"])["state"] == "stopping"
            accepted = await w.adispatch(
                "capture.utterance",
                {
                    "capture_epoch": 1,
                    "source_index": 0,
                    "start_ms": 0,
                    "end_ms": 200,
                    "start_sample": 0,
                    "utterance_id": "final-utt-1",
                },
            )
            assert accepted["accepted"] is True
            return {"acknowledged": True, "state": "stopped", "boundary_sequences": {"0": 10}}

        w.native_gateway = fake_native

        stop_task = asyncio.create_task(
            w.adispatch(
                "meetings.stop", {"meeting_id": meeting["id"], "idempotency_key": "stop-barrier"}
            )
        )
        await asyncio.wait_for(asr_started.wait(), 5)
        assert not stop_task.done()
        release_asr.set()
        stopped = await asyncio.wait_for(stop_task, 5)
        assert stopped["item"]["state"] == "processing"
        run = active_run(w, meeting["id"])
        utterances = all_items(w, "utterances", {"run_id": run["id"]})
        assert [u["text"] for u in utterances] == ["final spoken sentence before stop"]
        assert (
            stopped["preservation_watermark"]
            == w.require_item("meetings", meeting["id"])["transcript_revision"]
        )
        assert stopped["preservation_watermark"] >= 1
    finally:
        writer.close()
        await writer.wait_closed()
        await pipeline.close()
        w.close()


async def test_resume_does_not_mark_failed_sources_active(tmp_path: Path) -> None:
    w = Workspace(tmp_path / "workspace" / "workspace.sqlite3")
    try:
        meeting = w.dispatch("meetings.create", {"title": "Resume partial", "source": "both"})[
            "item"
        ]
        meeting = w.put(
            "meetings",
            meeting["id"],
            {"state": "paused", "capture_epoch": 1, "started_at": 1000},
            expected_revision=meeting["revision"],
        )
        mic = w.put(
            "capture_sources",
            new_id(),
            {
                "meeting_id": meeting["id"],
                "source_kind": "mic",
                "device_key": "mic-1",
                "display_name": "Mic",
                "epoch": 1,
                "state": "paused",
                "source_index": 0,
            },
        )
        system = w.put(
            "capture_sources",
            new_id(),
            {
                "meeting_id": meeting["id"],
                "source_kind": "system",
                "device_key": "sys-1",
                "display_name": "System",
                "epoch": 1,
                "state": "lost",
                "source_index": 1,
            },
        )

        async def fake_native(operation: str, payload: dict[str, Any]) -> dict[str, Any]:
            assert operation == "native.capture.resume"
            return {
                "state": "active",
                "acknowledged": True,
                "boundaries": [
                    {
                        "source_index": 0,
                        "sequence": 0,
                        "capture_epoch": payload["capture_epoch"],
                        "committed_media": [],
                    }
                ],
                "boundary_sequences": {"0": 0},
                "failed_sources": [
                    {"source_index": 1, "source_id": system["id"], "error": "device unplugged"}
                ],
            }

        w.native_gateway = fake_native
        resumed = await w.adispatch(
            "meetings.resume", {"meeting_id": meeting["id"], "idempotency_key": "resume-partial"}
        )
        assert resumed["item"]["state"] == "recording"
        assert w.require_item("capture_sources", mic["id"])["state"] == "active"
        assert w.require_item("capture_sources", mic["id"])["epoch"] == 2
        assert w.require_item("capture_sources", system["id"])["state"] == "lost"
        assert w.require_item("capture_sources", system["id"])["epoch"] == 1
    finally:
        w.close()


async def test_capture_start_rechecks_shutdown_reservation_after_preflight(tmp_path: Path) -> None:
    w = Workspace(tmp_path / "workspace" / "workspace.sqlite3")
    try:
        profile = w.put(
            "model_profiles",
            new_id(),
            {"role": "asr", "model_id": "test-model"},
        )
        meeting = w.dispatch("meetings.create", {"title": "Shutdown race", "source": "mic"})["item"]
        meeting = w.put(
            "meetings",
            meeting["id"],
            {
                "config_snapshot": {
                    **meeting["config_snapshot"],
                    "asr_policy": {"model_profile_id": profile["id"]},
                }
            },
            expected_revision=meeting["revision"],
        )
        native_called = False

        async def fake_native(operation: str, payload: dict[str, Any]) -> dict[str, Any]:
            nonlocal native_called
            native_called = True
            return {"state": "active"}

        class PreflightRacesShutdown:
            async def preflight_asr(self, policy: dict[str, Any]) -> None:
                # Shutdown reservation lands while preflight is awaiting.
                res = w.dispatch("shutdown.prepare", {})
                assert res["safe_to_exit"] is True

        w.native_gateway = fake_native
        w.inference = PreflightRacesShutdown()  # type: ignore[assignment]

        with pytest.raises(AppError) as exc_info:
            await w.adispatch(
                "meetings.start",
                {
                    "meeting_id": meeting["id"],
                    "idempotency_key": "start-race",
                    "recording_enabled": False,
                    "sources": [{"kind": "mic", "device_key": "mic-1"}],
                },
            )
        assert exc_info.value.code == "shutdown_reserved"
        assert native_called is False
        assert w.require_item("meetings", meeting["id"])["state"] == "draft"
    finally:
        w.close()


def test_diarization_replaces_assignments_only_within_analyzed_window(tmp_path: Path) -> None:
    w = Workspace(tmp_path / "workspace" / "workspace.sqlite3")
    try:
        meeting = w.dispatch("meetings.create", {"title": "Windowed diar", "source": "system"})[
            "item"
        ]
        source = w.put(
            "capture_sources",
            new_id(),
            {
                "meeting_id": meeting["id"],
                "source_kind": "system",
                "device_key": "sys",
                "state": "stopped",
            },
        )
        utt = w.dispatch(
            "transcript.ingest",
            {
                "meeting_id": meeting["id"],
                "source_id": source["id"],
                "provider_stream_id": "s1",
                "provider_result_id": "u1",
                "start_ms": 0,
                "end_ms": 20000,
                "text": "long utterance spanning two diarization windows",
                "language": "en",
                "is_final": True,
            },
        )["item"]

        # First 12s window: 0..12000 attributed to speaker A.
        res1 = w.speaker_evidence.apply(
            meeting["id"],
            "system",
            {
                "coverage": {"start_ms": 0, "end_ms": 12000},
                "model_fingerprint": "pyannote-v1",
                "session_id": "sess-1",
                "speaker_embeddings": {"spk_a": [1.0, 0.0, 0.0]},
                "exclusive_turns": [
                    {"local_speaker_id": "spk_a", "start_ms": 0, "end_ms": 12000, "confidence": 0.9}
                ],
                "turns": [],
            },
        )
        spk_a = res1["mapping"]["spk_a"]

        # Second 12s window: 12000..24000 attributed to speaker B.
        res2 = w.speaker_evidence.apply(
            meeting["id"],
            "system",
            {
                "coverage": {"start_ms": 12000, "end_ms": 24000},
                "model_fingerprint": "pyannote-v1",
                "session_id": "sess-2",
                "speaker_embeddings": {"spk_b": [0.0, 1.0, 0.0]},
                "exclusive_turns": [
                    {
                        "local_speaker_id": "spk_b",
                        "start_ms": 12000,
                        "end_ms": 20000,
                        "confidence": 0.9,
                    }
                ],
                "turns": [],
            },
        )
        spk_b = res2["mapping"]["spk_b"]
        assert spk_a != spk_b

        assignments = sorted(
            w.list("speaker_assignments", {"utterance_id": utt["id"]}),
            key=lambda a: (a["start_ms"], a["end_ms"]),
        )
        assert [(a["speaker_id"], a["start_ms"], a["end_ms"]) for a in assignments] == [
            (spk_a, 0, 12000),
            (spk_b, 12000, 20000),
        ]
    finally:
        w.close()


def test_same_speaker_across_window_boundary_stays_one_assignment(tmp_path: Path) -> None:
    # Real Pyannote windows start their first frame ~31 ms after the coverage start, leaving a
    # gap after the truncated previous assignment; the UI then labelled one voice "Multiple".
    w = Workspace(tmp_path / "workspace" / "workspace.sqlite3")
    try:
        meeting = w.dispatch("meetings.create", {"title": "Window gap", "source": "system"})["item"]
        source = w.put(
            "capture_sources",
            new_id(),
            {
                "meeting_id": meeting["id"],
                "source_kind": "system",
                "device_key": "sys",
                "state": "stopped",
            },
        )
        utt = w.dispatch(
            "transcript.ingest",
            {
                "meeting_id": meeting["id"],
                "source_id": source["id"],
                "provider_stream_id": "s1",
                "provider_result_id": "u1",
                "start_ms": 13000,
                "end_ms": 19000,
                "text": "one voice across two rolling windows",
                "language": "en",
                "is_final": True,
            },
        )["item"]
        voice = {"spk": [1.0, 0.0, 0.0]}
        for start, turn_start, turn_end in ((5457, 13300, 17000), (14457, 14488, 18900)):
            w.speaker_evidence.apply(
                meeting["id"],
                "system",
                {
                    "coverage": {"start_ms": start, "end_ms": start + 12000},
                    "model_fingerprint": "pyannote-v1",
                    "session_id": f"sess-{start}",
                    "speaker_embeddings": voice,
                    "exclusive_turns": [
                        {"local_speaker_id": "spk", "start_ms": turn_start, "end_ms": turn_end}
                    ],
                    "turns": [],
                },
            )
        assignments = w.list("speaker_assignments", {"utterance_id": utt["id"]})
        assert [(a["start_ms"], a["end_ms"]) for a in assignments] == [(13300, 18900)]
    finally:
        w.close()


async def test_retranscribe_retry_recreates_deleted_candidate_run(tmp_path: Path) -> None:
    w = Workspace(tmp_path / "workspace" / "workspace.sqlite3")
    try:
        meeting = w.dispatch("meetings.create", {"title": "Retry cand", "source": "system"})["item"]
        meeting = w.put(
            "meetings",
            meeting["id"],
            {
                "state": "complete",
                "config_snapshot": {
                    **meeting["config_snapshot"],
                    "asr_policy": {"model_profile_id": "test"},
                    "recording": True,
                },
            },
            expected_revision=meeting["revision"],
        )
        media = w.put(
            "media_segments",
            new_id(),
            {
                "meeting_id": meeting["id"],
                "relative_path": "media/seg.opus",
                "codec": "ogg_opus",
                "rate": 48000,
                "channels": 1,
                "start_ms": 0,
                "duration_ms": 5000,
                "sample_count": 240000,
                "bytes": 100,
                "sha256": "0" * 64,
                "state": "committed",
            },
        )

        class DummyASR:
            async def preflight_asr(self, policy: dict[str, Any]) -> None:
                return None

        async def fake_native(op: str, payload: dict[str, Any]) -> dict[str, Any]:
            return {}

        w.inference = DummyASR()  # type: ignore[assignment]
        w.native_gateway = fake_native

        created = await w.adispatch(
            "media.retranscribe",
            {
                "meeting_id": meeting["id"],
                "idempotency_key": "retrans-1",
                "temporary_decode_consent": True,
            },
        )
        old_run_id = created["item"]["id"]
        job_id = created["job"]["id"]

        w.dispatch("jobs.cancel", {"job_id": job_id})
        assert w.get("transcript_runs", old_run_id) is None

        retried = w.dispatch("jobs.retry", {"job_id": job_id})["items"]
        assert len(retried) == 1
        new_run_id = retried[0]["payload"]["run_id"]
        assert new_run_id != old_run_id
        recreated = w.require_item("transcript_runs", new_run_id)
        assert recreated["state"] == "candidate"
        assert recreated["meeting_id"] == meeting["id"]
        assert recreated["media_ids"] == [media["id"]]
    finally:
        w.close()


def test_retry_reruns_stage_whose_ai_tasks_failed(tmp_path: Path) -> None:
    # final_analysis records failed AI tasks in stage_output yet the job itself succeeds;
    # the Retry the UI offers for it must requeue the stage, not silently do nothing.
    w = Workspace(tmp_path / "workspace" / "workspace.sqlite3")
    try:
        meeting = w.dispatch("meetings.create", {"title": "Soft fail", "source": "system"})["item"]
        jobs = {}
        for stage, output in (
            ("final_analysis", {"failed": {"summary": {"code": "rate_limited"}}}),
            ("index", None),
        ):
            job = w.queue_job("finalize", {"stage": stage}, meeting_id=meeting["id"])
            jobs[stage] = w.put(
                "jobs",
                job["id"],
                {"status": "succeeded", **({"stage_output": output} if output else {})},
                expected_revision=job["revision"],
            )

        retried = w.dispatch("meetings.retry", {"meeting_id": meeting["id"]})["items"]

        assert [job["id"] for job in retried] == [jobs["final_analysis"]["id"]]
        assert w.require_item("jobs", jobs["final_analysis"]["id"])["status"] == "queued"
        assert w.require_item("jobs", jobs["index"]["id"])["status"] == "succeeded"
    finally:
        w.close()


async def test_speaker_identity_change_invalidates_in_flight_analysis(tmp_path: Path) -> None:
    w = Workspace(tmp_path / "workspace" / "workspace.sqlite3")
    try:
        meeting = w.dispatch("meetings.create", {"title": "Speaker analysis", "source": "system"})[
            "item"
        ]
        source = w.put(
            "capture_sources",
            new_id(),
            {
                "meeting_id": meeting["id"],
                "source_kind": "system",
                "device_key": "sys",
                "state": "stopped",
            },
        )
        speaker = w.put(
            "meeting_speakers",
            new_id(),
            {"meeting_id": meeting["id"], "source_kind": "system", "display_name": "Speaker 1"},
        )
        person = w.put("people", new_id(), {"display_name": "Alice"})
        utt = w.dispatch(
            "transcript.ingest",
            {
                "meeting_id": meeting["id"],
                "source_id": source["id"],
                "provider_stream_id": "s1",
                "provider_result_id": "u1",
                "start_ms": 0,
                "end_ms": 1000,
                "text": "I will send the report tomorrow.",
                "language": "en",
                "is_final": True,
            },
        )["item"]
        w.put(
            "speaker_assignments",
            new_id(),
            {
                "utterance_id": utt["id"],
                "speaker_id": speaker["id"],
                "start_ms": 0,
                "end_ms": 1000,
                "origin": "diarization",
            },
        )

        class RaceInference:
            async def generate(
                self, task: str, evidence: Any, policy: Any, **kwargs: Any
            ) -> dict[str, Any]:
                # Adopt person identity while analysis is in flight.
                w.dispatch(
                    "voice_profiles.adopt",
                    {
                        "person_id": person["id"],
                        "speaker_id": speaker["id"],
                        "confirm": True,
                        "expected_revision": speaker["revision"],
                    },
                )
                return {
                    "result": {
                        "summary": "Report will be sent.",
                        "source_refs": [{"source_id": utt["id"]}],
                    },
                    "prompt_version": "v1",
                }

        w.inference = RaceInference()  # type: ignore[assignment]
        latest = w.require_item("meetings", meeting["id"])
        job = w.queue_job(
            "analysis",
            {
                "task": "summary",
                "input_revision": latest["transcript_revision"],
                "policy_hash": latest["policy_hash"],
            },
            meeting_id=meeting["id"],
            idempotency_key="analysis-speaker-race",
        )
        await execute_analysis(w, job)
        results = w.list("analysis_results", {})
        assert len(results) == 1
        assert results[0]["state"] == "superseded"
    finally:
        w.close()


def test_azure_worker_two_sessions_same_offset_do_not_overwrite_and_startup_failure_cleans_up(
    tmp_path: Path,
) -> None:
    fake_modules, state = _install_fake_azure_sdk(fail_first_start=True, offset_ticks=10_000_000)
    fake_modules["numpy"] = types.ModuleType("numpy")

    with patch.dict(sys.modules, fake_modules):
        azure_worker = _load_azure_worker_module()
        runtime = azure_worker.AzureSpeechRuntime(None, {"key": "k", "region": "eastus"})
        # First open fails during startup -> must clean up so next open succeeds.
        with pytest.raises(Exception, match="rejected stream startup"):
            runtime.run(
                "open_stream",
                {"sample_rate": 16000, "origin_ms": 0},
                types.SimpleNamespace(is_set=lambda: False),
            )
        assert runtime.recognizer is None
        assert runtime.push is None
        assert state["push_closed"] >= 1

        # Second open succeeds (session 1).
        open1 = runtime.run(
            "open_stream",
            {"sample_rate": 16000, "origin_ms": 0},
            types.SimpleNamespace(is_set=lambda: False),
        )
        flush1 = runtime.run("flush", {}, types.SimpleNamespace(is_set=lambda: False))

        # Third open succeeds (session 2) with identical offset -> must get a new stream_id.
        open2 = runtime.run(
            "open_stream",
            {"sample_rate": 16000, "origin_ms": 5000},
            types.SimpleNamespace(is_set=lambda: False),
        )
        flush2 = runtime.run("flush", {}, types.SimpleNamespace(is_set=lambda: False))

        assert open1["stream_id"] != open2["stream_id"]
        h1 = flush1["hypotheses"][0]
        h2 = flush2["hypotheses"][0]
        assert h1["provider_result_id"] == h2["provider_result_id"]
        assert h1["provider_stream_id"] != h2["provider_stream_id"]
        assert h1["revision"] == 0 and h2["revision"] == 0

        # Ingesting both into a meeting preserves both utterances without overwriting.
        w = Workspace(tmp_path / "workspace" / "workspace.sqlite3")
        try:
            meeting = w.dispatch(
                "meetings.create", {"title": "Azure two sessions", "source": "mic"}
            )["item"]
            src = w.put(
                "capture_sources",
                new_id(),
                {
                    "meeting_id": meeting["id"],
                    "source_kind": "mic",
                    "device_key": "mic",
                    "state": "active",
                },
            )
            for h in (h1, h2):
                w.dispatch(
                    "transcript.ingest",
                    {**h, "meeting_id": meeting["id"], "source_id": src["id"]},
                )
            run = active_run(w, meeting["id"])
            rows = all_items(w, "utterances", {"run_id": run["id"]})
            assert len(rows) == 2
        finally:
            w.close()


async def test_concurrent_azure_sessions_serialize_via_worker_session_lease() -> None:
    worker = WorkerClient(Path("unused"), "0" * 64, "azure-speech")
    active = False
    max_concurrent = 0
    current = 0
    order: list[str] = []

    async def fake_request(
        operation: str, payload: dict[str, Any], *, timeout: float = 120, cancelled: Any = None
    ) -> dict[str, Any]:
        nonlocal active, max_concurrent, current
        if operation == "open_stream":
            assert not active, "second open_stream overlapped an active Azure recognizer"
            active = True
            current += 1
            max_concurrent = max(max_concurrent, current)
            order.append(f"open:{payload['origin_ms']}")
            await asyncio.sleep(0.02)
            return {"opened": True, "stream_id": f"s-{payload['origin_ms']}"}
        if operation in {"flush", "close_stream"}:
            active = False
            current -= 1
            order.append(f"close:{operation}")
            return {"acknowledged": True, "hypotheses": []}
        return {"hypotheses": []}

    worker.request = fake_request  # type: ignore[method-assign]

    async def run_session(origin_ms: int) -> None:
        session = AzureSDKSession(worker, sample_rate=16000, origin_ms=origin_ms)
        await session.open()
        try:
            await asyncio.sleep(0.02)
        finally:
            await session.close()

    await asyncio.gather(run_session(0), run_session(1000))
    assert max_concurrent == 1
    assert not worker.session_lock.locked()


async def test_pcm_shared_memory_unlinked_exactly_once_when_terminated_mid_context() -> None:
    worker = WorkerClient(Path("unused"), "0" * 64, "whisper")
    unlinked: list[str] = []
    closed: list[str] = []

    class FakeSharedMemory:
        def __init__(self, create: bool = True, size: int = 1) -> None:
            self.name = "fake-shm-1"
            self.buf = bytearray(size)

        def close(self) -> None:
            closed.append(self.name)

        def unlink(self) -> None:
            if self.name in unlinked:
                raise FileNotFoundError(self.name)
            unlinked.append(self.name)

    with patch("meeting_assistant.infrastructure.workers.client.SharedMemory", FakeSharedMemory):
        async with worker.pcm(b"\0" * 16, 16000) as grant:
            assert grant["pcm_handle"] == "fake-shm-1"
            await worker.terminate()
    assert unlinked == ["fake-shm-1"]
    assert closed == ["fake-shm-1"]


async def test_worker_client_cancels_active_operation_before_releasing_lock() -> None:
    worker = WorkerClient(Path("unused"), "0" * 64, "whisper", shutdown_grace=1.0)
    sent: list[str] = []
    in_flight_future: asyncio.Future[dict[str, Any]] | None = None
    in_flight_started = asyncio.Event()

    async def fake_send(
        operation: str, payload: dict[str, Any]
    ) -> tuple[str, asyncio.Future[dict[str, Any]]]:
        nonlocal in_flight_future
        sent.append(operation)
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        if operation == "transcribe":
            in_flight_future = fut
            in_flight_started.set()
        elif operation == "cancel":
            # Worker acknowledges cancel and settles the in-flight op as cancelled.
            fut.set_result({"active_id": payload.get("operation_id")})
            if in_flight_future is not None and not in_flight_future.done():
                from meeting_assistant.infrastructure.providers.contracts import ProviderError

                in_flight_future.set_exception(ProviderError("cancelled", "cancelled"))
        return f"req-{len(sent)}", fut

    worker._send = fake_send  # type: ignore[method-assign]

    task = asyncio.create_task(worker.request("transcribe", {"x": 1}, timeout=10))
    await asyncio.wait_for(in_flight_started.wait(), 5)
    assert worker.lock.locked()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert sent == ["transcribe", "cancel"]
    assert not worker.lock.locked()
