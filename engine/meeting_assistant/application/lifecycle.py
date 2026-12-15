from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

from meeting_assistant.application.routing import task_policy
from meeting_assistant.application.transcripts import all_items
from meeting_assistant.domain.errors import require
from meeting_assistant.domain.model import new_id, now_ms
from meeting_assistant.domain.ports import CommandRegistry

if TYPE_CHECKING:
    from meeting_assistant.workspace import Workspace


def register_lifecycle(w: Workspace, r: CommandRegistry) -> None:
    def status(p: dict[str, Any]) -> dict[str, Any]:
        return {
            "item": {
                "protocol_major": 1,
                "build_id": w.build_id,
                "workspace_id": "workspace",
                "schema_version": w.connection.execute("PRAGMA user_version").fetchone()[0],
                "native_available": w.native_gateway is not None,
                "ai_configured": bool(task_policy(w, "summary")),
                "capabilities": {
                    "keyword_search": True,
                    "deterministic_export": True,
                    "capture": w.native_gateway is not None,
                },
                "active_meetings": w.active_meetings(),
                "shutdown_reservation": w.shutdown_reservation,
            }
        }

    r["workspace.status"] = status
    r["settings.get"] = lambda p: {"item": w.require_item("workspace_settings", "workspace")}

    def settings_save(p: dict[str, Any]) -> dict[str, Any]:
        settings = p.get("settings", p.get("nonsecret_settings", p.get("data", {})))
        require(
            isinstance(settings, dict),
            "invalid_settings",
            "Settings must be an object.",
            status=422,
        )
        if "retention_days" in settings:
            require(
                settings["retention_days"] in (1, 7, 30, None),
                "invalid_retention",
                "Retention must be 1, 7, 30 days or null.",
                status=422,
            )
        return {
            "item": w.put(
                "workspace_settings",
                "workspace",
                {"nonsecret_settings": {**w.settings(), **settings}},
                expected_revision=p.get("expected_revision"),
            )
        }

    r["settings.save"] = settings_save

    def preservation_watermarks() -> dict[str, Any]:
        return {
            row[0]: row[1]
            for row in w.connection.execute(
                "SELECT id,stop_watermark FROM meetings WHERE stop_watermark IS NOT NULL"
            )
        }

    def shutdown_prepare(p: dict[str, Any]) -> dict[str, Any]:
        active = w.active_meetings()
        reservation = {
            "reservation_id": new_id(),
            "blockers": [
                {"meeting_id": m["id"], "code": "capture_requires_preservation"} for m in active
            ],
            "preservation_watermarks": preservation_watermarks(),
            "safe_to_exit": not active,
        }
        w.shutdown_reservation = reservation
        return reservation

    r["shutdown.prepare"] = shutdown_prepare

    def shutdown_cancel(p: dict[str, Any]) -> dict[str, Any]:
        require(
            w.shutdown_reservation is not None
            and w.shutdown_reservation["reservation_id"] == p["reservation_id"],
            "reservation_conflict",
            "Shutdown reservation is not current.",
        )
        w.shutdown_reservation = None
        return {"cancelled": True}

    r["shutdown.cancel"] = shutdown_cancel

    def shutdown_commit(p: dict[str, Any]) -> dict[str, Any]:
        require(
            w.shutdown_reservation is not None
            and w.shutdown_reservation["reservation_id"] == p["reservation_id"],
            "reservation_conflict",
            "Shutdown reservation is not current.",
        )
        require(
            not w.active_meetings(),
            "shutdown_blocked",
            "Capture must be stopped and preserved before shutdown.",
        )
        w.connection.execute("PRAGMA wal_checkpoint(FULL)")
        w.shutdown_requested.set()
        return {
            "safe_to_exit": True,
            "reservation_id": p["reservation_id"],
            "preservation_watermarks": preservation_watermarks(),
        }

    r["shutdown.commit"] = shutdown_commit

    def events_snapshot(_p: dict[str, Any]) -> dict[str, Any]:
        snapshot = w.events()
        return {
            "items": all_items(w, "meetings"),
            "watermark": snapshot["watermark"],
            "workspace_epoch": snapshot["workspace_epoch"],
        }

    r["events.snapshot"] = events_snapshot

    def grant(p: dict[str, Any]) -> dict[str, Any]:
        from meeting_assistant.application.inference.policies import (
            canonicalize_consent_destination,
        )

        data = p.get("data", p)
        destination = canonicalize_consent_destination(w, data["destination_fingerprint"])
        return {
            "item": w.put(
                "consents",
                new_id(),
                {
                    "purpose": data["purpose"],
                    "destination_fingerprint": destination,
                    "data_classes": data["data_classes"],
                    "scope": data["scope"],
                    "accepted_at": now_ms(),
                    "policy_version": data.get("policy_version", "1"),
                },
            )
        }

    r["consents.grant"] = grant

    def revoke(p: dict[str, Any]) -> dict[str, Any]:
        with w.transaction():
            item = w.require_item("consents", cast(str, p["id"]))
            result = w.put(
                "consents",
                item["id"],
                {"revoked_at": now_ms()},
                expected_revision=p.get("expected_revision"),
            )
            w.connection.execute(
                "UPDATE jobs SET cancellation_requested=1,status=CASE WHEN status='queued' THEN 'cancelled' ELSE status END WHERE status IN('queued','running') AND kind IN('analysis','delivery','calendar_sync')"
            )
        if w.inference is not None:
            w.inference.cancel_destination(item.get("destination_fingerprint"))
        return {"item": result}

    r["consents.revoke"] = revoke
