from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import secrets
from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlsplit

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from meeting_assistant.domain.errors import AppError, require
from meeting_assistant.domain.model import canonical
from meeting_assistant.domain.ports import JSONDocument
from pydantic import ValidationError
from starlette.types import ASGIApp, Message, Receive, Scope, Send

if TYPE_CHECKING:
    from meeting_assistant.workspace import Workspace

PRIVATE_OPERATIONS = frozenset(
    {
        "meetings.acknowledge",
        "capture.utterance",
        "capture.partial",
        "capture.source_event",
        "capture.gap",
        "media.commit",
        "job.media_import",
        "job.retranscribe",
        "job.embedding_index",
        "job.memory_compress",
    }
)
READ_SUFFIXES = (
    ".list",
    ".get",
    ".read",
    ".history",
    ".inbox",
    ".status",
    ".descriptors",
    ".capabilities",
    ".events",
    ".attention",
    ".snapshot",
    ".analytics",
    ".diff",
    ".preview",
)


class Authorization:
    def __init__(self, token: str, *, allowed_origins: set[str] | None = None) -> None:
        require(
            len(token) >= 64,
            "weak_token",
            "Engine requires a random 256-bit launch token.",
            status=422,
        )
        self.tokens = {
            hashlib.sha256(token.encode()).digest(): frozenset(
                {"host", "read", "write", "diagnostics", "files"}
            )
        }
        self.allowed_origins = allowed_origins or set()

    def grant(self, token: str, scopes: set[str]) -> None:
        require(
            scopes <= {"read", "write", "diagnostics", "files"},
            "invalid_scope",
            "Public grants cannot acquire native host authority.",
            status=422,
        )
        self.tokens[hashlib.sha256(token.encode()).digest()] = frozenset(scopes)

    def authenticate(
        self, headers: Mapping[str, str], client: str | None, operation: str
    ) -> frozenset[str]:
        require(
            client in ("127.0.0.1", "::1", "testclient"),
            "remote_client",
            "Only loopback clients are accepted.",
            status=403,
        )
        host = headers.get("host", "")
        parsed = urlsplit("//" + host)
        require(
            parsed.hostname in ("127.0.0.1", "localhost", "::1", "testserver"),
            "invalid_host",
            "Host must identify this loopback engine.",
            status=403,
        )
        origin = headers.get("origin")
        require(
            origin is None or origin in self.allowed_origins,
            "origin_rejected",
            "Browser origins cannot access the local engine.",
            status=403,
        )
        authorization = headers.get("authorization", "")
        require(
            authorization.startswith("Bearer "),
            "unauthorized",
            "A bearer capability token is required.",
            status=401,
        )
        supplied = hashlib.sha256(authorization[7:].encode()).digest()
        scopes = None
        for digest, grant in self.tokens.items():
            if secrets.compare_digest(digest, supplied):
                scopes = grant
        require(
            scopes is not None,
            "unauthorized",
            "Bearer capability is invalid or revoked.",
            status=401,
        )
        assert scopes is not None
        required = (
            "host"
            if operation in PRIVATE_OPERATIONS
            else "diagnostics"
            if operation == "diagnostics" or operation.startswith("diagnostics.")
            else "files"
            if operation.startswith(("backup.", "legacy.", "media.import", "media.retranscribe"))
            else "read"
            if operation.endswith(READ_SUFFIXES) or operation in ("search.query", "events")
            else "write"
        )
        require(
            required in scopes,
            "scope_forbidden",
            "This capability does not permit the requested operation.",
            status=403,
            details={"required_scope": required},
        )
        return scopes


