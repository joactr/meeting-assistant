from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime
from typing import TYPE_CHECKING, Any, cast
from zoneinfo import ZoneInfo

from meeting_assistant.application.jobs import requeue_job
from meeting_assistant.application.routing import output_language, task_policy
from meeting_assistant.application.transcripts import all_items
from meeting_assistant.domain.errors import AppError, require
from meeting_assistant.domain.model import fingerprint, new_id, now_ms
from meeting_assistant.domain.ports import CommandRegistry
from meeting_assistant.infrastructure.providers.contracts import ProviderError

if TYPE_CHECKING:
    from meeting_assistant.workspace import Workspace


def register_analysis(w: Workspace, r: CommandRegistry) -> None:
    async def generate(p: dict[str, Any]) -> dict[str, Any]:
        meeting = w.require_item("meetings", p["meeting_id"])
        task = p.get("task", p.get("kind", "summary"))
        require(
            task
            in (
                "summary",
                "actions",
                "topics",
                "artifacts",
                "briefings",
                "minutes",
                "memory",
                "cues",
            ),
            "invalid_task",
            "Unknown analysis task.",
            status=422,
        )
        if task == "briefings":
            return await w.adispatch("briefings.prepare", p)
        if task == "minutes":
            return await w.connected.notes.prepare(
                {
                    "meeting_id": meeting["id"],
                    "note_revision": meeting["note_revision"],
                    "transcript_revision": meeting["transcript_revision"],
                    **p,
                }
            )
        policy: dict[str, Any] | None = p.get("policy") or task_policy(w, task, meeting)
        require(
            w.inference is not None and isinstance(policy, dict) and bool(policy),
            "ai_unconfigured",
            "Choose and consent to an AI provider before generation. Deterministic exports remain available.",
            status=503,
        )
        job = w.queue_job(
            "analysis",
            {
                "task": task,
                "input_revision": meeting["transcript_revision"],
                "note_revision": meeting["note_revision"],
                "policy_hash": meeting["policy_hash"],
                "policy": policy,
            },
            meeting_id=meeting["id"],
            idempotency_key=p.get("idempotency_key")
            or f"analysis:{meeting['id']}:{task}:{meeting['transcript_revision']}:{meeting['note_revision']}:{meeting['policy_hash']}",
        )
        if job["status"] in ("failed", "cancelled"):
            # The deterministic key returns the earlier attempt; a retry must run it again.
            job = requeue_job(w, job)
        return {"job": job, "status": "accepted"}

    r["analysis.generate"] = generate

    def analysis_list(p: dict[str, Any]) -> dict[str, Any]:
        # Current results only: a regenerated task supersedes its earlier results.
        rows = w.connection.execute(
            "SELECT r.* FROM analysis_results r JOIN analysis_runs a ON a.id=r.run_id"
            " WHERE a.meeting_id=? AND r.state!='superseded' AND (? IS NULL OR r.kind=?)"
            " ORDER BY r.created_at,r.id",
            (p["meeting_id"], p.get("task") or None, p.get("task") or None),
        ).fetchall()
        return {"items": [w.decode(row) for row in rows]}

    r["analysis.list"] = analysis_list

    def analysis_status(p: dict[str, Any]) -> dict[str, Any]:
        # Latest activity per task; the finalize stages run analysis inline and record the tasks
        # that failed in stage_output, so they report too. `error` is the human message.
        latest: dict[str, dict[str, Any]] = {}
        for job in sorted(
            [
                *all_items(w, "jobs", {"meeting_id": p["meeting_id"], "kind": "analysis"}),
                *all_items(w, "jobs", {"meeting_id": p["meeting_id"], "kind": "finalize"}),
            ],
            key=lambda j: (j["updated_at"], j["created_at"]),
        ):
            if job["kind"] == "analysis":
                tasks = [job["payload"]["task"]]
            elif job["kind"] == "finalize" and job["stage"] in (
                "final_analysis",
                "minutes",
                "memory",
            ):
                tasks = (
                    ["summary", "actions", "topics", "artifacts"]
                    if job["stage"] == "final_analysis"
                    else [job["stage"]]
                )
            else:
                continue
            output = cast(dict[str, Any], job.get("stage_output") or {})
            soft = cast(dict[str, Any], output.get("failed") or {})
            for task in tasks:
                error: Any = soft.get(task) or job.get("error")
                failed = task in soft or job["status"] == "failed"
                detail = cast(dict[str, Any], error) if isinstance(error, dict) else None
                latest[task] = {
                    "task": task,
                    "status": "failed" if failed else job["status"],
                    "error": (detail.get("message") or detail.get("code"))
                    if detail is not None
                    else error,
                    "error_code": detail.get("code") if detail is not None else None,
                    "job_id": job["id"],
                }
        return {"items": list(latest.values())}

    r["analysis.status"] = analysis_status
    r["analysis.read"] = lambda p: {"item": w.require_item("analysis_results", p["id"])}
    r["analysis.promote"] = lambda p: promote_result(w, p["id"], p.get("expected_revision"))


