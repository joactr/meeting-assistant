from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import sqlite3
import sys
import threading
from collections.abc import Callable, Generator
from datetime import datetime
from pathlib import Path
from typing import Protocol, Self, TypeVar, cast, runtime_checkable

from meeting_assistant.domain.errors import AppError, require
from meeting_assistant.domain.model import canonical, fingerprint, new_id, now_ms
from meeting_assistant.domain.ports import JSONDocument

T = TypeVar("T")
CURRENT_SCHEMA_VERSION = 10
ALIASES = {
    "vocabulary": "vocabulary_terms",
    "moments": "important_moments",
    "speakers": "meeting_speakers",
    "settings": "workspace_settings",
}
DOCUMENTS = frozenset(
    {
        "calendar_sync",
        "calendar_reminders",
        "github_connections",
        "github_operations",
        "human_notes",
        "minutes_candidates",
        "minutes_approved",
        "minutes_versions",
        "digest_inbox",
        "delivery_settings",
        "delivery_operations",
        "delivery_previews",
    }
)
SECRET_KEYS = frozenset(
    {
        "api_key",
        "access_token",
        "refresh_token",
        "password",
        "client_secret",
        "authorization",
        "smtp_password",
    }
)


@runtime_checkable
class _InvalidationTarget(Protocol):
    def invalidate(self, meeting_id: str, *, notes: bool = False) -> JSONDocument: ...


def reject_secrets(value: object) -> None:
    if isinstance(value, dict):
        for key, child in cast(JSONDocument, value).items():
            require(
                key.casefold() not in SECRET_KEYS,
                "secret_in_document",
                "Credentials belong in the native vault, not workspace state.",
                status=422,
            )
            if key == "secret_ref" and child is not None:
                require(
                    isinstance(child, str)
                    and re.fullmatch(
                        r"(?:credential|oauth|backup):[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}",
                        child,
                    )
                    is not None,
                    "invalid_secret_ref",
                    "Use an opaque native vault reference, never credential text.",
                    status=422,
                )
            reject_secrets(child)
    elif isinstance(value, list):
        for child in cast(list[object], value):
            reject_secrets(child)


def _migrations_dir() -> Path:
    return (
        Path(cast(str, vars(sys)["_MEIPASS"])) / "meeting_assistant" / "migrations"
        if getattr(sys, "frozen", False)
        else Path(__file__).resolve().parents[3] / "migrations"
    )


def _normalize_sql(sql: str | None) -> str:
    if sql is None:
        return ""
    return " ".join(sql.split())


def _schema_signature(connection: sqlite3.Connection) -> set[tuple[str, str, str]]:
    rows = connection.execute(
        "SELECT type, name, sql FROM sqlite_master "
        "WHERE name NOT LIKE 'sqlite_%' "
        "AND name NOT LIKE 'search_fts_%' "
        "AND name NOT LIKE 'search_doc_fts_%' "
        "AND type IN ('table', 'index', 'trigger', 'view')"
    ).fetchall()
    return {(str(row[0]), str(row[1]), _normalize_sql(row[2])) for row in rows}


def expected_schema(version: int) -> set[tuple[str, str, str]]:
    """Build the expected sqlite_master signature for a given schema user_version."""
    reference = sqlite3.connect(":memory:", isolation_level=None)
    try:
        reference.execute("PRAGMA foreign_keys=ON")
        for migration in sorted(_migrations_dir().glob("*.sql")):
            number = int(migration.name.split("_")[0])
            if number <= version:
                reference.executescript(
                    "BEGIN IMMEDIATE;\n" + migration.read_text(encoding="utf-8") + "\nCOMMIT;"
                )
        return _schema_signature(reference)
    finally:
        reference.close()