def _resolve_http_operation(method: str, path: str) -> str:
    if "/commands/" in path:
        return path.split("/commands/", 1)[1]
    normalized = path.rstrip("/")
    if normalized == "/api/v1/diagnostics":
        return "diagnostics"
    if normalized == "/api/v1/meetings":
        return "meetings.list" if method == "GET" else "meetings.create"
    if normalized.startswith("/api/v1/meetings/"):
        parts = normalized[len("/api/v1/meetings/") :].split("/")
        if len(parts) == 1 and parts[0]:
            if method == "GET":
                return "meetings.get"
            if method == "PATCH":
                return "meetings.update"
            if method == "DELETE":
                return "meetings.delete"
        if len(parts) == 2 and parts[0]:
            if method == "GET" and parts[1] == "transcript":
                return "transcript.list"
            if method == "POST":
                return "meetings." + parts[1]
    if normalized == "/api/v1/jobs" and method == "GET":
        return "jobs.list"
    if normalized == "/api/v1/search" and method == "GET":
        return "search.query"
    if normalized in ("/api/v1/ask", "/api/v1/ask/stream") and method == "POST":
        return "ask.query"
    return normalized.rsplit("/", 1)[-1]


def _decode_query_params(
    request: Request,
    *,
    int_fields: frozenset[str] = frozenset({"limit"}),
    list_fields: frozenset[str] = frozenset(),
) -> JSONDocument:
    payload: dict[str, Any] = {}
    params = request.query_params
    for key in params.keys():
        values = params.getlist(key)
        if key in list_fields:
            payload[key] = values
            continue
        value = values[-1]
        if key in int_fields:
            try:
                payload[key] = int(value)
            except ValueError as exc:
                raise AppError(
                    "validation_error",
                    "Query parameter must be an integer.",
                    status=422,
                    details={"fields": [[key]]},
                ) from exc
        else:
            payload[key] = value
    return payload


class _RequestGuard:
    def __init__(self, app: ASGIApp, authorization: Authorization) -> None:
        self.app = app
        self.authorization = authorization

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope, receive=receive)
        body: bytes | None = None
        try:
            health = request.url.path in ("/api/v1/health", "/health")
            # Health reveals no workspace text or credentials, but still has loopback Host checks.
            if not health:
                operation = _resolve_http_operation(request.method, request.url.path)
                self.authorization.authenticate(
                    request.headers, request.client.host if request.client else None, operation
                )
            else:
                require(
                    request.client is not None
                    and request.client.host in ("127.0.0.1", "::1", "testclient"),
                    "remote_client",
                    "Health is loopback only.",
                    status=403,
                )
                require(
                    urlsplit("//" + request.headers.get("host", "")).hostname
                    in ("127.0.0.1", "localhost", "::1", "testserver"),
                    "invalid_host",
                    "Invalid health Host.",
                    status=403,
                )
                require(
                    request.headers.get("origin") is None,
                    "origin_rejected",
                    "Browser origins cannot access health.",
                    status=403,
                )
            if request.method in ("POST", "PUT", "PATCH"):
                require(
                    request.headers.get("content-type", "").split(";")[0] == "application/json",
                    "json_required",
                    "Commands require application/json.",
                    status=400,
                )
                length = request.headers.get("content-length")
                if length:
                    require(
                        length.isdigit() and int(length) <= 1048576,
                        "request_too_large",
                        "JSON requests are limited to 1 MiB.",
                        status=413,
                    )
                data = bytearray()
                async for chunk in request.stream():
                    require(
                        len(data) + len(chunk) <= 1048576,
                        "request_too_large",
                        "JSON requests are limited to 1 MiB.",
                        status=413,
                    )
                    data.extend(chunk)
                body = bytes(data)
                del data
        except AppError as exc:
            await JSONResponse(exc.as_dict(), status_code=exc.status)(scope, receive, send)
            return

        if body is None:
            await self.app(scope, receive, send)
            return

        async def replay_body() -> Message:
            nonlocal body
            if body is None:
                return await receive()
            message: Message = {"type": "http.request", "body": body, "more_body": False}
            body = None
            return message

        await self.app(scope, replay_body, send)