def _speaker_fingerprint(w: Workspace, meeting_id: str, window_start_ms: int = 0) -> str:
    current_speakers = sorted(
        w.list("meeting_speakers", {"meeting_id": meeting_id}),
        key=lambda s: s["id"],
    )
    current_active = w.list("transcript_runs", {"meeting_id": meeting_id, "state": "active"})
    current_utterances = (
        all_items(w, "utterances", {"run_id": current_active[0]["id"]}) if current_active else []
    )
    return fingerprint(
        {
            "speakers": [
                (s["id"], s["revision"], s.get("person_id"), s.get("display_name"))
                for s in current_speakers
            ],
            "utterances": [
                (u["id"], u["speaker_revision"])
                for u in current_utterances
                if u["end_ms"] >= window_start_ms
            ],
        }
    )


def _inputs_match_run(w: Workspace, meeting: dict[str, Any], run: dict[str, Any]) -> bool:
    if (
        meeting["transcript_revision"] != run["input_revision"]
        or meeting["note_revision"] != run.get("note_revision", meeting["note_revision"])
        or meeting["policy_hash"] != run["policy_hash"]
    ):
        return False
    expected_speaker_fp = run.get("speaker_fingerprint")
    if expected_speaker_fp is not None:
        window_start_ms = int(run.get("window_start_ms", 0) or 0)
        if _speaker_fingerprint(w, meeting["id"], window_start_ms) != expected_speaker_fp:
            return False
    return True


