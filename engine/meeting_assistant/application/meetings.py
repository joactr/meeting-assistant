from __future__ import annotations

import json
import re
from datetime import datetime
from typing import TYPE_CHECKING, Any, cast

from meeting_assistant.application.jobs import requeue_job
from meeting_assistant.application.routing import task_policy
from meeting_assistant.application.transcripts import all_items
from meeting_assistant.domain.errors import AppError, require
from meeting_assistant.domain.model import canonical, fingerprint, new_id, now_ms
from meeting_assistant.domain.ports import CommandRegistry

if TYPE_CHECKING:
    from meeting_assistant.workspace import Workspace


def register_meetings(w: Workspace, r: CommandRegistry) -> None:
    def create_meeting(p: dict[str, Any]) -> dict[str, Any]:
        # No title given: name it after when it started, so a meeting needs no typing.
        title = str(p.get("title") or "").strip() or datetime.now().strftime("Meeting %d %b %H:%M")
        require(
            0 < len(title) <= 300,
            "invalid_title",
            "A meeting needs a title of at most 300 characters.",
            status=422,
        )
        project = p.get("project_id")
        settings = w.settings()
        analysis = cast(dict[str, Any], settings.get("analysis") or {})
        if analysis.get("output_language"):
            settings = {**settings, "output_language": analysis["output_language"]}
        config = {**settings, **p.get("config", {})}
        if isinstance(config.get("capture"), dict):
            config = {**config, **config["capture"]}
        if isinstance(config.get("recording"), dict):
            recording = config["recording"]
            config = {**config, **recording, "recording": bool(recording.get("enabled", False))}
        for task in ("asr", "diarization"):
            selected = task_policy(w, task, {"project_id": project, "config_snapshot": config})
            if selected:
                config[task + "_policy"] = selected
        # Explicit choices win; otherwise Settings (capture.meeting_language / capture.mode).
        language = p.get("language") or config.pop("meeting_language", None)
        config.pop("meeting_language", None)
        if language and language != "auto":
            config["meeting_language"] = language
        config["source"] = p.get("source") or config.get("mode") or "both"
        require(
            config["source"] in ("mic", "system", "both", "file", "text"),
            "invalid_source",
            "Select mic, system, both, file or text.",
            status=422,
        )
        with w.transaction():
            item = w.put(
                "meetings",
                new_id(),
                {
                    "title": title,
                    "state": "draft",
                    "project_id": project,
                    "calendar_event_id": p.get("calendar_event_id"),
                    "calendar_series_id": p.get("calendar_series_id"),
                    "attendees": p.get("attendees", []),
                    "config_snapshot": config,
                    "policy_hash": fingerprint(config),
                },
            )
            run = w.put(
                "transcript_runs",
                new_id(),
                {
                    "meeting_id": item["id"],
                    "source": "import" if config["source"] in ("file", "text") else "live",
                    "state": "active",
                    "language_policy": config.get("output_language", "auto"),
                },
            )
            return {"item": item, "transcript_run": run}

    r["meetings.create"] = create_meeting

    def list_meetings(p: dict[str, Any]) -> dict[str, Any]:
        from meeting_assistant.application.retrieval import date_bounds, paginate

        filters = dict(p.get("filters", {}))
        filters.update({key: p[key] for key in ("project_id", "state") if key in p})
        after, before = date_bounds(p)
        items = [
            m
            for m in all_items(w, "meetings", filters)
            if (after is None or (m.get("started_at") or m["created_at"]) >= after)
            and (before is None or (m.get("started_at") or m["created_at"]) <= before)
        ]
        return paginate(
            items,
            p,
            sort_key=lambda i: (i.get("started_at") or i["created_at"], i["id"]),
            reverse=True,
        )

    r["meetings.list"] = list_meetings
    r["meetings.get"] = lambda p: {
        "item": w.require_item("meetings", cast(str, p.get("id", p.get("meeting_id"))))
    }

    def update_meeting(p: dict[str, Any]) -> dict[str, Any]:
        entity_id = cast(str, p.get("id", p.get("meeting_id")))
        data = p.get(
            "changes",
            p.get(
                "data",
                {k: v for k, v in p.items() if k in ("title", "project_id")},
            ),
        )
        require(
            set(data) <= {"title", "project_id"},
            "invalid_edit",
            "Lifecycle and revision fields cannot be patched.",
            status=422,
        )
        return {
            "item": w.put("meetings", entity_id, data, expected_revision=p.get("expected_revision"))
        }

    r["meetings.update"] = update_meeting

    def delete_meeting(p: dict[str, Any]) -> dict[str, Any]:
        entity_id = cast(str, p.get("id", p.get("meeting_id")))
        item = w.require_item("meetings", entity_id)
        require(
            p.get("confirm") is True,
            "confirmation_required",
            "Explicit deletion confirmation is required.",
            status=422,
        )
        require(
            item["state"] not in ("starting", "recording", "paused", "stopping"),
            "capture_active",
            "Stop and preserve capture before deletion.",
        )
        with w.transaction():
            media = all_items(w, "media_segments", {"meeting_id": entity_id})
            remote = w.connection.execute(
                "SELECT remote_url FROM issue_links WHERE action_id IN(SELECT id FROM actions WHERE meeting_id=?)",
                (entity_id,),
            ).fetchall()
            w.connection.execute(
                "DELETE FROM ask_answers WHERE id IN(SELECT owner_ask_answer_id FROM citations WHERE meeting_id=?)",
                (entity_id,),
            )
            if getattr(w, "connected", None):
                w.connected.digest.forget(entity_id)
            embeddings = [
                row[0]
                for row in w.connection.execute(
                    "SELECT embedding_object_ref FROM speaker_clusters WHERE meeting_id=?",
                    (entity_id,),
                )
            ]
            w.connection.execute(
                "UPDATE jobs SET status='cancelled',cancellation_requested=1 WHERE meeting_id=?",
                (entity_id,),
            )
            w.connection.execute("DELETE FROM search_chunks WHERE meeting_id=?", (entity_id,))
            w.connection.execute("DELETE FROM search_documents WHERE meeting_id=?", (entity_id,))
            w.connection.execute("DELETE FROM memory_segments WHERE meeting_id=?", (entity_id,))
            # `project_id = NULL` never matches, so meetings without a project keep the others' briefings.
            w.connection.execute(
                "DELETE FROM briefings WHERE meeting_id=? OR project_id=?",
                (entity_id, item.get("project_id")),
            )
            result = w.delete(
                "meetings", entity_id, expected_revision=cast(int, p.get("expected_revision"))
            )
            if media:
                w.queue_job("purge_media", {"paths": [m["relative_path"] for m in media]})
            w.purge_objects(embeddings)
            result["remote_not_erased"] = [row["remote_url"] for row in remote]
            result["secure_erasure_claim"] = False
            return result

    r["meetings.delete"] = delete_meeting

    async def compile_vocabulary(
        item: dict[str, Any], acknowledgement: str | None = None
    ) -> dict[str, Any] | None:
        policy = item["config_snapshot"].get("asr_policy")
        if not policy or not getattr(w, "connected", None):
            return None
        stored_policy: dict[str, Any] | None = (
            w.get("task_policies", policy["policy_id"]) if policy.get("policy_id") else {}
        )
        profile_id = (
            policy.get(
                "model_profile_id",
                policy.get("profile_id", policy.get("profile", {}).get("id")),
            )
            or (stored_policy or {}).get("model_profile_id")
            or (stored_policy or {}).get("profile_id")
        )
        if not profile_id:
            return None
        return await w.connected.vocabulary.compile(
            {
                "project_id": item.get("project_id"),
                "profile_id": profile_id,
                "backend": policy.get("connection", {}).get("adapter"),
                "capabilities": policy.get("capabilities", {}),
                "acknowledgement": acknowledgement,
            }
        )

    async def vocabulary_check(p: dict[str, Any]) -> dict[str, Any]:
        vocabulary = await compile_vocabulary(w.require_item("meetings", p["meeting_id"]))
        if not vocabulary or not vocabulary["omitted"]:
            return {}
        return {
            "acknowledgement_key": vocabulary["acknowledgement_key"],
            "omitted": vocabulary["omitted"],
        }

    r["meetings.vocabulary_check"] = vocabulary_check

    async def lifecycle(p: dict[str, Any], operation: str) -> dict[str, Any]:
        meeting_id = cast(str, p.get("id", p.get("meeting_id")))
        item = w.require_item("meetings", meeting_id)
        prior = w.connection.execute(
            "SELECT request_hash,response_json FROM idempotency_records WHERE key=? AND operation=?",
            (p.get("idempotency_key"), operation),
        ).fetchone()
        if prior:
            require(
                prior["request_hash"] == fingerprint(p),
                "idempotency_conflict",
                "This request was already used with different settings. Try again.",
            )
            return json.loads(prior["response_json"])
        if operation == "start":
            require(
                w.shutdown_reservation is None,
                "shutdown_reserved",
                "Shutdown reservation blocks new capture.",
            )
            require(
                w.maintenance_reservation is None,
                "maintenance_active",
                "Workspace maintenance blocks new capture.",
            )
            require(item["state"] == "draft", "invalid_state", "Only a draft can start.")
            recording = p.get("recording_enabled", False)
            require(
                isinstance(recording, bool),
                "invalid_recording_choice",
                "Choose recording explicitly for this capture.",
                status=422,
            )
            require(
                not recording or p.get("recording_notice_acknowledged") is True,
                "recording_notice_required",
                "Recording needs separate opt-in and acknowledgement that participant permission is your responsibility.",
                status=403,
            )
            config = {
                **item["config_snapshot"],
                "recording": recording,
                "recording_notice_acknowledged": bool(recording),
                "recording_consented_at": now_ms() if recording else None,
            }
            # Drafts may predate model setup or a model switch: use the current choice.
            for task in ("asr", "diarization"):
                selected = task_policy(
                    w, task, {"project_id": item.get("project_id"), "config_snapshot": config}
                )
                if selected:
                    config[task + "_policy"] = selected
            item = w.put(
                "meetings",
                meeting_id,
                {"config_snapshot": config, "policy_hash": fingerprint(config)},
                expected_revision=item["revision"],
            )
            require(
                w.native_gateway is not None,
                "native_unavailable",
                "Recording is only available in the desktop app.",
                status=503,
            )
            require(
                w.inference is not None and bool(item["config_snapshot"].get("asr_policy")),
                "asr_unavailable",
                "Select a ready ASR model/profile before starting. No audio is sent to an alternative provider.",
                status=503,
            )
            assert w.inference is not None
            await w.inference.preflight_asr(item["config_snapshot"]["asr_policy"])
            vocabulary = await compile_vocabulary(item, p.get("vocabulary_acknowledgement"))
            if vocabulary is not None:
                require(
                    not vocabulary.get("acknowledgement_required"),
                    "vocabulary_acknowledgement_required",
                    "Review omitted vocabulary terms before capture.",
                    status=422,
                    details=vocabulary,
                )
                config = {**item["config_snapshot"], "vocabulary": vocabulary}
                item = w.put(
                    "meetings",
                    meeting_id,
                    {"config_snapshot": config, "policy_hash": fingerprint(config)},
                    expected_revision=item["revision"],
                )
            raw_sources: object = p.get("sources", item["config_snapshot"].get("sources", []))
            require(
                isinstance(raw_sources, list) and bool(cast(list[object], raw_sources)),
                "devices_required",
                "Explicit stable source device selections are required.",
                status=422,
            )
            sources = cast(list[dict[str, Any]], raw_sources)
            require(
                all(s.get("device_key") and s.get("kind") in ("mic", "system") for s in sources),
                "devices_required",
                "Each source needs its stable device key and kind.",
                status=422,
            )
            requested = item["config_snapshot"].get("source", "both")
            require(
                set(s["kind"] for s in sources)
                == ({"mic", "system"} if requested == "both" else {requested}),
                "source_mismatch",
                "Source selections must match meeting capture policy.",
                status=422,
            )

            def reserve() -> dict[str, Any]:
                require(
                    w.shutdown_reservation is None and not w.shutdown_requested.is_set(),
                    "shutdown_reserved",
                    "Shutdown reservation blocks new capture.",
                )
                require(
                    w.maintenance_reservation is None,
                    "maintenance_active",
                    "Workspace maintenance blocks new capture.",
                )
                current = w.require_item("meetings", meeting_id)
                epoch = w.connection.execute(
                    "SELECT COALESCE(MAX(epoch),0)+1 FROM capture_sources"
                ).fetchone()[0]
                updated = w.put(
                    "meetings",
                    meeting_id,
                    {"state": "starting", "capture_epoch": epoch, "started_at": now_ms()},
                    expected_revision=current["revision"],
                )
                mapped: list[dict[str, Any]] = []
                for index, source in enumerate(sources):
                    s = w.put(
                        "capture_sources",
                        new_id(),
                        {
                            "meeting_id": meeting_id,
                            "source_kind": source["kind"],
                            "device_key": source["device_key"],
                            "display_name": source.get("display_name", source["kind"]),
                            "epoch": updated["capture_epoch"],
                            "state": "starting",
                            "source_index": index,
                        },
                    )
                    speaker = w.put(
                        "meeting_speakers",
                        new_id(),
                        {
                            "meeting_id": meeting_id,
                            "source_kind": source["kind"],
                            "display_name": "Me" if source["kind"] == "mic" else "System",
                        },
                    )
                    w.put(
                        "capture_sources",
                        s["id"],
                        {"speaker_id": speaker["id"]},
                        expected_revision=s["revision"],
                    )
                    mapped.append({**source, "source_index": index, "source_id": s["id"]})
                return {
                    "item": updated,
                    "sources": mapped,
                    "capture_epoch": updated["capture_epoch"],
                }

            response = w.idempotent(operation, p, reserve)
            try:
                ack = await w.native(
                    "native.capture.start",
                    {
                        "meeting_id": meeting_id,
                        "capture_epoch": response["capture_epoch"],
                        "sources": [
                            {
                                key: source[key]
                                for key in ("source_index", "source_id", "device_key", "kind")
                            }
                            for source in response["sources"]
                        ],
                        "recording": recording,
                        "media_cap_bytes": config.get("byte_cap", 10 * 1024**3),
                        "vad": {
                            "threshold": config.get("vad_threshold", 0.5),
                            "pre_roll_ms": config.get("pre_roll_ms", 300),
                            "post_roll_ms": config.get("post_silence_ms", 400),
                            "minimum_speech_ms": config.get("minimum_true_speech_ms", 250),
                            "maximum_utterance_ms": config.get("maximum_utterance_ms", 12000),
                        },
                        "denoise": config.get("noise_suppression", False),
                        "aec": config.get("echo_cancellation", False),
                    },
                )
            except Exception as exc:
                with w.transaction():
                    current = w.require_item("meetings", meeting_id)
                    w.put(
                        "meetings",
                        meeting_id,
                        {
                            "state": "interrupted",
                            "health": "degraded",
                            "interrupted_reason": exc.message
                            if isinstance(exc, AppError)
                            else "Recording could not start.",
                        },
                        expected_revision=current["revision"],
                    )
                raise
            final_response = acknowledge(
                {
                    **p,
                    "capture_epoch": response["capture_epoch"],
                    "state": "recording",
                    "native_ack": ack,
                }
            )
            with w.transaction():
                w.connection.execute(
                    "UPDATE idempotency_records SET response_json=? WHERE key=? AND operation=?",
                    (canonical(final_response), p["idempotency_key"], operation),
                )
            return final_response
        if operation in ("pause", "resume"):
            require(
                item["state"] == ("recording" if operation == "pause" else "paused"),
                "invalid_state",
                "Capture state does not permit this transition.",
            )
            require(
                w.native_gateway is not None,
                "native_unavailable",
                "Recording is only available in the desktop app.",
                status=503,
            )
            epoch = (
                w.connection.execute(
                    "SELECT COALESCE(MAX(epoch),0)+1 FROM capture_sources"
                ).fetchone()[0]
                if operation == "resume"
                else item["capture_epoch"]
            )
            prior_sources: dict[str, tuple[int, str]] = {}
            if operation == "resume":
                with w.transaction():
                    for source in w.list("capture_sources", {"meeting_id": meeting_id}):
                        prior_sources[source["id"]] = (source["epoch"], source["state"])
                        w.put(
                            "capture_sources",
                            source["id"],
                            {"epoch": epoch, "state": "starting"},
                            expected_revision=source["revision"],
                        )
            else:
                with w.transaction():
                    for source in w.list("capture_sources", {"meeting_id": meeting_id}):
                        if source["state"] == "active":
                            w.put(
                                "capture_sources",
                                source["id"],
                                {"state": "pausing"},
                                expected_revision=source["revision"],
                            )
            try:
                ack = await w.native(
                    "native.capture." + operation,
                    {
                        "meeting_id": meeting_id,
                        "capture_epoch": epoch,
                        "boundary_sequence": p.get("boundary_sequence"),
                    },
                )
                require(
                    ack.get("acknowledged") is True
                    or ack.get("state") in ("paused", "active", "recording"),
                    "capture_unacknowledged",
                    "The recorder did not confirm the change. Try again.",
                    status=503,
                )
            except Exception:
                if operation == "resume" and prior_sources:
                    with w.transaction():
                        for source in w.list("capture_sources", {"meeting_id": meeting_id}):
                            if source["id"] in prior_sources:
                                old_epoch, old_state = prior_sources[source["id"]]
                                w.put(
                                    "capture_sources",
                                    source["id"],
                                    {"epoch": old_epoch, "state": old_state},
                                    expected_revision=source["revision"],
                                )
                raise
            if w.audio_pipeline is not None:
                await w.audio_pipeline.drain(meeting_id, ack.get("boundary_sequences"), epoch=epoch)
            for boundary in ack.get("boundaries", []):
                for media in boundary.get("committed_media", []):
                    await w.adispatch("media.commit", media)
            failed_entries: list[dict[str, Any]] = cast(
                list[dict[str, Any]], ack.get("failed_sources") or []
            )
            failed_ids: set[str] = {
                str(entry["source_id"]) for entry in failed_entries if entry.get("source_id")
            }
            failed_indices: set[int] = {
                int(entry["source_index"])
                for entry in failed_entries
                if entry.get("source_index") is not None
            }

            def transition() -> dict[str, Any]:
                current = w.require_item("meetings", meeting_id)
                now = now_ms()
                data = {
                    "state": "paused" if operation == "pause" else "recording",
                    "capture_epoch": epoch,
                    "active_since": None if operation == "pause" else now,
                    "elapsed_ms": max(current["elapsed_ms"], now - (current["started_at"] or now)),
                }
                if operation == "pause":
                    data["active_ms"] = current["active_ms"] + max(
                        0, now - (current.get("active_since") or now)
                    )
                    w.put(
                        "timeline_gaps",
                        new_id(),
                        {
                            "meeting_id": meeting_id,
                            "start_ms": data["elapsed_ms"],
                            "reason": "paused",
                            "acknowledged": 1,
                        },
                    )
                else:
                    for gap in w.list("timeline_gaps", {"meeting_id": meeting_id, "end_ms": None}):
                        w.put(
                            "timeline_gaps",
                            gap["id"],
                            {"end_ms": data["elapsed_ms"]},
                            expected_revision=gap["revision"],
                        )
                updated = w.put("meetings", meeting_id, data, expected_revision=current["revision"])
                for source in w.list("capture_sources", {"meeting_id": meeting_id}):
                    if operation == "pause":
                        target_state = "paused"
                        target_epoch = epoch
                    elif source["id"] in failed_ids or source.get("source_index") in failed_indices:
                        old_epoch, _ = prior_sources.get(source["id"], (source["epoch"], "lost"))
                        target_state = "lost"
                        target_epoch = old_epoch
                    else:
                        target_state = "active"
                        target_epoch = epoch
                    w.put(
                        "capture_sources",
                        source["id"],
                        {"state": target_state, "epoch": target_epoch},
                        expected_revision=source["revision"],
                    )
                return {"item": updated, "acknowledgement": ack}

            return w.idempotent(operation, p, transition)
        require(
            item["state"]
            in (
                "recording",
                "paused",
                "interrupted",
                "attention_required",
                "complete",
                "processing",
                "stopping",
            ),
            "invalid_state",
            "Meeting cannot stop/finalize from this state.",
        )
        live = any(
            j["status"] in ("queued", "running")
            for j in w.list("jobs", {"meeting_id": meeting_id, "kind": "finalize"})
        )
        if operation == "stop" and (
            item["state"] == "complete" or (item["state"] == "processing" and live)
        ):
            return w.idempotent(
                operation,
                p,
                lambda: {"item": item, "jobs": w.list("jobs", {"meeting_id": meeting_id})},
            )
        ack: dict[str, Any] = {}
        if item["state"] in ("recording", "paused", "stopping"):
            with w.transaction():
                current = w.require_item("meetings", meeting_id)
                w.put(
                    "meetings",
                    meeting_id,
                    {"state": "stopping"},
                    expected_revision=current["revision"],
                )
                for source in w.list("capture_sources", {"meeting_id": meeting_id}):
                    if source["state"] in ("active", "paused", "starting", "pausing"):
                        w.put(
                            "capture_sources",
                            source["id"],
                            {"state": "stopping"},
                            expected_revision=source["revision"],
                        )
            ack = await w.native(
                "native.capture.stop",
                {
                    "meeting_id": meeting_id,
                    "capture_epoch": item["capture_epoch"],
                },
            )
            require(
                ack.get("drained") is True
                or ack.get("acknowledged") is True
                or (ack.get("state") == "stopped" and "boundary_sequences" in ack),
                "capture_not_preserved",
                "The recorder has not finished saving the audio yet. Try stopping again.",
                status=503,
                retryable=True,
            )
            if w.audio_pipeline is not None:
                await w.audio_pipeline.drain(
                    meeting_id, ack.get("boundary_sequences"), epoch=item["capture_epoch"]
                )
            for boundary in ack.get("boundaries", []):
                for media in boundary.get("committed_media", []):
                    await w.adispatch("media.commit", media)
        await w.analysis_scheduler.stop_meeting(meeting_id)

        def finalize() -> dict[str, Any]:
            current = w.require_item("meetings", meeting_id)
            now = now_ms()
            watermark = current["transcript_revision"]
            updated = w.put(
                "meetings",
                meeting_id,
                {
                    "state": "processing",
                    "ended_at": now,
                    "stop_watermark": watermark,
                    "elapsed_ms": max(current["elapsed_ms"], now - (current["started_at"] or now)),
                    "active_ms": current["active_ms"]
                    + max(0, now - (current.get("active_since") or now)),
                    "active_since": None,
                },
                expected_revision=current["revision"],
            )
            for source in w.list("capture_sources", {"meeting_id": meeting_id}):
                w.put(
                    "capture_sources",
                    source["id"],
                    {"state": "stopped"},
                    expected_revision=source["revision"],
                )
            jobs: list[dict[str, Any]] = []
            for stage in (
                "drain",
                "final_diarization",
                "final_analysis",
                "memory",
                "index",
                "minutes",
            ):
                job = w.queue_job(
                    "finalize",
                    {
                        "stage": stage,
                        "input_revision": watermark,
                        "note_revision": current["note_revision"],
                        "policy_hash": current["policy_hash"],
                        "depends_on": [jobs[-1]["id"]] if jobs else [],
                    },
                    meeting_id=meeting_id,
                    idempotency_key=f"finalize:{meeting_id}:{stage}:{watermark}:{current['policy_hash']}",
                )
                if job["status"] in ("failed", "cancelled"):
                    # Same inputs return the earlier attempt; finishing again must run it again.
                    job = requeue_job(w, job)
                jobs.append(job)
            return {"item": updated, "jobs": jobs, "preservation_watermark": watermark}

        return w.idempotent(operation, p, finalize)

    def acknowledge(p: dict[str, Any]) -> dict[str, Any]:
        require(
            "native_ack" in p,
            "native_ack_required",
            "Capture acknowledgement must originate from the native gateway.",
            status=403,
        )
        meeting_id = cast(str, p.get("id", p.get("meeting_id")))
        current = w.require_item("meetings", meeting_id)
        require(
            current["state"] == "starting" and p["capture_epoch"] == current["capture_epoch"],
            "capture_epoch_conflict",
            "Native acknowledgement does not match current capture.",
        )
        with w.transaction():
            item = w.put(
                "meetings",
                meeting_id,
                {"state": "recording", "active_since": now_ms()},
                expected_revision=current["revision"],
            )
            for source in w.list("capture_sources", {"meeting_id": meeting_id}):
                w.put(
                    "capture_sources",
                    source["id"],
                    {"state": "active"},
                    expected_revision=source["revision"],
                )
            return {"item": item}

    # Acknowledge is private to the host credential scope in transport.
    r["meetings.acknowledge"] = acknowledge
    for operation in ("start", "pause", "resume", "stop"):

        async def handler(p: dict[str, Any], op: str = operation) -> dict[str, Any]:
            return await lifecycle(p, op)

        r["meetings." + operation] = handler

    async def source_retry(p: dict[str, Any]) -> dict[str, Any]:
        # Restarting capture gives every source a new epoch and stream, and re-anchors speech
        # detection; the pause gap and any recorded loss gap stay on the timeline.
        source = w.require_item("capture_sources", p["source_id"])
        meeting = w.require_item("meetings", source["meeting_id"])
        require(
            meeting["state"] in ("recording", "paused"),
            "invalid_state",
            "Source retry requires active capture.",
        )
        if meeting["state"] == "recording":
            await w.adispatch(
                "meetings.pause",
                {"meeting_id": meeting["id"], "idempotency_key": "source_retry:" + new_id()},
            )
        await w.adispatch(
            "meetings.resume",
            {"meeting_id": meeting["id"], "idempotency_key": "source_retry:" + new_id()},
        )
        return {"item": w.require_item("capture_sources", source["id"])}

    r["meetings.source_retry"] = source_retry

    def language(p: dict[str, Any]) -> dict[str, Any]:
        value = p.get("language", "auto")
        require(
            value == "auto"
            or re.fullmatch(r"[A-Za-z]{2,8}(?:-[A-Za-z0-9]{1,8})*", value) is not None,
            "invalid_language",
            "Language must be auto or a BCP-47 tag.",
            status=422,
        )
        item = w.require_item("meetings", p["meeting_id"])
        config = {
            **item["config_snapshot"],
            "output_language": value,
            "language_policy_revision": item["config_snapshot"].get("language_policy_revision", 0)
            + 1,
        }
        w.analysis_scheduler.policy_changed(item["id"])
        return {
            "item": w.put(
                "meetings",
                item["id"],
                {"config_snapshot": config, "policy_hash": fingerprint(config)},
                expected_revision=p.get("expected_revision"),
            )
        }

    r["language.set"] = language