def validate_database_schema(connection: sqlite3.Connection) -> None:
    """Reject databases whose schema differs from the expected migrations for their user_version."""
    version = int(connection.execute("PRAGMA user_version").fetchone()[0])
    require(
        1 <= version <= CURRENT_SCHEMA_VERSION,
        "unsupported_backup_schema",
        "Backup schema is mismatched or requires a newer engine.",
        status=422,
    )
    actual = _schema_signature(connection)
    expected = expected_schema(version)
    extra = sorted(actual - expected)
    missing = sorted(expected - actual)
    require(
        not extra and not missing,
        "untrusted_backup_schema",
        "Restored database schema does not match the expected application schema.",
        status=422,
        details={
            "unexpected": [{"type": t, "name": n} for t, n, _ in extra[:20]],
            "missing": [{"type": t, "name": n} for t, n, _ in missing[:20]],
        },
    )


class Store:
    def __init__(self, database_path: str | Path, build_id: str) -> None:
        self.path = Path(database_path).resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.root = self.path.parent
        self._lock_file = (self.root.parent / ("." + self.root.name + ".workspace.lock")).open(
            "a+b"
        )
        try:
            if os.name == "nt":
                import msvcrt

                self._lock_file.seek(0)
                if self._lock_file.read(1) == b"":
                    self._lock_file.write(b"0")
                    self._lock_file.flush()
                self._lock_file.seek(0)
                msvcrt.locking(self._lock_file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self._lock_file.close()
            raise AppError(
                "workspace_locked", "Another engine owns this workspace.", status=409
            ) from exc
        self._mutex = threading.RLock()
        self._depth = 0
        self._open_connection(run_migrations=True)
        if self.get("workspace", "workspace") is None:
            self.put(
                "workspace",
                "workspace",
                {
                    "schema_version": self.connection.execute("PRAGMA user_version").fetchone()[0],
                    "build_id": build_id,
                    "display_name": "My workspace",
                    "default_timezone": "UTC",
                },
            )
            self.put(
                "workspace_settings",
                "workspace",
                {
                    "workspace_id": "workspace",
                    "nonsecret_settings": {
                        "recording": False,
                        "retention_days": 7,
                        "privacy": {"network_disabled": False},
                        "output_language": "auto",
                        "tray": False,
                        "always_on_top": False,
                    },
                },
            )
        else:
            metadata = self.get("workspace", "workspace")
            if metadata and (
                metadata["schema_version"]
                != self.connection.execute("PRAGMA user_version").fetchone()[0]
                or metadata["build_id"] != build_id
            ):
                self.put(
                    "workspace",
                    "workspace",
                    {
                        "schema_version": self.connection.execute("PRAGMA user_version").fetchone()[
                            0
                        ],
                        "build_id": build_id,
                    },
                    expected_revision=metadata["revision"],
                )
        with contextlib.suppress(OSError):
            self.path.chmod(0o600)
        self.ensure_workspace_epoch()

    def _open_connection(self, *, run_migrations: bool = True) -> None:
        connection = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("PRAGMA journal_mode=WAL")
            # WAL + NORMAL cannot corrupt the file; a power cut may lose the last commits only.
            connection.execute("PRAGMA synchronous=NORMAL")
            connection.execute("PRAGMA busy_timeout=5000")
            if run_migrations:
                version = connection.execute("PRAGMA user_version").fetchone()[0]
                require(
                    version <= CURRENT_SCHEMA_VERSION,
                    "newer_workspace_schema",
                    "This workspace was created by a newer engine. Downgrading it is not supported.",
                    status=409,
                )
                for migration in sorted(_migrations_dir().glob("*.sql")):
                    if int(migration.name.split("_")[0]) > version:
                        connection.executescript(
                            "BEGIN IMMEDIATE;\n"
                            + migration.read_text(encoding="utf-8")
                            + "\nCOMMIT;"
                        )
            self.connection = connection
            self._refresh_schema_metadata()
        except BaseException:
            with contextlib.suppress(Exception):
                connection.close()
            raise

    def _refresh_schema_metadata(self) -> None:
        self.columns = {
            row[0]: {col[1] for col in self.connection.execute(f'PRAGMA table_info("{row[0]}")')}
            for row in self.connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        }
        self.tables = frozenset(
            name
            for name, columns in self.columns.items()
            if {"id", "revision", "created_at", "updated_at", "extensions_json"} <= columns
        )

    @contextlib.contextmanager
    def transaction(self) -> Generator[None]:
        with self._mutex:
            outer = self._depth == 0
            savepoint = f"sp_{self._depth}"
            self.connection.execute("BEGIN IMMEDIATE" if outer else f"SAVEPOINT {savepoint}")
            self._depth += 1
            try:
                yield
            except BaseException:
                self.connection.execute("ROLLBACK" if outer else f"ROLLBACK TO {savepoint}")
                if not outer:
                    self.connection.execute(f"RELEASE {savepoint}")
                raise
            else:
                self.connection.execute("COMMIT" if outer else f"RELEASE {savepoint}")
            finally:
                self._depth -= 1

    def atomic(self, callback: Callable[[Self], T]) -> T:
        with self.transaction():
            return callback(self)

    def backup_to(self, destination: sqlite3.Connection) -> None:
        with self._mutex:
            self.connection.backup(destination)

    def _table(self, collection: str) -> str:
        table = ALIASES.get(collection, collection)
        require(
            table in self.tables or table in DOCUMENTS,
            "invalid_collection",
            "Collection is not an application resource.",
            status=422,
        )
        return table

    def decode(self, row: sqlite3.Row | None) -> JSONDocument | None:
        if row is None:
            return None
        item: JSONDocument = dict(row)
        extras: JSONDocument = json.loads(item.pop("extensions_json", "{}"))
        for key in list(item):
            if key.endswith("_json"):
                value = item.pop(key)
                item[key[:-5]] = json.loads(value) if value is not None else None
        extras.update(item)
        return extras

    def get(self, collection: str, entity_id: str) -> JSONDocument | None:
        table = self._table(collection)
        with self._mutex:
            if table in DOCUMENTS:
                row = self.connection.execute(
                    "SELECT * FROM workflow_documents WHERE collection=? AND id=?",
                    (table, entity_id),
                ).fetchone()
                return self._decode_document(row)
            return self.decode(
                self.connection.execute(
                    f'SELECT * FROM "{table}" WHERE id=?', (entity_id,)
                ).fetchone()
            )

    def _decode_document(self, row: sqlite3.Row | None) -> JSONDocument | None:
        if row is None:
            return None
        result: JSONDocument = json.loads(row["payload_json"])
        result.update({key: row[key] for key in ("id", "revision", "created_at", "updated_at")})
        return result

    def list(
        self,
        collection: str,
        filters: JSONDocument | None = None,
        *,
        limit: int = 200,
        offset: int = 0,
    ) -> list[JSONDocument]:
        table = self._table(collection)
        require(
            1 <= limit <= 200 and 0 <= offset <= 100000,
            "invalid_page",
            "Page limit must be 1..200 and offset bounded.",
            status=422,
        )
        filters = filters or {}
        with self._mutex:
            if table in DOCUMENTS:
                doc_columns = frozenset(
                    {
                        "id",
                        "meeting_id",
                        "project_id",
                        "state",
                        "status",
                        "revision",
                        "created_at",
                        "updated_at",
                    }
                )
                doc_clauses: list[str] = ["collection=?"]
                doc_params: list[object] = [table]
                doc_extra: JSONDocument = {}
                for key, value in filters.items():
                    if key in doc_columns:
                        doc_clauses.append(f'"{key}" IS ?')
                        doc_params.append(value)
                    else:
                        doc_extra[key] = value
                doc_sql = (
                    "SELECT id,revision,created_at,updated_at,payload_json FROM workflow_documents"
                    + " WHERE "
                    + " AND ".join(doc_clauses)
                    + " ORDER BY created_at,id"
                )
                if not doc_extra:
                    doc_sql += " LIMIT ? OFFSET ?"
                    doc_params += [limit, offset]
                doc_items = [
                    item
                    for row in self.connection.execute(doc_sql, doc_params).fetchall()
                    if (item := self._decode_document(row)) is not None
                ]
                if doc_extra:
                    doc_items = [
                        item
                        for item in doc_items
                        if all(item.get(k) == v for k, v in doc_extra.items())
                    ][offset : offset + limit]
                return doc_items
            clauses: list[str] = []
            params: list[object] = []
            extra_filters: JSONDocument = {}
            for key, value in filters.items():
                column = key if key in self.columns[table] else key + "_json"
                if column not in self.columns[table]:
                    extra_filters[key] = value
                    continue
                clauses.append(f'"{column}" IS ?')
                params.append(canonical(value) if column.endswith("_json") else value)
            sql = (
                f'SELECT * FROM "{table}"'
                + (" WHERE " + " AND ".join(clauses) if clauses else "")
                + " ORDER BY created_at,id"
            )
            if not extra_filters:
                sql += " LIMIT ? OFFSET ?"
                params += [limit, offset]
            items = [self.decode(row) for row in self.connection.execute(sql, params).fetchall()]
            if extra_filters:
                items = [
                    item
                    for item in items
                    if item and all(item.get(k) == v for k, v in extra_filters.items())
                ][offset : offset + limit]
            return [item for item in items if item is not None]

    def active_meetings(self) -> list[JSONDocument]:
        """Meetings holding a capture; queried by state because list() is capped."""
        with self._mutex:
            ids = [
                row[0]
                for row in self.connection.execute(
                    "SELECT id FROM meetings WHERE state IN('starting','recording','paused','stopping') ORDER BY created_at,id"
                )
            ]
            return [m for m in (self.get("meetings", i) for i in ids) if m]

    def snapshot_at(self, collection: str, at_ms: int | str) -> list[JSONDocument]:
        self._table(collection)
        if isinstance(at_ms, str):
            at_ms = int(datetime.fromisoformat(at_ms.replace("Z", "+00:00")).timestamp() * 1000)
        rows = self.connection.execute(
            "SELECT h.* FROM document_history h WHERE h.collection=? AND h.changed_at<=? AND h.seq=(SELECT MAX(x.seq) FROM document_history x WHERE x.collection=h.collection AND x.entity_id=h.entity_id AND x.changed_at<=?) AND h.tombstone=0 ORDER BY h.entity_id",
            (collection, at_ms, at_ms),
        ).fetchall()
        return [json.loads(row["payload_json"]) for row in rows]

    def _normalize(self, table: str, item: JSONDocument) -> JSONDocument:
        def milliseconds(value: object) -> int:
            if isinstance(value, (int, float)):
                return int(value)
            return int(datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp() * 1000)

        if table == "vocabulary_terms":
            item["term"] = item.get("spelling", item.get("term", ""))
            item["normalized_term"] = item["term"].casefold().strip()
            item["locale"] = item.get("language", item.get("locale"))
            item["pronunciation_hint"] = item.get("pronunciation", item.get("pronunciation_hint"))
        elif table == "calendar_events":
            item["external_id"] = item.get("provider_event_id", item.get("external_id", item["id"]))
            item["occurrence_key"] = item.get(
                "occurrence_id", item.get("occurrence_key", item["external_id"])
            )
            item["start_utc"] = milliseconds(item.get("start", item.get("start_utc")))
            item["end_utc"] = milliseconds(item.get("end", item.get("end_utc")))
            item["canceled"] = int(item.get("cancelled", item.get("canceled", False)))
            item["join_url"] = item.get("meeting_url", item.get("join_url"))
            item["content_hash"] = fingerprint(
                {
                    k: v
                    for k, v in item.items()
                    if k not in ("revision", "created_at", "updated_at", "content_hash")
                }
            )
        elif table == "digest_schedules":
            item["local_time"] = item.get("time", item.get("local_time", "16:00"))
            if item.get("next_boundary"):
                item["next_run_at"] = milliseconds(item["next_boundary"])
            if item.get("last_success_boundary"):
                item["last_period_end"] = milliseconds(item["last_success_boundary"])
        elif table == "digest_runs":
            if isinstance(item.get("period_start"), str):
                item["period_start_iso"] = item["period_start"]
            if isinstance(item.get("period_end"), str):
                item["period_end_iso"] = item["period_end"]
            item["period_start"] = milliseconds(item["period_start"])
            item["period_end"] = milliseconds(item["period_end"])
            item["input_fingerprint"] = item.get(
                "snapshot_hash", item.get("input_fingerprint", fingerprint(item))
            )
            item["status"] = item.get("state", item.get("status", "generating"))
        elif table == "consents" and isinstance(item.get("scope"), (dict, list)):
            item["scope"] = canonical(item["scope"])
        return item

    def _project_aggregate(self, collection: str, item: JSONDocument) -> None:
        if collection == "human_notes":
            mid = item.get("meeting_id", item["id"])
            meeting = self.get("meetings", mid)
            require(meeting is not None, "not_found", "Notes meeting does not exist.", status=404)
            assert meeting is not None
            note_revision = meeting["note_revision"] + 1
            blocks = item.get("blocks", [])
            existing_notes: dict[str, JSONDocument] = {}
            for block in blocks:
                bid = block["id"]
                existing = self.get("notes", bid)
                if existing is not None:
                    require(
                        existing.get("meeting_id") == mid,
                        "note_ownership_conflict",
                        "Note block ID belongs to another meeting.",
                        status=409,
                    )
                    existing_notes[bid] = existing
            keep: set[str] = set()
            for ordinal, block in enumerate(blocks):
                bid = block["id"]
                keep.add(bid)
                anchor: JSONDocument = block.get("anchor") or {}
                existing = existing_notes.get(bid)
                note = self.put(
                    "notes",
                    bid,
                    {
                        "meeting_id": mid,
                        "heading": block.get("heading", ""),
                        "body_markdown": block.get("body", ""),
                        "ordinal": ordinal,
                        "anchor_utterance_id": anchor.get("utterance_id"),
                        "anchor_ms": anchor.get("time_ms"),
                        "provenance": "human",
                    },
                    expected_revision=existing["revision"] if existing else None,
                )
                self.put(
                    "note_revisions",
                    new_id(),
                    {
                        "note_id": bid,
                        "meeting_note_revision": note_revision,
                        "heading": note["heading"],
                        "body_markdown": note["body_markdown"],
                        "ordinal": ordinal,
                        "anchor_utterance_id": note.get("anchor_utterance_id"),
                        "anchor_ms": note.get("anchor_ms"),
                        "actor": "user",
                    },
                )
            obsolete = self.connection.execute(
                "SELECT id, revision FROM notes WHERE meeting_id=? ORDER BY created_at, id",
                (mid,),
            ).fetchall()
            for row in obsolete:
                if row["id"] not in keep:
                    self.delete("notes", row["id"], expected_revision=row["revision"])
            if isinstance(self, _InvalidationTarget):
                self.invalidate(mid, notes=True)

    def put(
        self,
        collection: str,
        entity_id: str,
        data: JSONDocument,
        *,
        expected_revision: int | None = None,
    ) -> JSONDocument:
        reject_secrets(data)
        table = self._table(collection)
        require(
            len(canonical(data).encode("utf-8")) <= 1_048_576,
            "document_too_large",
            "Application resource exceeds 1 MiB.",
            status=413,
        )
        with self.transaction():
            before = self.get(collection, entity_id)
            if before is not None:
                require(
                    expected_revision is not None and expected_revision == before["revision"],
                    "revision_conflict",
                    "Resource changed since it was read.",
                    details={"latest": before},
                )
                require(
                    table not in {"note_revisions", "utterance_revisions"},
                    "immutable_resource",
                    "Historical revisions are immutable.",
                )
            else:
                require(
                    expected_revision in (None, 0),
                    "revision_conflict",
                    "Resource no longer exists.",
                    details={"latest": None},
                )
            item = self._normalize(
                table,
                {
                    **(before or {}),
                    **data,
                    "id": entity_id,
                    "revision": (before["revision"] + 1 if before else 1),
                    "created_at": (before["created_at"] if before else now_ms()),
                    "updated_at": now_ms(),
                },
            )
            require(
                len(canonical(item).encode("utf-8")) <= 1_048_576,
                "document_too_large",
                "Application resource exceeds 1 MiB.",
                status=413,
            )
            if table in DOCUMENTS:
                self.connection.execute(
                    "INSERT INTO workflow_documents(collection,id,meeting_id,project_id,state,status,payload_json,created_at,updated_at,revision) VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(collection,id) DO UPDATE SET meeting_id=excluded.meeting_id,project_id=excluded.project_id,state=excluded.state,status=excluded.status,payload_json=excluded.payload_json,updated_at=excluded.updated_at,revision=excluded.revision",
                    (
                        table,
                        entity_id,
                        item.get("meeting_id"),
                        item.get("project_id"),
                        item.get("state"),
                        item.get("status"),
                        canonical(item),
                        item["created_at"],
                        item["updated_at"],
                        item["revision"],
                    ),
                )
            else:
                columns = self.columns[table]
                stored: JSONDocument = {}
                extra: JSONDocument = {}
                for key, value in item.items():
                    column = key if key in columns else key + "_json"
                    if column in columns and column != "extensions_json":
                        stored[column] = (
                            canonical(value)
                            if column.endswith("_json") and value is not None
                            else value
                        )
                    else:
                        extra[key] = value
                stored["extensions_json"] = canonical(extra)
                names = list(stored)
                try:
                    if before:
                        self.connection.execute(
                            f'UPDATE "{table}" SET '
                            + ",".join(f'"{name}"=?' for name in names)
                            + " WHERE id=?",
                            [stored[name] for name in names] + [entity_id],
                        )
                    else:
                        self.connection.execute(
                            f'INSERT INTO "{table}" ('
                            + ",".join(f'"{name}"' for name in names)
                            + ") VALUES("
                            + ",".join("?" for _ in names)
                            + ")",
                            [stored[name] for name in names],
                        )
                except sqlite3.IntegrityError as exc:
                    raise AppError(
                        "constraint_conflict",
                        "Resource violates an ownership, uniqueness or value constraint.",
                        status=409,
                        details={"constraint": str(exc)},
                    ) from exc
            self._project_aggregate(collection, item)
            self.connection.execute(
                "INSERT INTO document_history(collection,entity_id,revision,changed_at,tombstone,meeting_id,project_id,payload_json) VALUES(?,?,?,?,0,?,?,?)",
                (
                    collection,
                    entity_id,
                    item["revision"],
                    item["updated_at"],
                    item.get("meeting_id") or self._event_meeting(collection, entity_id, item),
                    item.get("project_id"),
                    canonical(item),
                ),
            )
            self.emit(
                collection + ".updated" if before else collection + ".created",
                {"changed_fields": sorted(data)},
                entity_id=entity_id,
                meeting_id=self._event_meeting(collection, entity_id, item),
                revision=item["revision"],
            )
            return self.get(collection, entity_id) or item

    def delete(self, collection: str, entity_id: str, *, expected_revision: int) -> JSONDocument:
        table = self._table(collection)
        with self.transaction():
            before = self.get(collection, entity_id)
            require(before is not None, "not_found", "Resource does not exist.", status=404)
            assert before is not None
            require(
                before["revision"] == expected_revision,
                "revision_conflict",
                "Resource changed since it was read.",
                details={"latest": before},
            )
            if table == "meetings":
                # Older history rows for these were written without meeting_id.
                self.connection.execute(
                    "DELETE FROM document_history WHERE (collection='utterance_revisions' AND entity_id IN(SELECT r.id FROM utterance_revisions r JOIN utterances u ON u.id=r.utterance_id WHERE u.meeting_id=?)) OR (collection='analysis_results' AND entity_id IN(SELECT r.id FROM analysis_results r JOIN analysis_runs a ON a.id=r.run_id WHERE a.meeting_id=?))",
                    (entity_id, entity_id),
                )
            if table in DOCUMENTS:
                self.connection.execute(
                    "DELETE FROM workflow_documents WHERE collection=? AND id=?", (table, entity_id)
                )
            else:
                self.connection.execute(f'DELETE FROM "{table}" WHERE id=?', (entity_id,))
            if table == "meetings":
                self.connection.execute(
                    "DELETE FROM document_history WHERE meeting_id=? OR (collection='meetings' AND entity_id=?)",
                    (entity_id, entity_id),
                )
            self.connection.execute(
                "INSERT INTO document_history(collection,entity_id,revision,changed_at,tombstone,meeting_id,project_id,payload_json) VALUES(?,?,?,?,1,?,?,?)",
                (
                    collection,
                    entity_id,
                    expected_revision + 1,
                    now_ms(),
                    before.get("meeting_id"),
                    before.get("project_id"),
                    "{}",
                ),
            )
            self.emit(
                collection + ".deleted",
                {},
                entity_id=entity_id,
                # A deleted meeting can't own its own event (outbox FK); every view drops it anyway.
                meeting_id=None
                if table == "meetings"
                else self._event_meeting(collection, entity_id, before),
                revision=expected_revision + 1,
            )
            return {"id": entity_id, "deleted": True}

    def _event_meeting(self, collection: str, entity_id: str, item: JSONDocument) -> str | None:
        """The meeting an entity event belongs to, so clients refresh only that meeting's views."""
        if item.get("meeting_id"):
            return str(item["meeting_id"])
        if collection == "meetings":
            return entity_id
        if item.get("utterance_id"):
            sql, key = "SELECT meeting_id FROM utterances WHERE id=?", item["utterance_id"]
        elif item.get("run_id") and collection == "analysis_results":
            sql, key = "SELECT meeting_id FROM analysis_runs WHERE id=?", item["run_id"]
        elif item.get("owning_entity_id"):
            sql, key = "SELECT id FROM meetings WHERE id=?", item["owning_entity_id"]
        else:
            return None
        row = self.connection.execute(sql, (key,)).fetchone()
        return row[0] if row else None

    def emit(
        self,
        event_type: str,
        data: JSONDocument,
        *,
        entity_id: str | None = None,
        meeting_id: str | None = None,
        revision: int | None = None,
    ) -> None:
        if self._depth == 0:
            with self.transaction():
                self.emit(
                    event_type, data, entity_id=entity_id, meeting_id=meeting_id, revision=revision
                )
            return
        self.connection.execute(
            "INSERT INTO outbox_events(event_id,event_type,entity_id,meeting_id,revision,payload_json,created_at) VALUES(?,?,?,?,?,?,?)",
            (new_id(), event_type, entity_id, meeting_id, revision, canonical(data), now_ms()),
        )

    def ensure_workspace_epoch(self) -> str:
        """Return the persistent workspace epoch, creating one if absent."""
        with self._mutex:
            row = self.connection.execute(
                "SELECT value FROM workspace_meta WHERE key='workspace_epoch'"
            ).fetchone()
            if row and row[0]:
                return str(row[0])
            epoch = new_id()
            with self.transaction():
                self.connection.execute(
                    "INSERT OR REPLACE INTO workspace_meta(key, value) VALUES('workspace_epoch', ?)",
                    (epoch,),
                )
            return epoch

    def workspace_epoch(self) -> str:
        return self.ensure_workspace_epoch()

    def rotate_workspace_epoch(self) -> str:
        """Generate and persist a fresh workspace epoch (called when the DB is replaced by restore)."""
        epoch = new_id()
        with self.transaction():
            self.connection.execute(
                "INSERT OR REPLACE INTO workspace_meta(key, value) VALUES('workspace_epoch', ?)",
                (epoch,),
            )
        return epoch

    def events(
        self, after_seq: int = 0, meeting_id: str | None = None, limit: int = 200
    ) -> JSONDocument:
        with self._mutex:
            epoch = self.ensure_workspace_epoch()
            bounds = self.connection.execute(
                "SELECT COALESCE(MIN(seq),0),COALESCE(MAX(seq),0) FROM outbox_events"
            ).fetchone()
            if after_seq and after_seq < bounds[0] - 1:
                return {
                    "resync_required": True,
                    "resync_reason": "retention_gap",
                    "watermark": bounds[1],
                    "workspace_epoch": epoch,
                    "items": [],
                }
            if after_seq > bounds[1]:
                return {
                    "resync_required": True,
                    "resync_reason": "cursor_ahead",
                    "watermark": bounds[1],
                    "workspace_epoch": epoch,
                    "items": [],
                }
            rows = self.connection.execute(
                "SELECT * FROM outbox_events WHERE seq>?"
                + (" AND (meeting_id=? OR meeting_id IS NULL)" if meeting_id else "")
                + " ORDER BY seq LIMIT ?",
                ([after_seq, meeting_id, limit] if meeting_id else [after_seq, limit]),
            ).fetchall()
            return {
                "resync_required": False,
                "resync_reason": None,
                "watermark": bounds[1],
                "workspace_epoch": epoch,
                "items": [
                    {
                        "protocol_version": 1,
                        "seq": r["seq"],
                        "event_id": r["event_id"],
                        "type": r["event_type"],
                        "meeting_id": r["meeting_id"],
                        "entity_id": r["entity_id"],
                        "revision": r["revision"],
                        "occurred_at_ms": r["created_at"],
                        "workspace_epoch": epoch,
                        "data": json.loads(r["payload_json"]),
                    }
                    for r in rows
                ],
            }

    def activate_restored(self, staged: Path) -> Path:
        require(
            self._depth == 0,
            "transaction_active",
            "Restore cannot switch inside a write transaction.",
            status=409,
        )
        rollback = self.root / (".rollback-" + new_id())
        db_name = self.path.name
        # Only the backed-up data is swapped; secrets, models and preferences stay in the root.
        # Staged archives use the canonical database filename "workspace.sqlite3"; map it to
        # the configured database filename and swap its actual WAL/SHM sidecars.
        existing_names = (
            db_name,
            db_name + "-wal",
            db_name + "-shm",
            "objects",
            "media",
        )
        staged_mapping = (
            ("workspace.sqlite3", db_name),
            ("workspace.sqlite3-wal", db_name + "-wal"),
            ("workspace.sqlite3-shm", db_name + "-shm"),
            ("objects", "objects"),
            ("media", "media"),
        )
        moved_out: list[str] = []
        moved_in: list[tuple[str, str]] = []
        with self._mutex:
            self.connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            self.connection.close()
            try:
                rollback.mkdir()
                for name in existing_names:
                    if (self.root / name).exists():
                        (self.root / name).rename(rollback / name)
                        moved_out.append(name)
                for src_name, dst_name in staged_mapping:
                    if (staged / src_name).exists():
                        (staged / src_name).rename(self.root / dst_name)
                        moved_in.append((src_name, dst_name))
                self._open_connection(run_migrations=True)
                require(
                    self.connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok",
                    "restore_reopen_failed",
                    "Restored workspace did not reopen cleanly.",
                    status=503,
                )
                require(
                    not self.connection.execute("PRAGMA foreign_key_check").fetchall(),
                    "restore_ownership_failed",
                    "Restored ownership checks failed.",
                    status=503,
                )
                validate_database_schema(self.connection)
                self.rotate_workspace_epoch()
                with contextlib.suppress(OSError):
                    self.path.chmod(0o600)
            except BaseException:
                with contextlib.suppress(Exception):
                    self.connection.close()
                for src_name, dst_name in reversed(moved_in):
                    if (self.root / dst_name).exists():
                        (self.root / dst_name).rename(staged / src_name)
                for sidecar in (db_name + "-wal", db_name + "-shm"):
                    (self.root / sidecar).unlink(missing_ok=True)
                for name in reversed(moved_out):
                    if (rollback / name).exists():
                        (rollback / name).rename(self.root / name)
                self._open_connection(run_migrations=False)
                raise
        shutil.rmtree(staged, ignore_errors=True)
        return rollback

    def close(self) -> None:
        with self._mutex:
            self.connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            self.connection.close()
            self._lock_file.close()