async def execute_analysis(w: Workspace, job: dict[str, Any]) -> None:
    meeting = w.require_item("meetings", job["meeting_id"])
    payload = job["payload"]
    task = payload.get("task", "summary")

    active = w.list("transcript_runs", {"meeting_id": meeting["id"], "state": "active"})
    utterances = all_items(w, "utterances", {"run_id": active[0]["id"]}) if active else []
    utterances = [u for u in utterances if u["end_ms"] >= payload.get("window_start_ms", 0)]
    speakers = {
        speaker["id"]: speaker
        for speaker in w.list("meeting_speakers", {"meeting_id": meeting["id"]})
    }

    window_start_ms = int(payload.get("window_start_ms", 0) or 0)
    initial_speaker_fp = _speaker_fingerprint(w, meeting["id"], window_start_ms)
    run_id = new_id()
    run = w.put(
        "analysis_runs",
        run_id,
        {
            "meeting_id": meeting["id"],
            "task": task,
            # Revisions as of the evidence read below, so edits made while the job waited
            # in the queue do not discard the result.
            "input_revision": meeting["transcript_revision"],
            "note_revision": meeting["note_revision"],
            "speaker_fingerprint": initial_speaker_fp,
            "window_start_ms": window_start_ms,
            "watermark": payload["input_revision"],
            "policy_hash": payload.get("policy_hash", meeting["policy_hash"]),
            "status": "running",
            "prompt_version": "pending",
        },
    )
    evidence: list[dict[str, Any]] = []
    for utterance in utterances:
        speaker_ids = {
            a["speaker_id"]
            for a in w.list("speaker_assignments", {"utterance_id": utterance["id"]})
        }
        effective = speakers.get(next(iter(speaker_ids))) if len(speaker_ids) == 1 else None
        evidence.append(
            {
                "id": utterance["id"],
                "source_id": utterance["id"],
                "meeting_id": utterance["meeting_id"],
                "text": utterance["text"],
                "start_ms": utterance["start_ms"],
                "end_ms": utterance["end_ms"],
                "revision": utterance["text_revision"],
                "kind": "transcript",
                "detected_language": utterance.get("language"),
                "speaker_name": effective["display_name"]
                if effective and effective.get("person_id")
                else None,
            }
        )
    notes = all_items(w, "notes", {"meeting_id": meeting["id"]})
    evidence += [
        {
            "id": n["id"],
            "source_id": n["id"],
            "text": n["body_markdown"],
            "heading": n["heading"],
            "revision": n["revision"],
            "kind": "human_note",
        }
        for n in notes
    ]
    try:
        timezone = meeting["config_snapshot"].get(
            "timezone", w.require_item("workspace", "workspace")["default_timezone"]
        )
        local_date = (
            datetime.fromtimestamp(
                (meeting["started_at"] or meeting["created_at"]) / 1000, ZoneInfo(timezone)
            )
            .date()
            .isoformat()
        )
        assert w.inference is not None
        output = await w.inference.generate(
            task,
            evidence,
            payload.get("policy", meeting["config_snapshot"].get("ai_policy", {})),
            language=output_language(meeting),
            context={
                "meeting_id": meeting["id"],
                "meeting_local_date": local_date,
                "meeting_timezone": timezone,
                "resolved_people": [
                    speaker["display_name"]
                    for speaker in speakers.values()
                    if speaker.get("person_id")
                ],
                "note_revision": run["note_revision"],
                "important_moments": w.list("important_moments", {"meeting_id": meeting["id"]}),
            },
        )
        result = output.get("result", output)
        allowed = {item["id"] for item in evidence}

        def validate_refs(value: Any) -> None:
            if isinstance(value, dict):
                for key, child in cast(dict[str, Any], value).items():
                    if key in ("source_id", "utterance_id", "note_id") and child is not None:
                        require(
                            child in allowed,
                            "unknown_citation",
                            "Generated source references are outside selected evidence.",
                            status=422,
                        )
                    validate_refs(child)
            elif isinstance(value, list):
                for child in cast(list[Any], value):
                    validate_refs(child)

        validate_refs(result)
        with w.transaction():
            latest = w.require_item("analysis_runs", run_id)
            w.put(
                "analysis_runs",
                run_id,
                {
                    "status": "succeeded",
                    "prompt_version": output.get("prompt_version", "unknown"),
                    "provider_fingerprint": output.get("provider_fingerprint", ""),
                    "model_fingerprint": output.get("model_fingerprint", ""),
                },
                expected_revision=latest["revision"],
            )
            candidate = w.put(
                "analysis_results",
                new_id(),
                {
                    "run_id": run_id,
                    "kind": task,
                    "payload": result,
                    "state": "candidate",
                    "language": output_language(meeting),
                    "content_hash": fingerprint(result),
                    # What the result was written from, so a partial one says so.
                    "coverage": output.get("coverage"),
                },
            )
            latest_meeting = w.require_item("meetings", meeting["id"])
            if not _inputs_match_run(w, latest_meeting, run):
                w.put(
                    "analysis_results",
                    candidate["id"],
                    {"state": "superseded"},
                    expected_revision=candidate["revision"],
                )
                w.emit(
                    "analysis.superseded",
                    {"result_id": candidate["id"], "reason": "inputs_changed"},
                    meeting_id=meeting["id"],
                )
                if job["kind"] == "finalize":
                    # Live jobs regenerate on the next tick; a finished meeting must show Retry.
                    raise AppError(
                        "stale_analysis",
                        "The meeting changed while this was being generated. Retry to update it.",
                        status=409,
                    )
                return
            if task != "minutes":
                promote_result(w, candidate["id"], candidate["revision"])
    except Exception as exc:
        latest = w.require_item("analysis_runs", run_id)
        w.put(
            "analysis_runs",
            run_id,
            {
                "status": "failed",
                "error": exc.as_dict()
                if isinstance(exc, (AppError, ProviderError))
                else {"code": "provider_failed", "message": "Analysis failed."},
            },
            expected_revision=latest["revision"],
        )
        raise