def create_app(
    workspace: Workspace,
    token: str,
    *,
    manage_lifespan: bool = True,
    authorization: Authorization | None = None,
) -> FastAPI:
    auth = authorization or Authorization(token)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
        if manage_lifespan:
            await workspace.start()
        try:
            yield
        finally:
            if manage_lifespan:
                await workspace.stop()

    app = FastAPI(
        title="Meeting Assistant local API",
        version="1.0.0",
        docs_url=None,
        redoc_url=None,
        openapi_url="/api/v1/openapi.json",
        lifespan=lifespan,
    )
    app.state.workspace = workspace
    app.state.authorization = auth

    @app.exception_handler(AppError)
    async def app_error(request: Request, exc: AppError) -> JSONResponse:
        return JSONResponse(exc.as_dict(), status_code=exc.status)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse(
            AppError(
                "validation_error",
                "Request validation failed.",
                status=422,
                details={"fields": [list(error["loc"]) for error in exc.errors()]},
            ).as_dict(),
            status_code=422,
        )

    @app.exception_handler(Exception)
    async def unexpected(request: Request, exc: Exception) -> JSONResponse:
        return JSONResponse(
            AppError(
                "internal_error",
                "An unexpected engine error occurred. See local diagnostics by trace ID.",
                status=500,
                details={"exception_type": type(exc).__name__},
            ).as_dict(),
            status_code=500,
        )

    app.add_middleware(_RequestGuard, authorization=auth)

    @app.get("/api/v1/health")
    async def health() -> JSONDocument:
        return {
            "protocol_major": 1,
            "build_id": workspace.build_id,
            "ready": not workspace.stopping,
            "heartbeat_at_ms": workspace.now_ms(),
            "capabilities": {
                "keyword_search": True,
                "capture": workspace.native_gateway is not None,
            },
        }

    @app.get("/api/v1/diagnostics")
    async def diagnostics() -> JSONDocument:
        return {
            "build_id": workspace.build_id,
            "schema_version": workspace.connection.execute("PRAGMA user_version").fetchone()[0],
            "job_counts": {
                row[0]: row[1]
                for row in workspace.connection.execute(
                    "SELECT status,COUNT(*) FROM jobs GROUP BY status"
                )
            },
            "sensitive_data_included": False,
        }

    async def dispatch_http(
        operation_id: str, payload: JSONDocument, request: Request
    ) -> JSONDocument:
        auth.authenticate(
            request.headers, request.client.host if request.client else None, operation_id
        )
        require(
            not any(key.startswith("_") for key in payload),
            "private_field",
            "Private execution fields are not accepted over HTTP.",
            status=403,
        )
        handler = workspace.registry.get(operation_id)
        model = getattr(handler, "__command_model__", None)
        if model:
            try:
                payload = model.model_validate(payload).model_dump(exclude_none=True)
            except ValidationError as exc:
                raise AppError(
                    "validation_error",
                    "Command payload validation failed.",
                    status=422,
                    details={"fields": [list(e["loc"]) for e in exc.errors()]},
                ) from exc
        try:
            return await workspace.adispatch(operation_id, payload)
        except KeyError as exc:
            raise AppError(
                "missing_field",
                "Required command field is missing.",
                status=422,
                details={"field": str(exc)},
            ) from exc
        except (TypeError, ValueError) as exc:
            raise AppError(
                "invalid_value",
                "Command contains an invalid field value.",
                status=422,
                details={"exception_type": type(exc).__name__},
            ) from exc

    async def parse_json_object(request: Request) -> JSONDocument:
        try:
            payload: object = await request.json()
        except json.JSONDecodeError as exc:
            raise AppError("malformed_json", "Command JSON is malformed.", status=400) from exc
        require(
            isinstance(payload, dict),
            "invalid_payload",
            "Command payload must be an object.",
            status=422,
        )
        return cast(JSONDocument, payload)

    async def execute(operation_id: str, payload: JSONDocument, request: Request) -> JSONResponse:
        result = await dispatch_http(operation_id, payload, request)
        return JSONResponse(
            result,
            status_code=202 if result.get("status") == "accepted" or result.get("job") else 200,
        )

    @app.post("/api/v1/commands/{operation_id}", operation_id="application_command")
    async def command(operation_id: str, request: Request) -> JSONResponse:
        return await execute(operation_id, await parse_json_object(request), request)

    @app.get("/api/v1/meetings")
    async def meetings(request: Request) -> JSONResponse:
        return await execute("meetings.list", _decode_query_params(request), request)

    @app.post("/api/v1/meetings")
    async def create_meeting(request: Request) -> JSONResponse:
        return await execute("meetings.create", await parse_json_object(request), request)

    @app.get("/api/v1/meetings/{meeting_id}")
    async def get_meeting(meeting_id: str, request: Request) -> JSONResponse:
        return await execute("meetings.get", {"id": meeting_id}, request)

    @app.patch("/api/v1/meetings/{meeting_id}")
    async def patch_meeting(meeting_id: str, request: Request) -> JSONResponse:
        p = await parse_json_object(request)
        p["id"] = meeting_id
        if request.headers.get("if-match"):
            p["expected_revision"] = int(request.headers["if-match"].strip('"'))
        return await execute("meetings.update", p, request)

    @app.delete("/api/v1/meetings/{meeting_id}")
    async def delete_meeting(meeting_id: str, request: Request) -> JSONResponse:
        return await execute(
            "meetings.delete",
            {
                "id": meeting_id,
                "expected_revision": int(request.headers.get("if-match", "0").strip('"')),
                "confirm": request.query_params.get("confirm") == "true",
            },
            request,
        )

    @app.post("/api/v1/meetings/{meeting_id}/{action}")
    async def meeting_action(meeting_id: str, action: str, request: Request) -> JSONResponse:
        require(
            action in ("start", "pause", "resume", "stop", "retry"),
            "unknown_operation",
            "Meeting action does not exist.",
            status=404,
        )
        return await execute(
            "meetings." + action,
            {**await parse_json_object(request), "meeting_id": meeting_id},
            request,
        )

    @app.get("/api/v1/meetings/{meeting_id}/transcript")
    async def get_transcript(meeting_id: str, request: Request) -> JSONResponse:
        return await execute(
            "transcript.list",
            {"meeting_id": meeting_id, **_decode_query_params(request)},
            request,
        )

    @app.get("/api/v1/jobs")
    async def jobs(request: Request) -> JSONResponse:
        return await execute("jobs.list", {}, request)

    @app.get("/api/v1/search")
    async def search(request: Request) -> JSONResponse:
        return await execute(
            "search.query",
            _decode_query_params(request, list_fields=frozenset({"meeting_ids", "sources"})),
            request,
        )

    @app.post("/api/v1/ask")
    async def ask(request: Request) -> JSONResponse:
        return await execute("ask.query", await parse_json_object(request), request)

    @app.post("/api/v1/ask/stream")
    async def ask_stream(request: Request) -> StreamingResponse:
        result = await dispatch_http("ask.query", await parse_json_object(request), request)

        async def stream() -> AsyncGenerator[str]:
            yield "event: answer\ndata: " + canonical(result) + "\n\n"
            yield "event: complete\ndata: {}\n\n"

        return StreamingResponse(
            stream(), media_type="text/event-stream", headers={"Cache-Control": "no-store"}
        )

    @app.websocket("/api/v1/events")
    async def events(socket: WebSocket) -> None:
        live = None
        disconnect_task: asyncio.Task[None] | None = None
        disconnected = asyncio.Event()

        async def send_resync(watermark: int, reason: str, workspace_epoch: str) -> None:
            frame = {
                "protocol_version": 1,
                "type": "resync_required",
                "watermark": watermark,
                "reason": reason,
                "workspace_epoch": workspace_epoch,
            }
            with contextlib.suppress(TimeoutError, WebSocketDisconnect, ConnectionError):
                await asyncio.wait_for(socket.send_json(frame), 1)
            with contextlib.suppress(WebSocketDisconnect, ConnectionError, RuntimeError):
                await socket.close(code=4009, reason=reason)

        async def watch_disconnect() -> None:
            try:
                while True:
                    message = await socket.receive()
                    if message.get("type") == "websocket.disconnect":
                        break
            except (WebSocketDisconnect, ConnectionError, RuntimeError):
                pass
            finally:
                disconnected.set()

        try:
            auth.authenticate(
                socket.headers, socket.client.host if socket.client else None, "events"
            )
            after = int(socket.query_params.get("after_seq", "0"))
            require(after >= 0, "invalid_cursor", "Event sequence cannot be negative.", status=422)
            meeting_id = socket.query_params.get("meeting_id")
            client_epoch = socket.query_params.get("workspace_epoch") or None
            await socket.accept()
            live = workspace.subscribe_live()
            disconnect_task = asyncio.create_task(watch_disconnect())
            deferred_live: list[JSONDocument] = []
            while not workspace.stopping and not disconnected.is_set():
                previous_after = after
                batch = workspace.events(after, meeting_id, limit=200)
                watermark = int(batch["watermark"])
                current_epoch = str(batch["workspace_epoch"])
                if client_epoch is not None and client_epoch != current_epoch:
                    deferred_live.clear()
                    await send_resync(watermark, "workspace_replaced", current_epoch)
                    return
                if client_epoch is None:
                    client_epoch = current_epoch
                if batch["resync_required"]:
                    deferred_live.clear()
                    reason = str(batch.get("resync_reason") or "retention_gap")
                    await send_resync(watermark, reason, current_epoch)
                    return
                items = batch["items"]
                for event in items:
                    try:
                        await asyncio.wait_for(socket.send_json(event), 2)
                    except TimeoutError:
                        await send_resync(watermark, "slow_consumer", current_epoch)
                        return
                    after = event["seq"]
                # Filtered streams advance over unrelated durable events without leaking their payloads.
                if not items:
                    after = max(after, watermark)
                elif len(items) == 200:
                    # More durable events may still be pending; drain them before live events.
                    continue
                cursor_advanced = after > previous_after
                while not live.empty():
                    deferred_live.append(live.get_nowait())
                if len(deferred_live) > 200:
                    deferred_live = deferred_live[-200:]
                if deferred_live:
                    remaining: list[JSONDocument] = []
                    for event in deferred_live:
                        if meeting_id and event["meeting_id"] != meeting_id:
                            continue
                        event_epoch = event.get("workspace_epoch")
                        if event_epoch is not None and event_epoch != current_epoch:
                            # Stale pre-restore frame from a previous workspace epoch.
                            continue
                        if workspace.get("meetings", event["meeting_id"]) is None:
                            continue
                        event_seq = int(event.get("seq", 0))
                        if event_seq > watermark:
                            # Stale pre-restore frame whose sequence exceeds the current workspace watermark.
                            continue
                        if watermark > 0 and event_seq > after:
                            remaining.append(event)
                            continue
                        try:
                            await asyncio.wait_for(socket.send_json(event), 2)
                        except TimeoutError:
                            await send_resync(watermark, "slow_consumer", current_epoch)
                            return
                    deferred_live = remaining
                    if deferred_live and cursor_advanced:
                        # Pending durable events exist up to the live event's watermark; fetch them immediately.
                        continue
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(disconnected.wait(), 0.1)
        except AppError as exc:
            await socket.close(code=4401 if exc.status == 401 else 4403, reason=exc.code)
        except (WebSocketDisconnect, ConnectionError):
            return
        finally:
            if disconnect_task is not None:
                disconnect_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await disconnect_task
            if live is not None:
                workspace.unsubscribe_live(live)

    return app
