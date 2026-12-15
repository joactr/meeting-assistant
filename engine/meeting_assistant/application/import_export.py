from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import os
import shutil
import sqlite3
import tempfile
import zipfile
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, cast

from meeting_assistant.application.inference.policies import (
    canonical_connection_fields,
    normalize_legacy_provider_consents,
)
from meeting_assistant.application.legacy import import_legacy, legacy_preview
from meeting_assistant.application.transcripts import active_run, all_items
from meeting_assistant.domain.errors import require
from meeting_assistant.domain.model import canonical, new_id, now_ms
from meeting_assistant.domain.ports import CommandRegistry, JSONDocument

if TYPE_CHECKING:
    from meeting_assistant.workspace import Workspace


def snapshot(w: Workspace, meeting_id: str) -> JSONDocument:
    with w.transaction():
        meeting = w.require_item("meetings", meeting_id)
        run = active_run(w, meeting_id)
        utterances = all_items(w, "utterances", {"run_id": run["id"]})
        utterances.sort(key=lambda u: (u["start_ms"], u["id"]))
        # Latest assignment wins (manual reassignments are written last).
        speaker_of = {
            row[0]: row[1]
            for row in w.connection.execute(
                "SELECT a.utterance_id,a.speaker_id FROM speaker_assignments a"
                " JOIN meeting_speakers s ON s.id=a.speaker_id WHERE s.meeting_id=?"
                " ORDER BY a.created_at,a.id",
                (meeting_id,),
            ).fetchall()
        }
        for utterance in utterances:
            utterance["speaker_id"] = speaker_of.get(utterance["id"])
        return {
            "schema_version": 1,
            "meeting": meeting,
            "transcript": utterances,
            "speakers": all_items(w, "meeting_speakers", {"meeting_id": meeting_id}),
            "actions": all_items(w, "actions", {"meeting_id": meeting_id}),
            "important_moments": all_items(w, "important_moments", {"meeting_id": meeting_id}),
            "notes": all_items(w, "notes", {"meeting_id": meeting_id}),
            "artifacts": all_items(w, "artifacts", {"meeting_id": meeting_id}),
            "approved_minutes": w.get("minutes_approved", meeting_id),
            "results": [
                result
                for run in all_items(w, "analysis_runs", {"meeting_id": meeting_id})
                for result in all_items(
                    w, "analysis_results", {"run_id": run["id"], "state": "promoted"}
                )
            ],
        }


