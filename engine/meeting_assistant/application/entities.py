from __future__ import annotations

from collections.abc import Awaitable
from typing import TYPE_CHECKING, Any, cast

from meeting_assistant.application.transcripts import all_items
from meeting_assistant.domain.errors import require
from meeting_assistant.domain.model import new_id, now_ms
from meeting_assistant.domain.ports import CommandRegistry

if TYPE_CHECKING:
    from meeting_assistant.workspace import Workspace

EDITABLE = frozenset(
    {
        "projects",
        "actions",
        "important_moments",
        "questions",
        "people",
        "provider_connections",
        "model_profiles",
        "task_policies",
        "vocabulary_terms",
        "integration_connections",
    }
)
READABLE = EDITABLE | {
    "consents",
    "notes",
    "meetings",
    "utterances",
    "transcript_runs",
    "meeting_speakers",
    "analysis_runs",
    "analysis_results",
    "jobs",
    "media_segments",
    "memory_segments",
    "briefings",
    "topics",
    "artifacts",
    "capture_sources",
    "timeline_gaps",
    "voice_profiles",
    "installed_artifacts",
}


def register_entities(w: Workspace, r: CommandRegistry) -> None:
    def entity_list(p: dict[str, Any]) -> dict[str, Any]:
        require(
            p["collection"] in READABLE,
            "collection_forbidden",
            "This collection is not publicly readable.",
            status=403,
        )
        limit = min(int(p.get("limit", 50)), 200)
        offset = int(p.get("offset", 0))
        items = w.list(
            p["collection"],
            p.get("filters", {}),
            limit=limit,
            offset=offset,
        )
        has_more = len(items) == limit and bool(
            w.list(
                p["collection"],
                p.get("filters", {}),
                limit=1,
                offset=offset + limit,
            )
        )
        return {
            "items": items,
            "has_more": has_more,
            "next_offset": offset + len(items) if has_more else None,
        }

    r["entity.list"] = entity_list

    def entity_get(p: dict[str, Any]) -> dict[str, Any]:
        require(
            p["collection"] in READABLE,
            "collection_forbidden",
            "This collection is not publicly readable.",
            status=403,
        )
        return {"item": w.require_item(p["collection"], p["id"])}

    r["entity.get"] = entity_get

    def mutate(p: dict[str, Any], op: str) -> dict[str, Any] | Awaitable[dict[str, Any]]:
        collection = p["collection"]
        require(
            collection in EDITABLE,
            "collection_forbidden",
            "This resource requires a dedicated workflow.",
            status=403,
        )
        entity_id = p.get("id") or new_id()
        data = p.get("changes", p.get("data", {}))
        if collection == "provider_connections" and op != "delete":
            from meeting_assistant.application.inference.policies import (
                canonical_connection_fields,
            )

            existing_conn = w.get("provider_connections", entity_id) if op == "update" else None
            if (
                op == "update"
                and existing_conn is not None
                and existing_conn.get("enabled") is False
                and "enabled" not in data
                and (
                    ("endpoint" in data and data.get("endpoint") is not None)
                    or ("secret_ref" in data and data.get("secret_ref") is not None)
                )
            ):
                data = {**data, "enabled": True}
            data = canonical_connection_fields(data, existing=existing_conn)
        if collection == "actions":
            if op == "create":
                data = {"stable_origin_key": "manual:" + entity_id, **data}
            else:
                old = w.require_item(collection, entity_id)
                data = {
                    **data,
                    "manual_fields": sorted(set(old.get("manual_fields", [])) | set(data)),
                }
        if collection == "voice_profiles":
            require(
                p.get("consent") is True,
                "consent_required",
                "Voice profile storage requires explicit biometric consent.",
                status=403,
            )
        if collection == "vocabulary_terms":
            data = {**data, "normalized_term": str(data.get("term", "")).casefold().strip()}
        if collection == "task_policies" and op == "create":
            require(
                not any(
                    x["task"] == data.get("task") and x.get("project_id") == data.get("project_id")
                    for x in w.list("task_policies")
                ),
                "invalid_input",
                "A route for this task already exists. Edit it instead.",
                status=409,
            )
        if op == "delete":
            stale_secret_ref: str | None = None
            with w.transaction():
                profiles = (
                    w.connection.execute(
                        "SELECT id,vector_object_ref FROM voice_profiles WHERE person_id=?",
                        (entity_id,),
                    ).fetchall()
                    if collection == "people"
                    else []
                )
                before = (
                    w.get(collection, entity_id)
                    if collection in ("provider_connections", "model_profiles")
                    else None
                )
                result = w.delete(
                    collection, entity_id, expected_revision=cast(int, p.get("expected_revision"))
                )
                w.purge_objects([v[1] for v in profiles], *(v[0] for v in profiles))
                if collection == "provider_connections" and before:
                    stale_secret_ref = before.get("secret_ref")
                elif collection == "model_profiles" and before and before.get("connection_id"):
                    connection_id = before["connection_id"]
                    remaining = w.connection.execute(
                        "SELECT 1 FROM model_profiles WHERE connection_id=? LIMIT 1",
                        (connection_id,),
                    ).fetchone()
                    if remaining is None:
                        connection = w.get("provider_connections", connection_id)
                        if connection and connection.get("secret_ref"):
                            stale_secret_ref = connection["secret_ref"]
                            w.put(
                                "provider_connections",
                                connection_id,
                                {"secret_ref": None, "auth_kind": "none"},
                                expected_revision=connection["revision"],
                            )
            if stale_secret_ref:
                pending = w.schedule_delete_secret(stale_secret_ref)
                if pending is not None:

                    async def _finish_delete(
                        coro: Awaitable[bool] = pending, res: dict[str, Any] = result
                    ) -> dict[str, Any]:
                        await coro
                        return res

                    return _finish_delete()
            return result
        stale_secret_ref = None
        with w.transaction():
            if collection == "provider_connections" and op == "update":
                previous = w.get("provider_connections", entity_id)
                if (
                    previous
                    and previous.get("secret_ref")
                    and "secret_ref" in data
                    and data.get("secret_ref") != previous.get("secret_ref")
                ):
                    stale_secret_ref = previous["secret_ref"]
            result = w.put(
                collection, entity_id, data, expected_revision=p.get("expected_revision")
            )
            if collection == "important_moments" and result.get("meeting_id"):
                w.invalidate(result["meeting_id"], notes=False)
        if stale_secret_ref:
            pending = w.schedule_delete_secret(stale_secret_ref)
            if pending is not None:

                async def _finish_update(
                    coro: Awaitable[bool] = pending, res: dict[str, Any] = result
                ) -> dict[str, Any]:
                    await coro
                    return {"item": res}

                return _finish_update()
        return {"item": result}

    for op in ("create", "update", "delete"):
        r["entity." + op] = lambda p, op=op: mutate(p, op)
    for prefix, collection in (
        ("projects", "projects"),
        ("actions", "actions"),
        ("moments", "important_moments"),
        ("questions", "questions"),
        ("people", "people"),
        ("voice_profiles", "voice_profiles"),
        ("consents", "consents"),
        ("media", "media_segments"),
    ):
        r[prefix + ".list"] = lambda p, c=collection: {
            "items": w.list(
                c,
                {
                    **p.get("filters", {}),
                    **({"meeting_id": p["meeting_id"]} if p.get("meeting_id") else {}),
                },
                limit=min(int(p.get("limit", 50)), 200),
            )
        }
        for op in ("create", "update", "delete"):
            if collection in EDITABLE:
                r[prefix + "." + op] = lambda p, c=collection, op=op: mutate(
                    {
                        **p,
                        "collection": c,
                        "data": p.get(
                            "data",
                            {
                                k: v
                                for k, v in p.items()
                                if k
                                not in ("expected_revision", "id", "changes", "idempotency_key")
                            },
                        ),
                    },
                    op,
                )
    r["projects.archive"] = lambda p: {
        "item": w.put(
            "projects",
            p["id"],
            {"archived_at": now_ms()},
            expected_revision=p.get("expected_revision"),
        )
    }

    def clear_actions(p: dict[str, Any]) -> dict[str, Any]:
        require(
            p.get("confirm") is True,
            "confirmation_required",
            "Confirm clearing actions.",
            status=422,
        )
        with w.transaction():
            commands: list[dict[str, Any]] = []
            for action in all_items(w, "actions", {"meeting_id": p["meeting_id"]}):
                updated = w.put(
                    "actions",
                    action["id"],
                    {
                        "status": "dismissed",
                        "manual_fields": sorted(set(action["manual_fields"]) | {"status"}),
                    },
                    expected_revision=action["revision"],
                )
                commands.append(
                    {
                        "collection": "actions",
                        "id": action["id"],
                        "expected_revision": updated["revision"],
                        "changes": {
                            "status": action["status"],
                            "manual_fields": action["manual_fields"],
                        },
                    }
                )
            undo = w.put(
                "undo_commands",
                new_id(),
                {
                    "entity_scope": p["meeting_id"],
                    "expected_revision": 0,
                    "inverse_patch": commands,
                    "expires_at": now_ms() + 600000,
                },
            )
            w.connection.execute(
                "DELETE FROM undo_commands WHERE id NOT IN(SELECT id FROM undo_commands ORDER BY created_at DESC LIMIT 20)"
            )
            return {"count": len(commands), "undo_id": undo["id"]}

    r["actions.clear"] = clear_actions

    def undo(p: dict[str, Any]) -> dict[str, Any]:
        with w.transaction():
            command = w.require_item("undo_commands", cast(str, p.get("id", p.get("undo_id"))))
            require(
                command["expires_at"] >= now_ms() and command.get("applied_at") is None,
                "undo_expired",
                "Undo is expired or already applied.",
            )
            items = [
                w.put(
                    c["collection"], c["id"], c["changes"], expected_revision=c["expected_revision"]
                )
                for c in command["inverse_patch"]
            ]
            w.put(
                "undo_commands",
                command["id"],
                {"applied_at": now_ms()},
                expected_revision=command["revision"],
            )
            return {"items": items}

    r["undo.apply"] = undo

    def followups(p: dict[str, Any]) -> dict[str, Any]:
        from meeting_assistant.application.retrieval import date_bounds, paginate

        items = [
            {**i, "kind": kind}
            for collection, kind in (("actions", "action"), ("important_moments", "moment"))
            for i in all_items(
                w, collection, {"meeting_id": p["meeting_id"]} if p.get("meeting_id") else None
            )
        ]
        for key in ("status", "priority"):
            if p.get(key):
                items = [i for i in items if i.get(key) == p[key]]
        if not p.get("status"):
            items = [i for i in items if i.get("status") != "dismissed"]
        if p.get("assignee"):
            needle = str(p["assignee"]).strip().casefold()
            items = [
                i
                for i in items
                if needle in str(i.get("assignee_text") or i.get("assignee") or "").casefold()
            ]
        if p.get("project_id"):
            in_project = {
                row[0]
                for row in w.connection.execute(
                    "SELECT id FROM meetings WHERE project_id=?", (p["project_id"],)
                )
            }
            items = [i for i in items if i.get("meeting_id") in in_project]
        after, before = date_bounds(p)
        items = [
            i
            for i in items
            if (after is None or int(i["created_at"]) >= after)
            and (before is None or int(i["created_at"]) <= before)
        ]
        today = __import__("datetime").date.today().isoformat()
        order = {"open": 1, "in_progress": 2, "done": 3, "dismissed": 4}
        return paginate(
            items,
            p,
            sort_key=lambda i: (
                0
                if i.get("status") == "open" and i.get("due_date") and i["due_date"] < today
                else order.get(i.get("status", "open"), 1),
                i.get("due_date") or "9999",
                i["id"],
            ),
        )

    r["followups.list"] = followups
