from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

from meeting_assistant.application.transcripts import all_items
from meeting_assistant.domain.model import new_id, now_ms
from meeting_assistant.domain.ports import CommandRegistry

if TYPE_CHECKING:
    from meeting_assistant.workspace import Workspace


def requeue_job(w: Workspace, job: dict[str, Any]) -> dict[str, Any]:
    updates: dict[str, Any] = {
        "status": "queued",
        "available_at": now_ms(),
        "error": None,
        "cancellation_requested": 0,
    }
    if job["kind"] == "retranscribe":
        payload = dict(job.get("payload") or {})
        existing = w.get("transcript_runs", payload.get("run_id", ""))
        if existing is None or existing["meeting_id"] != job["meeting_id"]:
            from meeting_assistant.application.transcripts import (
                active_run,
                transcript_source_watermark,
            )

            meeting = w.require_item("meetings", job["meeting_id"])
            media_ids = list(payload.get("media_ids", []))
            watermark = transcript_source_watermark(w, meeting["id"], media_ids)
            run = w.put(
                "transcript_runs",
                new_id(),
                {
                    "meeting_id": meeting["id"],
                    "source": "retranscribe",
                    "state": "candidate",
                    "parent_run_id": active_run(w, meeting["id"])["id"],
                    "language_policy": payload.get("language") or "auto",
                    "input_revision": meeting["transcript_revision"],
                    "source_watermark": watermark,
                    "media_ids": media_ids,
                    "requested_range": {
                        "start_ms": payload.get("start_ms"),
                        "end_ms": payload.get("end_ms"),
                    },
                },
            )
            payload["run_id"] = run["id"]
            payload["input_revision"] = meeting["transcript_revision"]
            updates["payload"] = payload
    return w.put(
        "jobs",
        job["id"],
        updates,
        expected_revision=job["revision"],
    )


def register_jobs(w: Workspace, r: CommandRegistry) -> None:
    def retry(p: dict[str, Any]) -> dict[str, Any]:
        mid = p.get("meeting_id", p.get("id"))
        jobs = (
            list(
                {
                    (j["kind"], j["stage"]): j for j in all_items(w, "jobs", {"meeting_id": mid})
                }.values()
            )
            if mid
            else [w.require_item("jobs", p["job_id"])]
        )
        selected: list[dict[str, Any]] = []
        with w.transaction():
            for job in jobs:
                # A finalize AI stage that recorded failed tasks succeeded as a job but still
                # needs a rerun; Retry offers it, so it must not be a silent no-op.
                output = cast(dict[str, Any], job.get("stage_output") or {})
                soft_failed = job["status"] == "succeeded" and bool(output.get("failed"))
                if (job["status"] in ("failed", "cancelled") or soft_failed) and (
                    not p.get("stage") or p["stage"] == job["stage"]
                ):
                    selected.append(requeue_job(w, job))
            if mid:
                item = w.require_item("meetings", mid)
                if selected and item["state"] == "attention_required":
                    w.put(
                        "meetings", mid, {"state": "processing"}, expected_revision=item["revision"]
                    )
        return {"items": selected}

    r["meetings.retry"] = retry
    r["jobs.retry"] = retry
    r["meetings.finalization"] = lambda p: {
        "items": w.list(
            "jobs", {"meeting_id": p.get("meeting_id", p.get("id")), "kind": "finalize"}
        )
    }
    r["jobs.list"] = lambda p: {"items": w.list("jobs", p.get("filters", {}), limit=200)}
    r["jobs.attention"] = lambda p: {
        "items": w.list("jobs", {"status": "failed"}, limit=200),
        "meetings": [
            m
            for (mid,) in w.connection.execute(
                "SELECT id FROM meetings WHERE state IN('attention_required','interrupted')"
            ).fetchall()
            if (m := w.get("meetings", mid))
        ],
    }

    def cancel_job(p: dict[str, Any]) -> dict[str, Any]:
        with w.transaction():
            job = w.require_item("jobs", cast(str, p.get("id", p.get("job_id"))))
            item = w.put(
                "jobs",
                job["id"],
                {
                    "cancellation_requested": 1,
                    "status": "cancelled" if job["status"] == "queued" else job["status"],
                },
                expected_revision=p.get("expected_revision", job["revision"]),
            )
            if job["kind"] == "retranscribe" and job["status"] == "queued":
                run = w.get("transcript_runs", job["payload"].get("run_id", ""))
                if (
                    run
                    and run["meeting_id"] == job["meeting_id"]
                    and run["state"] == "candidate"
                    and not run.get("completed_at")
                ):
                    w.delete("transcript_runs", run["id"], expected_revision=run["revision"])
            w.cancel_active_job(job["id"])
        return {"item": item}

    r["jobs.cancel"] = cancel_job