def clock(ms: int) -> str:
    minutes, seconds = divmod(max(0, ms) // 1000, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02}:{seconds:02}" if hours else f"{minutes:02}:{seconds:02}"


def duration(ms: int) -> str:
    minutes, seconds = divmod(max(0, ms) // 1000, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours} h {minutes} min"
    return f"{minutes} min {seconds} s" if minutes else f"{seconds} s"


def markdown(
    data: JSONDocument, include_transcript: bool = False, *, email_only: bool = False
) -> str:
    """Readable meeting text for people: local date, plain durations, no empty sections."""
    m = data["meeting"]
    start = datetime.fromtimestamp((m.get("started_at") or m["created_at"]) / 1000).astimezone()
    when = f"{start.day} {start:%b %Y, %H:%M}"
    if m.get("elapsed_ms"):
        when += " · " + duration(m["elapsed_ms"])
    lines: list[str] = [f"# {m['title']}", "", when, ""]
    names = {s["id"]: s["display_name"] for s in data["speakers"]}
    spoke = {u.get("speaker_id") for u in data["transcript"]}
    people = [s["display_name"] for s in data["speakers"] if s["id"] in spoke] or list(
        names.values()
    )
    if people:
        lines += ["Speakers: " + ", ".join(people), ""]

    def section(title: str, body: list[str]) -> None:
        if body:
            lines.extend(["## " + title, "", *body, ""])

    approved = data.get("approved_minutes")
    if approved:
        for part in approved.get("sections", []):
            body = [part.get("text", "")]
            if part.get("human_note"):
                body += ["", "Note: " + part["human_note"]]
            if part.get("source"):
                body += ["", "Source: " + str(part["source"])]
            section(part.get("title", "Section"), body)
    else:
        for result in data["results"]:
            if result["kind"] in (("summary",) if email_only else ("summary", "minutes")):
                payload: object = result["payload"]
                section(
                    result["kind"].title(),
                    [
                        cast(JSONDocument, payload).get(
                            "text",
                            cast(JSONDocument, payload).get(
                                "summary", canonical(cast(JSONDocument, payload))
                            ),
                        )
                        if isinstance(payload, dict)
                        else str(payload)
                    ],
                )
    if not email_only:
        section(
            "Decisions and outcomes",
            [
                f"- {item['kind'].replace('_', ' ').capitalize()}: {item['title']}"
                + (" — " + item["description"] if item.get("description") else "")
                for item in data["artifacts"]
            ],
        )
    section(
        "Actions",
        [
            "- ["
            + ("x" if action["status"] == "done" else " ")
            + "] "
            + action["description"]
            + (" — " + action["assignee_text"] if action.get("assignee_text") else "")
            + (" (due " + action["due_date"] + ")" if action.get("due_date") else "")
            for action in data["actions"]
            if action["status"] != "dismissed"
        ],
    )
    moments: list[str] = []
    for moment in data["important_moments"]:
        if moment["include_in_minutes"]:
            who = f"{moment['label']}: " if moment["label"] else ""
            moments.append(f"- {clock(moment['start_ms'])} {who}“{moment['quote_snapshot']}”")
            if moment["note"]:
                moments.append("  Note: " + moment["note"])
    section("Important moments", moments)
    if not email_only:
        section(
            "Notes",
            [
                line
                for note in sorted(data["notes"], key=lambda n: (n["ordinal"], n["id"]))
                for line in (["### " + note["heading"], ""] if note["heading"] else [])
                + [note["body_markdown"], ""]
            ],
        )
    if include_transcript and not email_only:
        section(
            "Transcript",
            [
                f"**{clock(u['start_ms'])}**"
                + (f" {names[u['speaker_id']]}:" if u.get("speaker_id") in names else "")
                + " "
                + u["text"]
                + "\n"
                for u in data["transcript"]
            ],
        )
    return "\n".join(lines).rstrip() + "\n"


def srt(data: JSONDocument) -> str:
    def stamp(ms: int) -> str:
        seconds, millis = divmod(ms, 1000)
        minutes, seconds = divmod(seconds, 60)
        hours, minutes = divmod(minutes, 60)
        return f"{hours:02}:{minutes:02}:{seconds:02},{millis:03}"

    chunks: list[str] = []
    for index, u in enumerate(data["transcript"], 1):
        text = u["text"].replace("\x00", "").replace("-->", "—›").replace("\r", "")
        chunks.append(f"{index}\n{stamp(u['start_ms'])} --> {stamp(u['end_ms'])}\n{text}\n")
    return "\n".join(chunks)


def docx_bytes(text: str) -> bytes:
    """Minimal .docx (OOXML) rendering of the markdown export; no extra dependency."""
    from xml.sax.saxutils import escape

    def paragraph(content: str, *, bold: bool = False, size: int | None = None) -> str:
        props = ("<w:b/>" if bold else "") + (f'<w:sz w:val="{size}"/>' if size else "")
        run = (
            f"<w:r>{f'<w:rPr>{props}</w:rPr>' if props else ''}"
            f'<w:t xml:space="preserve">{escape(content)}</w:t></w:r>'
        )
        return f"<w:p>{run}</w:p>"

    paragraphs: list[str] = []
    for raw in text.splitlines():
        line = raw.replace("**", "").replace("`", "").strip()
        if not line:
            continue
        if line.startswith("# "):
            paragraphs.append(paragraph(line[2:], bold=True, size=36))
        elif line.startswith("## "):
            paragraphs.append(paragraph(line[3:], bold=True, size=28))
        elif line.startswith("### "):
            paragraphs.append(paragraph(line[4:], bold=True, size=24))
        elif line.startswith("- "):
            paragraphs.append(paragraph("• " + line[2:]))
        else:
            paragraphs.append(paragraph(line))
    document = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>'
        + "".join(paragraphs)
        + '<w:sectPr><w:pgSz w:w="11906" w:h="16838"/></w:sectPr></w:body></w:document>'
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
            "</Types>",
        )
        archive.writestr(
            "_rels/.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
            "</Relationships>",
        )
        archive.writestr("word/document.xml", document)
    return buffer.getvalue()


def export_meeting(w: Workspace, p: JSONDocument) -> JSONDocument:
    data = snapshot(w, p["meeting_id"])
    fmt = p.get("format", "markdown")
    name = (
        "".join(c if c.isalnum() or c in "-_ " else "_" for c in data["meeting"]["title"]).strip()[
            :100
        ]
        or "meeting"
    )
    require(
        fmt in ("markdown", "email", "pdf", "docx", "srt", "json"),
        "invalid_format",
        "Supported exports: markdown, email text, PDF, Word (DOCX), SRT and JSON.",
        status=422,
    )
    if fmt in ("markdown", "email"):
        body = markdown(
            data, bool(p.get("include_transcript", False)), email_only=fmt == "email"
        ).encode()
        mime = "text/markdown"
        suffix = "md"
    elif fmt == "srt":
        body = srt(data).encode()
        mime = "application/x-subrip"
        suffix = "srt"
    elif fmt == "json":
        if not p.get("include_transcript", False):
            data.pop("transcript", None)
        body = (canonical(data) + "\n").encode()
        mime = "application/json"
        suffix = "json"
    elif fmt == "docx":
        body = docx_bytes(markdown(data, bool(p.get("include_transcript", False))))
        mime = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        suffix = "docx"
    else:
        import reportlab
        from reportlab.lib import utils
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.ttfonts import TTFont
        from reportlab.pdfgen import canvas

        font = Path(reportlab.__file__).parent / "fonts" / "Vera.ttf"
        require(
            font.is_file(),
            "unicode_font_missing",
            "The bundled Unicode PDF font is missing.",
            status=503,
        )
        pdfmetrics.registerFont(TTFont("MeetingUnicode", str(font)))
        buffer = io.BytesIO()
        pdf = canvas.Canvas(buffer, pagesize=(595.28, 841.89), pageCompression=1)
        pdf.setTitle(data["meeting"]["title"])
        y = 795
        for line in markdown(data, bool(p.get("include_transcript", False))).splitlines():
            for wrapped in utils.simpleSplit(line, "MeetingUnicode", 10, 495):
                if y < 50:
                    pdf.showPage()
                    y = 795
                pdf.setFont("MeetingUnicode", 10)
                pdf.drawString(50, y, wrapped)
                y -= 14
            if not line:
                y -= 8
        pdf.save()
        body = buffer.getvalue()
        mime = "application/pdf"
        suffix = "pdf"
    return {
        "filename": name + "." + suffix,
        "media_type": mime,
        "encoding": "base64",
        "content": base64.b64encode(body).decode(),
        "sha256": hashlib.sha256(body).hexdigest(),
        "snapshot": {
            "meeting_revision": data["meeting"]["revision"],
            "transcript_revision": data["meeting"]["transcript_revision"],
            "note_revision": data["meeting"]["note_revision"],
        },
    }


def _prepare_backup(
    w: Workspace, p: JSONDocument, root: Path
) -> tuple[JSONDocument, list[tuple[str, Path, str | None]]]:
    require(
        not p.get("passphrase_secret_ref")
        or bool(p.get("_native_encryption") and p.get("file_grant")),
        "file_grant_required",
        "Passphrase backups require a native save destination and encryption broker.",
        status=422,
    )
    require(
        bool(
            p.get("plain_warning_accepted") is True
            or p.get("recipient")
            or p.get("_passphrase")
            or p.get("_native_encryption")
        ),
        "backup_encryption_required",
        "Choose passphrase encryption or explicitly acknowledge a plaintext backup.",
        status=422,
    )
    include_media = bool(p.get("include_media", False))
    db = root / "workspace.sqlite3"
    target = sqlite3.connect(db)
    try:
        target.row_factory = sqlite3.Row
        w.backup_to(target)
        manifest: JSONDocument = {
            "format": "meeting-assistant-backup",
            "version": 1,
            "schema_version": target.execute("PRAGMA user_version").fetchone()[0],
            "build_id": w.build_id,
            "created_at": now_ms(),
            "files": [],
            "excludes": [
                "vault secrets",
                "models",
                "runtimes",
                "cache",
                "raw logs",
                "temporary audio",
            ],
        }
        files: list[tuple[str, Path, str | None]] = [("workspace.sqlite3", db, None)]
        for row in target.execute("SELECT relative_path,sha256 FROM objects").fetchall():
            path = (w.root / row["relative_path"]).resolve()
            require(
                path.is_relative_to(w.root),
                "unsafe_path",
                "Object path escapes workspace.",
                status=422,
            )
            if path.is_file():
                files.append((row["relative_path"], path, None))
        if include_media:
            for media in target.execute(
                "SELECT relative_path,sha256 FROM media_segments WHERE state='committed' ORDER BY created_at,id"
            ).fetchall():
                path = (w.root / media["relative_path"]).resolve()
                require(
                    path.is_relative_to(w.root),
                    "unsafe_path",
                    "Media path escapes workspace.",
                    status=422,
                )
                files.append((media["relative_path"], path, str(media["sha256"])))
    finally:
        target.close()
    return manifest, files


def _package_backup(
    p: JSONDocument,
    root: Path,
    manifest: JSONDocument,
    files: list[tuple[str, Path, str | None]],
) -> JSONDocument:
    archive = root / "backup.zip"
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as output:
        for relative, path, expected_media_sha in files:
            if expected_media_sha is not None:
                require(
                    path.is_file(),
                    "media_hash_mismatch",
                    "Retained media is missing.",
                    status=409,
                )
            with path.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            if expected_media_sha is not None:
                require(
                    digest == expected_media_sha,
                    "media_hash_mismatch",
                    "Retained media changed.",
                    status=409,
                )
            manifest["files"].append(
                {"path": relative, "bytes": path.stat().st_size, "sha256": digest}
            )
            output.write(path, relative)
        output.writestr("manifest.json", canonical(manifest))
    if p.get("_output_path"):
        output_path = Path(p["_output_path"])
        output_path.parent.mkdir(exist_ok=True, mode=0o700)
        shutil.copyfile(archive, output_path)
        return {
            "filename": "meeting-assistant-" + str(now_ms()) + ".zip",
            "manifest": manifest,
            "staged": True,
        }
    require(
        archive.stat().st_size <= 256 * 1024 * 1024,
        "backup_memory_limit",
        "Use native streaming backup for archives larger than 256 MiB.",
        status=413,
    )
    body = archive.read_bytes()
    if p.get("_passphrase"):
        from pyrage import passphrase

        body = passphrase.encrypt(body, p["_passphrase"])
    elif p.get("recipient"):
        import pyrage

        body = pyrage.encrypt(body, [pyrage.x25519.Recipient.from_str(p["recipient"])])
    return {
        "filename": "meeting-assistant-"
        + str(now_ms())
        + "."
        + ("zip.age" if p.get("recipient") or p.get("_passphrase") else "zip"),
        "encoding": "base64",
        "content": base64.b64encode(body).decode(),
        "manifest": manifest,
        "sha256": hashlib.sha256(body).hexdigest(),
    }


def backup(w: Workspace, p: JSONDocument) -> JSONDocument:
    with tempfile.TemporaryDirectory(prefix="ma-backup-", dir=w.root) as temp:
        root = Path(temp)
        manifest, files = _prepare_backup(w, p, root)
        return _package_backup(p, root, manifest, files)


async def backup_async(w: Workspace, p: JSONDocument) -> JSONDocument:
    with tempfile.TemporaryDirectory(prefix="ma-backup-", dir=w.root) as temp:
        root = Path(temp)
        manifest, files = _prepare_backup(w, p, root)
        return await asyncio.to_thread(_package_backup, p, root, manifest, files)


_TRUSTED_COLLECTIONS = (
    "consents",
    "provider_connections",
    "integration_connections",
    "calendar_connections",
    "delivery_settings",
    "github_connections",
)


def _snapshot_outbound_trust(w: Workspace) -> dict[str, dict[str, JSONDocument]]:
    """Capture pre-restore outbound rows so restoring the user's own backup preserves trust."""
    return {
        collection: {item["id"]: item for item in all_items(w, collection)}
        for collection in _TRUSTED_COLLECTIONS
    }


def _sorted_strings(value: object) -> tuple[str, ...]:
    if isinstance(value, list):
        return tuple(sorted(str(x) for x in cast(list[object], value)))
    return ()


def _trust_key(collection: str, item: JSONDocument) -> tuple[object, ...]:
    if collection == "consents":
        return (
            item.get("purpose"),
            item.get("destination_fingerprint"),
            _sorted_strings(item.get("data_classes")),
            item.get("scope"),
            item.get("revoked_at") is None,
        )
    if collection == "provider_connections":
        endpoint = item.get("endpoint")
        if isinstance(endpoint, str) and endpoint.strip():
            try:
                endpoint = canonical_connection_fields(item)["endpoint"]
            except Exception:
                pass
        return (
            item.get("adapter_id"),
            endpoint,
            item.get("region"),
            item.get("auth_kind"),
            item.get("secret_ref"),
            item.get("declared_execution"),
        )
    if collection == "integration_connections":
        return (
            item.get("kind"),
            item.get("endpoint"),
            canonical(item.get("vault_refs") or {}),
            _sorted_strings(item.get("scopes")),
        )
    if collection == "calendar_connections":
        return (
            item.get("provider"),
            item.get("client_id"),
            item.get("secret_ref"),
            canonical(item.get("secret_refs") or {}),
        )
    if collection == "delivery_settings":
        return (
            item.get("transport"),
            item.get("destination"),
            _sorted_strings(item.get("recipients")),
            item.get("secret_ref"),
            item.get("project_id"),
            item.get("meeting_id"),
        )
    if collection == "github_connections":
        return (
            item.get("provider"),
            item.get("api_origin"),
            item.get("client_id"),
            item.get("secret_ref"),
            _sorted_strings(item.get("repositories")),
            item.get("credential_kind"),
        )
    return ()


def _is_trusted_row(
    collection: str, item: JSONDocument, prior: dict[str, dict[str, JSONDocument]]
) -> bool:
    existing = prior.get(collection, {}).get(item["id"])
    if existing is None:
        return False
    return _trust_key(collection, existing) == _trust_key(collection, item)


def _sanitize_restored_outbound_trust(
    w: Workspace, prior: dict[str, dict[str, JSONDocument]]
) -> JSONDocument:
    """Sanitize only untrusted (new or destination-modified) restored consents and connections."""
    revoked_at = now_ms()
    revoked_consents = 0
    for item in all_items(w, "consents"):
        if item.get("revoked_at") is None and not _is_trusted_row("consents", item, prior):
            w.put(
                "consents",
                item["id"],
                {"revoked_at": revoked_at, "revoked_reason": "restored_untrusted"},
                expected_revision=item["revision"],
            )
            revoked_consents += 1
    disabled_providers = 0
    for item in all_items(w, "provider_connections"):
        if item.get("declared_execution") != "local" and not _is_trusted_row(
            "provider_connections", item, prior
        ):
            w.put(
                "provider_connections",
                item["id"],
                {
                    "consent_revision": 0,
                    "enabled": False,
                    "secret_ref": None,
                },
                expected_revision=item["revision"],
            )
            disabled_providers += 1
    disabled_integrations = 0
    for item in all_items(w, "integration_connections"):
        if not _is_trusted_row("integration_connections", item, prior):
            w.put(
                "integration_connections",
                item["id"],
                {
                    "state": "disconnected",
                    "consent_revision": 0,
                    "vault_refs": {},
                },
                expected_revision=item["revision"],
            )
            disabled_integrations += 1
    disabled_calendars = 0
    for item in all_items(w, "calendar_connections"):
        if item.get("provider") != "manual" and not _is_trusted_row(
            "calendar_connections", item, prior
        ):
            w.put(
                "calendar_connections",
                item["id"],
                {"state": "disconnected", "enabled": False, "secret_ref": None},
                expected_revision=item["revision"],
            )
            disabled_calendars += 1
    disabled_delivery = 0
    for item in all_items(w, "delivery_settings"):
        if item.get("transport") != "local" and not _is_trusted_row(
            "delivery_settings", item, prior
        ):
            w.put(
                "delivery_settings",
                item["id"],
                {"enabled": False, "secret_ref": None},
                expected_revision=item["revision"],
            )
            disabled_delivery += 1
    disabled_github = 0
    for item in all_items(w, "github_connections"):
        if not _is_trusted_row("github_connections", item, prior):
            w.put(
                "github_connections",
                item["id"],
                {"enabled": False, "secret_ref": None},
                expected_revision=item["revision"],
            )
            disabled_github += 1
    return {
        "revoked_consents": revoked_consents,
        "disabled_provider_connections": disabled_providers,
        "disabled_integration_connections": disabled_integrations,
        "disabled_calendar_connections": disabled_calendars,
        "disabled_delivery_settings": disabled_delivery,
        "disabled_github_connections": disabled_github,
        "outbound_review_required": bool(
            revoked_consents
            or disabled_providers
            or disabled_integrations
            or disabled_calendars
            or disabled_delivery
            or disabled_github
        ),
    }


def validate_restore(archive: Path, destination: Path) -> JSONDocument:
    require(
        not destination.exists(),
        "restore_destination_exists",
        "Restore validates into a new directory and never overwrites an existing workspace.",
        status=409,
    )
    require(
        archive.stat().st_size <= 10 * 1024**3,
        "backup_too_large",
        "Backup exceeds 10 GiB validation limit.",
        status=413,
    )
    destination.mkdir(parents=True, mode=0o700)
    try:
        with zipfile.ZipFile(archive) as source:
            entries = source.infolist()
            require(
                len(entries) <= 100000,
                "backup_too_many_files",
                "Backup contains too many entries.",
                status=413,
            )
            require(
                sum(e.file_size for e in entries) <= 20 * 1024**3,
                "backup_expansion_limit",
                "Expanded backup exceeds 20 GiB.",
                status=413,
            )
            manifest: JSONDocument = json.loads(source.read("manifest.json"))
            require(
                manifest.get("format") == "meeting-assistant-backup"
                and manifest.get("version") == 1,
                "unsupported_backup",
                "Unsupported backup format.",
                status=422,
            )
            expected: dict[str, JSONDocument] = {
                entry["path"]: entry for entry in manifest["files"]
            }
            require(
                len(expected) == len(manifest["files"]),
                "duplicate_backup_entry",
                "Backup manifest contains duplicate paths.",
                status=422,
            )
            require(
                "workspace.sqlite3" in expected,
                "missing_backup_database",
                "Backup must contain its indexed workspace database.",
                status=422,
            )
            seen: set[str] = set()
            for entry in entries:
                parts = PurePosixPath(entry.filename.replace("\\", "/"))
                require(
                    not parts.is_absolute()
                    and ".." not in parts.parts
                    and ":" not in entry.filename
                    and entry.filename not in seen,
                    "unsafe_backup_path",
                    "Backup path is unsafe or duplicated.",
                    status=422,
                )
                seen.add(entry.filename)
                require(
                    (entry.external_attr >> 16) & 0o170000 != 0o120000,
                    "backup_symlink",
                    "Backup symlinks are forbidden.",
                    status=422,
                )
                if entry.filename == "manifest.json":
                    continue
                require(
                    entry.filename in expected,
                    "unexpected_backup_entry",
                    "Backup contains an unindexed file.",
                    status=422,
                )
                indexed = expected[entry.filename]
                target = destination.joinpath(*parts.parts)
                target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                digest = hashlib.sha256()
                size = 0
                with source.open(entry) as input_stream, target.open("xb") as output_stream:
                    while chunk := input_stream.read(262144):
                        size += len(chunk)
                        require(
                            size <= indexed["bytes"],
                            "backup_size_mismatch",
                            "Backup entry exceeds its declared size.",
                            status=422,
                        )
                        digest.update(chunk)
                        output_stream.write(chunk)
                require(
                    size == indexed["bytes"] and digest.hexdigest() == indexed["sha256"],
                    "backup_hash_mismatch",
                    "Backup integrity validation failed.",
                    status=422,
                )
                target.chmod(0o600)
            require(
                set(expected) <= seen,
                "missing_backup_entry",
                "Backup manifest lists a missing file.",
                status=422,
            )
        db = sqlite3.connect(destination / "workspace.sqlite3")
        try:
            from meeting_assistant.infrastructure.sqlite.store import (
                CURRENT_SCHEMA_VERSION,
                validate_database_schema,
            )

            version = db.execute("PRAGMA user_version").fetchone()[0]
            require(
                version == manifest.get("schema_version")
                and 1 <= version <= CURRENT_SCHEMA_VERSION,
                "unsupported_backup_schema",
                "Backup schema is mismatched or requires a newer engine.",
                status=422,
            )
            require(
                db.execute("PRAGMA integrity_check").fetchone()[0] == "ok",
                "backup_database_corrupt",
                "Restored database failed integrity check.",
                status=422,
            )
            require(
                not db.execute("PRAGMA foreign_key_check").fetchall(),
                "backup_foreign_keys",
                "Restored database failed ownership checks.",
                status=422,
            )
            validate_database_schema(db)
        finally:
            db.close()
        return {
            "validated": True,
            "workspace": str(destination),
            "manifest": manifest,
            "activation_required": True,
            "rollback_workspace_retained": True,
        }
    except BaseException:
        shutil.rmtree(destination, ignore_errors=True)
        raise


def register_import_export(w: Workspace, r: CommandRegistry) -> None:
    async def export_command(p: JSONDocument) -> JSONDocument:
        result = export_meeting(w, p)
        if p.get("format", "markdown") in ("markdown", "email"):
            result["text"] = base64.b64decode(result["content"]).decode("utf-8")
        if p.get("file_grant"):
            relative = "staging/" + new_id() + ".export"
            staged = w.root / relative
            staged.parent.mkdir(exist_ok=True, mode=0o700)
            try:
                staged.write_bytes(base64.b64decode(result["content"]))
                staged.chmod(0o600)
                saved = await w.native(
                    "file.write",
                    {
                        "grant_id": p["file_grant"],
                        "source_relative_path": relative,
                        "filename": result["filename"],
                        "media_type": result["media_type"],
                    },
                )
                result = {
                    key: value
                    for key, value in result.items()
                    if key not in ("content", "encoding", "text")
                }
                result["saved"] = True
                result["save_result"] = saved
            finally:
                staged.unlink(missing_ok=True)
        return result

    async def backup_command(p: JSONDocument) -> JSONDocument:
        if p.get("file_grant") and not p.get("passphrase_secret_ref") and not p.get("recipient"):
            relative = "staging/" + new_id() + ".backup"
            staged = w.root / relative
            try:
                result = await backup_async(w, {**p, "_output_path": str(staged)})
                saved = await w.native(
                    "file.write",
                    {
                        "grant_id": p["file_grant"],
                        "source_relative_path": relative,
                        "filename": result["filename"],
                        "media_type": "application/zip",
                    },
                )
                return {**result, "saved": True, "encrypted": False, "save_result": saved}
            finally:
                staged.unlink(missing_ok=True)
        if p.get("passphrase_secret_ref") and p.get("file_grant"):
            relative = "staging/" + new_id() + ".backup"
            staged = w.root / relative
            try:
                result = await backup_async(
                    w, {**p, "_native_encryption": True, "_output_path": str(staged)}
                )
                encrypted = await w.native(
                    "backup.encrypt",
                    {
                        "input_relative_path": relative,
                        "output_grant": p["file_grant"],
                        "passphrase_secret_ref": p["passphrase_secret_ref"],
                    },
                )
                return {
                    **result,
                    "filename": result["filename"] + ".age",
                    "saved": True,
                    "encrypted": True,
                    **encrypted,
                }
            finally:
                staged.unlink(missing_ok=True)
        result = await backup_async(w, p)
        if p.get("file_grant"):
            relative = "staging/" + new_id() + ".backup"
            staged = w.root / relative
            staged.parent.mkdir(exist_ok=True, mode=0o700)
            try:
                staged.write_bytes(base64.b64decode(result["content"]))
                staged.chmod(0o600)
                saved = await w.native(
                    "file.write",
                    {
                        "grant_id": p["file_grant"],
                        "source_relative_path": relative,
                        "filename": result["filename"],
                        "media_type": "application/octet-stream",
                    },
                )
                result = {
                    key: value
                    for key, value in result.items()
                    if key not in ("content", "encoding")
                }
                result["saved"] = True
                result["save_result"] = saved
            finally:
                staged.unlink(missing_ok=True)
        return result

    r["export.create"] = export_command
    r["backup.create"] = backup_command

    async def resolve(p: JSONDocument, purpose: str) -> Path:
        if p.get("_trusted_path"):
            return Path(p["_trusted_path"]).resolve()
        grant = p.get("grant_id", p.get("file_grant"))
        require(
            isinstance(grant, str),
            "file_grant_required",
            "Select a file through the native file dialog.",
            status=422,
        )
        assert isinstance(grant, str)
        response = await w.native("file.resolve", {"grant_id": grant, "purpose": purpose})
        require(
            isinstance(response.get("path"), str),
            "file_grant_invalid",
            "Native file grant did not resolve.",
            status=403,
        )
        return Path(response["path"]).resolve()

    async def preview(p: JSONDocument) -> JSONDocument:
        return legacy_preview(await resolve(p, "legacy_import"))

    async def legacy(p: JSONDocument) -> JSONDocument:
        return import_legacy(w, await resolve(p, "legacy_import"), p)

    async def restore(p: JSONDocument) -> JSONDocument:
        validate_only = bool(p.get("validate_only"))
        reservation_id: str | None = None
        if not validate_only:
            require(
                w.maintenance_reservation is None,
                "maintenance_active",
                "Another workspace maintenance operation is already in progress.",
                status=409,
            )
            require(
                not w.active_meetings(),
                "restore_capture_active",
                "Stop and preserve capture before restoring.",
            )
            require(
                not w.list("jobs", {"status": "running"}),
                "restore_jobs_active",
                "Wait for running jobs before switching workspace.",
            )
            reservation_id = new_id()
            w.maintenance_reservation = {
                "reservation_id": reservation_id,
                "operation": "backup.restore",
                "started_at": now_ms(),
            }
        else:
            require(
                not w.active_meetings(),
                "restore_capture_active",
                "Stop and preserve capture before restoring.",
            )
            require(
                not w.list("jobs", {"status": "running"}),
                "restore_jobs_active",
                "Wait for running jobs before switching workspace.",
            )
        staged_archive = None
        try:
            if p.get("passphrase_secret_ref"):
                relative = "staging/" + new_id() + ".backup"
                staged_archive = w.root / relative
                staged_archive.parent.mkdir(exist_ok=True, mode=0o700)
                await w.native(
                    "backup.decrypt",
                    {
                        "input_grant": p.get("grant_id", p.get("file_grant")),
                        "output_relative_path": relative,
                        "passphrase_secret_ref": p["passphrase_secret_ref"],
                    },
                )
                path = staged_archive
            else:
                path = await resolve(p, "restore")
            destination = w.root.parent / ("restored-" + new_id())
            if p.get("_passphrase"):
                from pyrage import passphrase

                require(
                    path.stat().st_size <= 256 * 1024 * 1024,
                    "restore_memory_limit",
                    "Use native streaming restore for encrypted archives larger than 256 MiB.",
                    status=413,
                )
                decrypted = await asyncio.to_thread(
                    passphrase.decrypt, path.read_bytes(), p["_passphrase"]
                )
                staged_archive = w.root / "staging" / (new_id() + ".backup")
                staged_archive.parent.mkdir(exist_ok=True, mode=0o700)
                staged_archive.write_bytes(decrypted)
                path = staged_archive
            result = await asyncio.to_thread(validate_restore, path, destination)
            if validate_only:
                return result
            require(
                not w.active_meetings(),
                "restore_capture_active",
                "Stop and preserve capture before restoring.",
            )
            require(
                not w.list("jobs", {"status": "running"}),
                "restore_jobs_active",
                "Wait for running jobs before switching workspace.",
            )
            prior_trust = _snapshot_outbound_trust(w)
            rollback = w.activate_restored(destination)
            with w.transaction():
                w.run_id = new_id()
                w.connection.execute(
                    "UPDATE process_runs SET ended_at=? WHERE ended_at IS NULL", (now_ms(),)
                )
                w.connection.execute(
                    "INSERT INTO process_runs VALUES(?,?,?,?,NULL)",
                    (w.run_id, os.getpid(), now_ms(), now_ms()),
                )
                w.connection.execute("UPDATE deliveries SET state='unknown' WHERE state='sending'")
                w.connection.execute("UPDATE issue_links SET state='unknown' WHERE state='sending'")
                w.connection.execute(
                    "UPDATE jobs SET status='queued',lease_owner=NULL,lease_until=NULL WHERE status='running'"
                )
                w.interrupt_live_meetings(
                    "This meeting was recording when the backup was made. Everything transcribed before then is kept."
                )
                normalize_legacy_provider_consents(w)
                trust_reset = _sanitize_restored_outbound_trust(w, prior_trust)
                w.emit(
                    "workspace.restored",
                    {"rollback_retained": True, **trust_reset},
                )
            return {
                **result,
                "activated": True,
                "activation_required": False,
                "rollback_workspace": str(rollback),
                **trust_reset,
            }
        finally:
            if staged_archive:
                staged_archive.unlink(missing_ok=True)
            if (
                reservation_id is not None
                and w.maintenance_reservation is not None
                and w.maintenance_reservation.get("reservation_id") == reservation_id
            ):
                w.maintenance_reservation = None

    r["legacy.preview"] = preview
    r["legacy.import"] = legacy
    r["backup.restore"] = restore

    async def media_delete(p: JSONDocument) -> JSONDocument:
        with w.transaction():
            media = w.require_item("media_segments", p["id"])
            w.connection.execute(
                "UPDATE jobs SET cancellation_requested=1 WHERE meeting_id=? AND kind IN('retranscribe','media_import')",
                (media["meeting_id"],),
            )
            result = w.put(
                "media_segments",
                media["id"],
                {"state": "purge_pending"},
                expected_revision=p.get("expected_revision"),
            )
            job = w.queue_job(
                "purge_media",
                {"paths": [media["relative_path"]], "media_ids": [media["id"]]},
                meeting_id=media["meeting_id"],
            )
            return {"item": result, "job": job}

    r["media.delete"] = media_delete
