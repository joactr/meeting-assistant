from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from meeting_assistant.transport.http import Authorization, create_app
from meeting_assistant.workspace import Workspace
from starlette.websockets import WebSocketDisconnect

TOKEN = "ab" * 32
READ_TOKEN = "cd" * 32


@pytest.fixture
def workspace(tmp_path: Path):
    w = Workspace(tmp_path / "workspace" / "workspace.sqlite3")
    try:
        yield w
    finally:
        w.close()


def _make_client(workspace: Workspace) -> tuple[TestClient, dict[str, str], dict[str, str]]:
    auth = Authorization(TOKEN)
    auth.grant(READ_TOKEN, {"read"})
    app = create_app(workspace, TOKEN, manage_lifespan=False, authorization=auth)
    return (
        TestClient(app),
        {"Authorization": "Bearer " + TOKEN},
        {"Authorization": "Bearer " + READ_TOKEN},
    )


def test_read_scoped_rest_endpoints_succeed_and_write_routes_fail(workspace: Workspace) -> None:
    meeting = workspace.dispatch("meetings.create", {"title": "Scope check", "source": "text"})[
        "item"
    ]
    workspace.dispatch(
        "transcript.ingest",
        {
            "meeting_id": meeting["id"],
            "provider_stream_id": "synthetic",
            "provider_result_id": "1",
            "start_ms": 0,
            "end_ms": 1000,
            "text": "Release readiness review",
            "is_final": True,
        },
    )
    client, _admin, read_headers = _make_client(workspace)
    with client:
        assert client.get("/api/v1/meetings", headers=read_headers).status_code == 200
        assert (
            client.get(f"/api/v1/meetings/{meeting['id']}", headers=read_headers).status_code == 200
        )
        assert (
            client.get(
                f"/api/v1/meetings/{meeting['id']}/transcript", headers=read_headers
            ).status_code
            == 200
        )
        assert client.get("/api/v1/jobs", headers=read_headers).status_code == 200
        assert (
            client.get(
                "/api/v1/search?query=Release&mode=keyword", headers=read_headers
            ).status_code
            == 200
        )
        # Write REST routes remain forbidden for read-only tokens.
        assert (
            client.post(
                "/api/v1/meetings", json={"title": "Denied"}, headers=read_headers
            ).status_code
            == 403
        )
        assert (
            client.patch(
                f"/api/v1/meetings/{meeting['id']}",
                json={"changes": {"title": "Denied"}},
                headers={**read_headers, "If-Match": str(meeting["revision"])},
            ).status_code
            == 403
        )
        assert (
            client.post("/api/v1/ask", json={"query": "Release"}, headers=read_headers).status_code
            == 403
        )


def test_rest_query_params_decode_limit_and_list_fields(workspace: Workspace) -> None:
    m1 = workspace.dispatch("meetings.create", {"title": "First", "source": "text"})["item"]
    m2 = workspace.dispatch("meetings.create", {"title": "Second", "source": "text"})["item"]
    workspace.dispatch(
        "transcript.ingest",
        {
            "meeting_id": m1["id"],
            "provider_stream_id": "s",
            "provider_result_id": "1",
            "start_ms": 0,
            "end_ms": 500,
            "text": "alpha keyword match",
            "is_final": True,
        },
    )
    workspace.dispatch(
        "transcript.ingest",
        {
            "meeting_id": m2["id"],
            "provider_stream_id": "s",
            "provider_result_id": "2",
            "start_ms": 0,
            "end_ms": 500,
            "text": "alpha keyword match",
            "is_final": True,
        },
    )
    client, _admin, read_headers = _make_client(workspace)
    with client:
        meetings_resp = client.get("/api/v1/meetings?limit=20", headers=read_headers)
        assert meetings_resp.status_code == 200
        assert len(meetings_resp.json()["items"]) == 2

        one_meeting = client.get("/api/v1/meetings?limit=1", headers=read_headers)
        assert one_meeting.status_code == 200
        assert len(one_meeting.json()["items"]) == 1

        bad_limit = client.get("/api/v1/meetings?limit=notanint", headers=read_headers)
        assert bad_limit.status_code == 422

        transcript_resp = client.get(
            f"/api/v1/meetings/{m1['id']}/transcript?limit=20", headers=read_headers
        )
        assert transcript_resp.status_code == 200
        assert len(transcript_resp.json()["items"]) == 1

        search_resp = client.get(
            f"/api/v1/search?query=alpha&mode=keyword&limit=20&meeting_ids={m1['id']}&meeting_ids={m2['id']}",
            headers=read_headers,
        )
        assert search_resp.status_code == 200
        assert {item["meeting_id"] for item in search_resp.json()["items"]} == {
            m1["id"],
            m2["id"],
        }