def promote_result(w: Workspace, result_id: str, expected_revision: int | None) -> dict[str, Any]:
    with w.transaction():
        result = w.require_item("analysis_results", result_id)
        run = w.require_item("analysis_runs", result["run_id"])
        meeting = w.require_item("meetings", run["meeting_id"])
        require(
            _inputs_match_run(w, meeting, run),
            "stale_analysis",
            "Candidate inputs no longer match the current meeting.",
        )
        w.connection.execute(
            "UPDATE analysis_results SET state='superseded' WHERE kind=? AND state='promoted' AND run_id IN(SELECT id FROM analysis_runs WHERE meeting_id=?)",
            (result["kind"], meeting["id"]),
        )
        promoted = w.put(
            "analysis_results",
            result_id,
            {"state": "promoted", "promoted_at": now_ms()},
            expected_revision=expected_revision,
        )
        raw_payload: object = result["payload"]
        payload = cast(dict[str, Any], raw_payload)
        if result["kind"] == "actions":
            candidates: list[dict[str, Any]] = (
                payload.get("candidates", payload.get("actions", []))
                if isinstance(raw_payload, dict)
                else []
            )
            for action in candidates:
                references = action.get("source_refs", [])
                source = action.get(
                    "source_id",
                    action.get("utterance_id", references[0]["source_id"] if references else None),
                )
                description = str(action.get("description", "")).strip()
                require(
                    bool(description) and bool(source),
                    "unsupported_action",
                    "Actions require explicit description and source evidence.",
                    status=422,
                )
                assert source is not None
                evidence = w.get("utterances", source) or w.require_item("notes", source)
                require(
                    evidence["meeting_id"] == meeting["id"],
                    "source_scope",
                    "Action source belongs to another meeting.",
                    status=422,
                )
                origin = fingerprint(
                    {"description": " ".join(description.casefold().split()), "source": source}
                )
                existing = w.list(
                    "actions", {"meeting_id": meeting["id"], "stable_origin_key": origin}
                )
                data = {
                    "meeting_id": meeting["id"],
                    "stable_origin_key": origin,
                    "description": description,
                    "assignee_text": action.get("assignee"),
                    "due_date": action.get("due_date"),
                    "deadline_text": action.get("deadline_text"),
                    "priority": action.get("priority", "normal"),
                    "source_result_id": result_id,
                }
                if data["assignee_text"] and str(data["assignee_text"]).casefold() in (
                    "i",
                    "we",
                    "you",
                    "they",
                    "someone",
                    "tbd",
                    "yo",
                    "nosotros",
                ):
                    data["assignee_text"] = None
                if existing:
                    current = existing[0]
                    data = {
                        k: v for k, v in data.items() if k not in current.get("manual_fields", [])
                    }
                    item = w.put(
                        "actions", current["id"], data, expected_revision=current["revision"]
                    )
                else:
                    item = w.put("actions", new_id(), data)
                for reference in references or [{"source_id": source}]:
                    cited = w.get("utterances", reference["source_id"])
                    note = w.get("notes", reference["source_id"]) if cited is None else None
                    require(
                        (cited or note or {}).get("meeting_id") == meeting["id"],
                        "source_scope",
                        "Action citation belongs to another meeting.",
                        status=422,
                    )
                    assert cited is not None or note is not None
                    source_data = (
                        {
                            "utterance_id": cited["id"],
                            "source_revision": cited["text_revision"],
                            "start_ms": cited["start_ms"],
                            "end_ms": cited["end_ms"],
                            "quote_snapshot": cited["text"],
                        }
                        if cited
                        else {
                            "note_id": cast(dict[str, Any], note)["id"],
                            "source_revision": cast(dict[str, Any], note)["revision"],
                            "quote_snapshot": cast(dict[str, Any], note)["body_markdown"],
                        }
                    )
                    if not any(
                        (row.get("utterance_id") or row.get("note_id")) == reference["source_id"]
                        for row in w.list("entity_sources", {"action_id": item["id"]})
                    ):
                        w.put(
                            "entity_sources",
                            new_id(),
                            {"action_id": item["id"], "meeting_id": meeting["id"], **source_data},
                        )
        elif result["kind"] == "topics":
            w.connection.execute("DELETE FROM topics WHERE meeting_id=?", (meeting["id"],))
            topics: list[dict[str, Any]] = payload.get("topics", [])
            identities: dict[str, str] = {}
            require(
                len({topic["title"] for topic in topics}) == len(topics),
                "duplicate_topic_key",
                "Topic hierarchy needs unambiguous title keys.",
                status=422,
            )
            pending = list(topics)
            while pending:
                ready = [
                    topic
                    for topic in pending
                    if not topic.get("parent_key") or topic["parent_key"] in identities
                ]
                require(
                    bool(ready),
                    "invalid_topic_hierarchy",
                    "Topic parents are missing or cyclic.",
                    status=422,
                )
                for topic in ready:
                    item = w.put(
                        "topics",
                        new_id(),
                        {
                            "meeting_id": meeting["id"],
                            "parent_id": identities.get(topic["parent_key"])
                            if topic.get("parent_key") is not None
                            else None,
                            "title": topic["title"],
                            "start_ms": topic["start_ms"],
                            "end_ms": topic["end_ms"],
                            "sentiment": topic.get("sentiment"),
                            "result_id": result_id,
                        },
                    )
                    identities[topic["title"]] = item["id"]
                    pending.remove(topic)
        elif result["kind"] == "artifacts":
            for section, kind in (
                ("decisions", "decision"),
                ("risks", "risk"),
                ("milestones", "milestone"),
                ("deliverables", "deliverable"),
                ("follow_ups", "follow_up"),
            ):
                for value in payload.get(section, []):
                    references = value.get("source_refs", [])
                    origin = fingerprint(
                        {
                            "kind": kind,
                            "title": value["title"].casefold(),
                            "sources": sorted(ref["source_id"] for ref in references),
                        }
                    )
                    previous = w.list(
                        "artifacts", {"meeting_id": meeting["id"], "stable_origin_key": origin}
                    )
                    fields = {
                        "meeting_id": meeting["id"],
                        "project_id": meeting.get("project_id"),
                        "kind": kind,
                        "title": value["title"],
                        "status": value.get("status", "open"),
                        "owner_text": value.get("owner"),
                        "date": value.get("date"),
                        "payload": value,
                        "result_id": result_id,
                        "stable_origin_key": origin,
                    }
                    item = w.put(
                        "artifacts",
                        previous[0]["id"] if previous else new_id(),
                        fields,
                        expected_revision=previous[0]["revision"] if previous else None,
                    )
                    for ref in references:
                        utterance = w.get("utterances", ref["source_id"])
                        note = w.get("notes", ref["source_id"]) if utterance is None else None
                        require(
                            (utterance or note or {}).get("meeting_id") == meeting["id"],
                            "source_scope",
                            "Artifact citation belongs to another meeting.",
                            status=422,
                        )
                        source_fields: dict[str, Any]
                        if utterance is not None:
                            source_fields = {
                                "utterance_id": utterance["id"],
                                "source_revision": utterance["text_revision"],
                                "start_ms": ref.get("start_ms", utterance["start_ms"]),
                                "end_ms": ref.get("end_ms", utterance["end_ms"]),
                                "quote_snapshot": ref.get("quote", utterance["text"]),
                            }
                        else:
                            assert note is not None
                            source_fields = {
                                "note_id": note["id"],
                                "source_revision": note["revision"],
                                "quote_snapshot": ref.get("quote", note["body_markdown"]),
                            }
                        w.put(
                            "entity_sources",
                            new_id(),
                            {
                                "artifact_id": item["id"],
                                "meeting_id": meeting["id"],
                                **source_fields,
                            },
                        )
        elif result["kind"] == "cues":
            for cue in payload.get("cues", []):
                source_id = cue["source_refs"][0]["source_id"]
                utterance = w.get("utterances", source_id)
                note = w.get("notes", source_id) if utterance is None else None
                require(
                    (utterance or note or {}).get("meeting_id") == meeting["id"],
                    "source_scope",
                    "Cue source belongs to another meeting.",
                    status=422,
                )
                w.put(
                    "cues",
                    new_id(),
                    {
                        "meeting_id": meeting["id"],
                        "kind": cue["kind"],
                        "text": cue["text"],
                        "source_utterance_id": utterance["id"] if utterance is not None else None,
                        "source_note_id": note["id"] if note is not None else None,
                        "expires_at": now_ms() + 30000,
                    },
                )
        elif result["kind"] == "memory":
            text = "\n\n".join(
                section["heading"] + "\n" + section["body"]
                for section in payload.get("sections", [])
            )
            w.put(
                "memory_segments",
                new_id(),
                {
                    "project_id": meeting.get("project_id"),
                    "meeting_id": meeting["id"],
                    "result_id": result_id,
                    "input_revision": run["input_revision"],
                    "summary": text,
                },
            )
        elif result["kind"] == "briefings":
            w.put(
                "briefings",
                new_id(),
                {
                    "meeting_id": meeting["id"],
                    "project_id": meeting.get("project_id"),
                    "kind": "post" if meeting["state"] in ("processing", "complete") else "pre",
                    "scope_hash": fingerprint(
                        {
                            "project_id": meeting.get("project_id"),
                        }
                    ),
                    "input_fingerprint": fingerprint(
                        {
                            "transcript": run["input_revision"],
                            "notes": run["note_revision"],
                            "policy": run["policy_hash"],
                        }
                    ),
                    "result_id": result_id,
                },
            )

        def citation_refs(value: Any) -> Iterator[dict[str, Any]]:
            if isinstance(value, dict):
                if "source_id" in value:
                    yield cast(dict[str, Any], value)
                for child in cast(dict[str, Any], value).values():
                    yield from citation_refs(child)
            elif isinstance(value, list):
                for child in cast(list[Any], value):
                    yield from citation_refs(child)

        seen: set[str] = set()
        for ref in citation_refs(payload):
            source_id = ref["source_id"]
            if source_id in seen:
                continue
            seen.add(source_id)
            utterance = w.get("utterances", source_id)
            note = w.get("notes", source_id)
            if utterance or note:
                source = utterance or note
                assert source is not None
                w.put(
                    "citations",
                    new_id(),
                    {
                        "owner_result_id": result_id,
                        "meeting_id": source["meeting_id"],
                        "source_utterance_id": source_id if utterance else None,
                        "source_note_id": source_id if note else None,
                        "source_revision": source.get("text_revision", source["revision"]),
                        "start_ms": ref.get("start_ms"),
                        "end_ms": ref.get("end_ms"),
                        "quote_snapshot": ref.get(
                            "quote", source.get("text", source.get("body_markdown", ""))
                        ),
                    },
                )
        return {"item": promoted}