def test_ask_stream_rejects_private_fields_and_invalid_payload(workspace: Workspace) -> None:
    client, admin_headers, _read = _make_client(workspace)
    with client:
        private_resp = client.post(
            "/api/v1/ask/stream",
            json={"query": "status", "_trusted_path": "/etc/passwd"},
            headers=admin_headers,
        )
        assert private_resp.status_code == 403
        assert private_resp.json()["code"] == "private_field"

        invalid_resp = client.post(
            "/api/v1/ask/stream",
            json={"limit": "not-an-int"},
            headers=admin_headers,
        )
        assert invalid_resp.status_code == 422
        assert invalid_resp.json()["code"] == "validation_error"

        non_object_resp = client.post(
            "/api/v1/ask/stream",
            json=["not", "an", "object"],
            headers=admin_headers,
        )
        assert non_object_resp.status_code == 422
        assert non_object_resp.json()["code"] == "invalid_payload"


def test_events_resync_frame_for_retention_gap_and_cursor_ahead(workspace: Workspace) -> None:
    for i in range(5):
        workspace.emit("test.event", {"n": i})
    watermark = workspace.events()["watermark"]
    assert watermark >= 5
    # Prune earliest events to create a retention gap for cursor=1.
    with workspace.transaction():
        workspace.connection.execute("DELETE FROM outbox_events WHERE seq <= ?", (watermark - 2,))

    epoch = workspace.workspace_epoch()
    assert epoch
    client, _admin, read_headers = _make_client(workspace)
    with client:
        with client.websocket_connect("/api/v1/events?after_seq=1", headers=read_headers) as ws:
            frame = ws.receive_json()
            assert frame == {
                "protocol_version": 1,
                "type": "resync_required",
                "watermark": watermark,
                "reason": "retention_gap",
                "workspace_epoch": epoch,
            }
            with pytest.raises(WebSocketDisconnect) as exc_info:
                ws.receive_json()
            assert exc_info.value.code == 4009

        ahead = watermark + 50
        with client.websocket_connect(
            f"/api/v1/events?after_seq={ahead}", headers=read_headers
        ) as ws:
            frame = ws.receive_json()
            assert frame == {
                "protocol_version": 1,
                "type": "resync_required",
                "watermark": watermark,
                "reason": "cursor_ahead",
                "workspace_epoch": epoch,
            }
            with pytest.raises(WebSocketDisconnect) as exc_info:
                ws.receive_json()
            assert exc_info.value.code == 4009

        with client.websocket_connect(
            f"/api/v1/events?after_seq={watermark}&workspace_epoch=stale-epoch-id",
            headers=read_headers,
        ) as ws:
            frame = ws.receive_json()
            assert frame == {
                "protocol_version": 1,
                "type": "resync_required",
                "watermark": watermark,
                "reason": "workspace_replaced",
                "workspace_epoch": epoch,
            }
            with pytest.raises(WebSocketDisconnect) as exc_info:
                ws.receive_json()
            assert exc_info.value.code == 4009


def test_live_events_do_not_overtake_durable_backlog_beyond_200(workspace: Workspace) -> None:
    meeting = workspace.dispatch("meetings.create", {"title": "Backlog", "source": "text"})["item"]
    start_watermark = workspace.events()["watermark"]
    with workspace.transaction():
        for i in range(250):
            workspace.emit("test.durable", {"index": i}, meeting_id=meeting["id"])
    final_watermark = workspace.events()["watermark"]
    assert final_watermark - start_watermark >= 250

    orig_subscribe = workspace.subscribe_live

    def subscribe_and_emit_live() -> asyncio.Queue[dict[str, Any]]:
        queue = orig_subscribe()
        workspace.emit_live(
            "transcript.interim",
            {"text": "live caption"},
            meeting_id=meeting["id"],
        )
        return queue

    workspace.subscribe_live = subscribe_and_emit_live  # type: ignore[method-assign]

    client, _admin, read_headers = _make_client(workspace)
    received: list[dict[str, Any]] = []
    with client:
        with client.websocket_connect(
            f"/api/v1/events?after_seq={start_watermark}&meeting_id={meeting['id']}",
            headers=read_headers,
        ) as ws:
            for _ in range(251):
                received.append(ws.receive_json())

    live_indices = [idx for idx, ev in enumerate(received) if ev["type"] == "transcript.interim"]
    assert live_indices == [250]
    durable_seqs = [ev["seq"] for ev in received[:250]]
    assert durable_seqs == sorted(durable_seqs)
    assert durable_seqs[-1] == final_watermark
    assert received[250]["seq"] == final_watermark


def test_idle_websocket_disconnect_unsubscribes_promptly(workspace: Workspace) -> None:
    watermark = workspace.events()["watermark"]
    client, _admin, read_headers = _make_client(workspace)
    with client:
        with client.websocket_connect(
            f"/api/v1/events?after_seq={watermark}", headers=read_headers
        ):
            assert len(workspace._live_subscribers) == 1
        deadline = time.monotonic() + 2.0
        while workspace._live_subscribers and time.monotonic() < deadline:
            time.sleep(0.02)
        assert len(workspace._live_subscribers) == 0


def test_deferred_live_frame_beyond_watermark_does_not_starve_event_loop(
    workspace: Workspace,
) -> None:
    meeting = workspace.dispatch("meetings.create", {"title": "Pre-restore", "source": "text"})[
        "item"
    ]
    watermark = workspace.events()["watermark"]
    orig_subscribe = workspace.subscribe_live

    def subscribe_with_stale_high_seq() -> asyncio.Queue[dict[str, Any]]:
        queue = orig_subscribe()
        # Simulate a live frame emitted before a restore whose seq exceeds the restored watermark.
        queue.put_nowait(
            {
                "protocol_version": 1,
                "seq": watermark + 500,
                "event_id": "stale-pre-restore-frame",
                "type": "transcript.interim",
                "meeting_id": meeting["id"],
                "entity_id": None,
                "revision": None,
                "occurred_at_ms": 0,
                "data": {"text": "stale"},
            }
        )
        return queue

    workspace.subscribe_live = subscribe_with_stale_high_seq  # type: ignore[method-assign]
    client, _admin, read_headers = _make_client(workspace)
    with client:
        with client.websocket_connect(
            f"/api/v1/events?after_seq={watermark}", headers=read_headers
        ):
            assert len(workspace._live_subscribers) == 1
        deadline = time.monotonic() + 2.0
        while workspace._live_subscribers and time.monotonic() < deadline:
            time.sleep(0.02)
        assert len(workspace._live_subscribers) == 0


def test_workspace_epoch_rotates_on_restore_and_events_carry_epoch(
    workspace: Workspace, tmp_path: Path
) -> None:
    initial_epoch = workspace.workspace_epoch()
    assert initial_epoch
    backup_path = tmp_path / "epoch-backup.zip"

    asyncio.run(
        workspace.adispatch(
            "backup.create",
            {"_output_path": str(backup_path), "plain_warning_accepted": True},
        )
    )
    workspace.emit("test.before_restore", {"n": 1})

    client, _admin, read_headers = _make_client(workspace)
    with client:
        with client.websocket_connect(
            f"/api/v1/events?after_seq=0&workspace_epoch={initial_epoch}", headers=read_headers
        ) as ws:
            ev = ws.receive_json()
            assert ev["workspace_epoch"] == initial_epoch

        # Restore replaces the DB and must rotate the workspace epoch even though the backup
        # originally held `initial_epoch`.
        restore_result = asyncio.run(
            workspace.adispatch("backup.restore", {"_trusted_path": str(backup_path)})
        )
        assert restore_result["activated"] is True
        restored_epoch = workspace.workspace_epoch()
        assert restored_epoch != initial_epoch

        # Reconnecting with the old epoch triggers resync_required(workspace_replaced) even if
        # after_seq <= restored watermark.
        with client.websocket_connect(
            f"/api/v1/events?after_seq=0&workspace_epoch={initial_epoch}", headers=read_headers
        ) as ws:
            frame = ws.receive_json()
            assert frame["type"] == "resync_required"
            assert frame["reason"] == "workspace_replaced"
            assert frame["workspace_epoch"] == restored_epoch
            with pytest.raises(WebSocketDisconnect) as exc_info:
                ws.receive_json()
            assert exc_info.value.code == 4009

        # Snapshot also reports the new workspace epoch.
        snap = workspace.dispatch("events.snapshot", {})
        assert snap["workspace_epoch"] == restored_epoch
