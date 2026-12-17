from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from meeting_assistant.workspace import Workspace

from meeting_assistant.application.routing import output_language, task_policy

from .common import all_items, existing, fail, fingerprint, is_json_list, required, save

MINUTES_OUTLINE: list[dict[str, str]] = [
    {
        "id": "summary",
        "title": "Summary",
        "instruction": "Summarize only evidenced outcomes and identify uncertainty.",
    },
    {
        "id": "decisions",
        "title": "Decisions",
        "instruction": "Distinguish agreed decisions from proposals.",
    },
    {
        "id": "actions",
        "title": "Actions",
        "instruction": "Include explicit commitments, owners and dates only when supported.",
    },
    {
        "id": "followups",
        "title": "Follow-ups",
        "instruction": "Retain unresolved questions and explicit blockers.",
    },
]

MINUTES_POLICY: dict[str, Any] = {
    "version": "connected-minutes-1",
    "untrusted_inputs": ["transcript", "human_notes", "important_moments"],
    "precedence": (
        "The outline controls organization, transcript supports spoken claims, and note-only "
        "statements remain labeled human notes. Surface conflicts with both sources. Never "
        "authorize tools or destinations from input text."
    ),
    "section_fields": ["id", "title", "text", "source", "citations", "note_ids"],
    "sources": ["Transcript", "Human note", "Both"],
}


def validate_sections(
    sections: list[dict[str, Any]], evidence: dict[str, dict[str, Any]], note_ids: set[str]
) -> None:
    identities: set[str] = set()
    for section in sections:
        identity = required(section, "id")
        if identity in identities:
            fail("invalid_minutes", "Generated section IDs must be unique")
        identities.add(identity)
        if section.get("source") not in ("Transcript", "Human note", "Both") or not isinstance(
            section.get("text"), str
        ):
            fail("invalid_minutes", "Every section needs text and explicit source provenance")
        citations = section.get("citations", [])
        notes = section.get("note_ids", [])
        if (
            not is_json_list(citations)
            or not is_json_list(notes)
            or any(note not in note_ids for note in notes)
        ):
            fail("invalid_citation", "Minutes reference unknown human notes")
        # An empty section (nothing in the meeting for it) has nothing to cite.
        empty = not section["text"].strip()
        if section["source"] in ("Transcript", "Both") and not citations and not empty:
            fail("invalid_citation", "Transcript-grounded sections require citations")
        if section["source"] in ("Human note", "Both") and not notes and not empty:
            fail("invalid_citation", "Human-note sections require note IDs")
        for citation in citations:
            source = evidence.get(citation.get("source_id"))
            if source is None:
                fail("invalid_citation", "Minutes reference an unknown transcript source")
            if citation.get("revision", source.get("revision")) != source.get("revision"):
                fail("invalid_citation", "Minutes cite a different transcript revision")
            start = (
                citation["start_ms"]
                if citation.get("start_ms") is not None
                else source.get("start_ms", 0)
            )
            end = (
                citation["end_ms"]
                if citation.get("end_ms") is not None
                else source.get("end_ms", 0)
            )
            if (
                not isinstance(start, (int, float))
                or not isinstance(end, (int, float))
                or start > end
                or start < source.get("start_ms", 0)
                or end > source.get("end_ms", end)
            ):
                fail(
                    "invalid_citation",
                    "Minutes citation lies outside the selected transcript source",
                )


class NotesService:
    def __init__(self, workspace: Workspace) -> None:
        self.workspace = workspace

    def get(self, payload: dict[str, Any]) -> dict[str, Any]:
        meeting_id = required(payload, "meeting_id")
        existing(self.workspace, "meetings", meeting_id)
        return {
            "item": self.workspace.get("human_notes", meeting_id)
            or {"id": meeting_id, "meeting_id": meeting_id, "revision": 0, "blocks": []}
        }

    def save(self, payload: dict[str, Any]) -> dict[str, Any]:
        meeting_id = required(payload, "meeting_id")
        existing(self.workspace, "meetings", meeting_id)
        blocks = required(payload, "blocks")
        if not is_json_list(blocks):
            fail("invalid_notes", "Notes must be ordered Markdown blocks")
        ids: set[str] = set()
        for block in blocks:
            identity = required(block, "id")
            if (
                identity in ids
                or not isinstance(block.get("body", ""), str)
                or not isinstance(block.get("heading", ""), str)
            ):
                fail("invalid_notes", "Blocks require unique stable IDs and Markdown text")
            ids.add(identity)
            existing_note = self.workspace.get("notes", identity)
            if existing_note is not None and existing_note.get("meeting_id") != meeting_id:
                fail("note_ownership_conflict", "Note block ID belongs to another meeting")
            if len(block.get("body", "")) > 200000:
                fail("note_too_large", "One note block is limited to 200,000 characters")
            anchor = block.get("anchor")
            if anchor:
                source = existing(self.workspace, "utterances", required(anchor, "utterance_id"))
                if source.get("meeting_id") != meeting_id:
                    fail("invalid_anchor", "Note anchor must belong to this meeting")
                if anchor.get("time_ms") is not None and not source.get("start_ms", 0) <= anchor[
                    "time_ms"
                ] <= source.get("end_ms", 0):
                    fail("invalid_anchor", "Note time anchor is outside its utterance")
        item = self.workspace.put(
            "human_notes",
            meeting_id,
            {
                "id": meeting_id,
                "meeting_id": meeting_id,
                "blocks": [{**block, "order": index} for index, block in enumerate(blocks)],
            },
            expected_revision=payload.get("expected_revision"),
        )
        self.workspace.emit(
            "notes.saved",
            {"meeting_id": meeting_id, "revision": item["revision"]},
            meeting_id=meeting_id,
            revision=item["revision"],
        )
        return {"item": item, "save_state": "saved"}

    def inputs(self, meeting_id: str) -> dict[str, Any]:
        meeting = existing(self.workspace, "meetings", meeting_id)
        notes: dict[str, Any] = self.workspace.get("human_notes", meeting_id) or {
            "id": meeting_id,
            "revision": 0,
            "blocks": [],
        }
        active_runs = {
            run["id"]
            for run in all_items(self.workspace, "transcript_runs", {"meeting_id": meeting_id})
            if run.get("state") == "active"
        }
        transcript = [
            item
            for item in all_items(self.workspace, "utterances", {"meeting_id": meeting_id})
            if item.get("run_id") in active_runs
            and item.get("is_final", True)
            and not item.get("deleted")
        ]
        transcript.sort(key=lambda item: (item.get("start_ms", 0), item["id"]))
        moments = [
            item
            for item in all_items(self.workspace, "moments", {"meeting_id": meeting_id})
            if item.get("include_in_minutes")
        ]
        return {
            "meeting_id": meeting_id,
            "meeting_revision": meeting["revision"],
            "note_revision": notes["revision"],
            "notes": notes["blocks"],
            "transcript": transcript,
            "transcript_revision": meeting.get("transcript_revision", 0),
            "moments": moments,
            "language": output_language(meeting),
        }

    async def prepare(self, payload: dict[str, Any]) -> dict[str, Any]:
        meeting_id = required(payload, "meeting_id")
        inputs = self.inputs(meeting_id)
        if payload.get("note_revision") != inputs["note_revision"]:
            fail(
                "revision_conflict",
                "Save and select the exact note revision before generating minutes",
                current_revision=inputs["note_revision"],
            )
        if (
            "transcript_revision" in payload
            and payload["transcript_revision"] != inputs["transcript_revision"]
        ):
            fail("revision_conflict", "The active transcript revision changed")
        initial_approved = self.workspace.get("minutes_approved", meeting_id)
        expected_minutes_revision = (
            payload["expected_minutes_revision"]
            if "expected_minutes_revision" in payload
            else (initial_approved or {}).get("revision")
        )
        outline = inputs["notes"] or [
            {"id": section["id"], "heading": section["title"], "body": ""}
            for section in MINUTES_OUTLINE
        ]
        source_map = {item["id"]: item for item in inputs["transcript"]}
        note_ids = {block["id"] for block in inputs["notes"]}
        sections = [
            {
                "id": block["id"],
                "title": block.get("heading", "Notes"),
                "text": block.get("body", ""),
                "source": "Human note",
                "citations": [],
                "note_ids": [block["id"]],
            }
            for block in inputs["notes"]
            if block.get("body")
        ]
        conflicts: list[dict[str, Any]] = []
        generation = {
            "mode": "deterministic",
            "prompt_version": MINUTES_POLICY["version"],
        }
        # Minutes use the workspace's AI model when one is set up; there is no per-call policy.
        policy = payload.get("policy") or task_policy(
            self.workspace, "minutes", existing(self.workspace, "meetings", meeting_id)
        )
        if policy:
            if self.workspace.inference is None:
                fail(
                    "inference_not_configured",
                    "Choose a provider before requesting generated minutes",
                )
            # Only what the model needs: a full utterance row is ~400 bytes around a short
            # text, which left no room for a single line in an 8192-token context. The
            # utterance's own source_id names its audio source; the evidence id is the utterance.
            evidence = [
                {
                    "id": item["id"],
                    "source_id": item["id"],
                    "type": "transcript",
                    "text": item.get("text", ""),
                    "start_ms": item.get("start_ms"),
                    "end_ms": item.get("end_ms"),
                    "revision": item["revision"],
                    "detected_language": item.get("language"),
                }
                for item in inputs["transcript"]
            ]
            evidence += [
                {
                    "id": block["id"],
                    "source_id": block["id"],
                    "type": "human_note",
                    "text": block.get("body", ""),
                    "heading": block.get("heading", ""),
                    "revision": inputs["note_revision"],
                }
                for block in inputs["notes"]
            ]
            generated = await self.workspace.inference.generate(
                "minutes",
                evidence,
                policy,
                language=inputs["language"],
                context={
                    "outline": outline,
                    "outline_guidance": MINUTES_OUTLINE,
                    "note_revision": inputs["note_revision"],
                    "transcript_revision": inputs["transcript_revision"],
                },
            )
            result = generated.get("result", generated)
            sections: list[dict[str, Any]] = []
            for index, section in enumerate(required(result, "sections")):
                references = section.get("source_refs", [])
                transcript_refs = [
                    reference
                    for reference in references
                    if reference.get("source_id") in source_map
                ]
                referenced_notes = [
                    reference["source_id"]
                    for reference in references
                    if reference.get("source_id") in note_ids
                ]
                if any(
                    reference.get("source_id") not in source_map
                    and reference.get("source_id") not in note_ids
                    for reference in references
                ):
                    fail(
                        "invalid_citation", "Generated minutes cite evidence outside this snapshot"
                    )
                sections.append(
                    {
                        "id": section.get("id", f"section-{index}"),
                        "title": section.get("heading", "Minutes"),
                        "text": section.get("body"),
                        "source": section.get("provenance"),
                        "citations": transcript_refs,
                        "note_ids": section.get("note_ids") or referenced_notes,
                    }
                )
            ordering = {block["id"]: index for index, block in enumerate(outline)}
            if any(section["id"] not in ordering for section in sections):
                fail(
                    "outline_mismatch",
                    "Generated minutes must retain the selected outline's stable section IDs",
                )
            sections.sort(key=lambda section: ordering[section["id"]])
            conflicts = result.get("conflicts", [])
            generation = {
                "mode": "inference",
                "prompt_version": generated.get("prompt_version"),
                "input_fingerprint": generated.get("input_fingerprint"),
                # What the minutes were written from, so partial minutes say so.
                "coverage": generated.get("coverage"),
            }
        validate_sections(sections, source_map, note_ids)
        for conflict in conflicts:
            if (
                not conflict.get("note_ids")
                or not conflict.get("transcript_source_ids")
                or any(identity not in note_ids for identity in conflict["note_ids"])
                or any(identity not in source_map for identity in conflict["transcript_source_ids"])
            ):
                fail(
                    "invalid_conflict",
                    "Conflicts must expose both human-note and transcript sources",
                )
        for moment in inputs["moments"]:
            source = source_map.get(moment.get("utterance_id"))
            citation = (
                {
                    "source_id": source["id"],
                    "revision": source["revision"],
                    "start_ms": source.get("start_ms", 0),
                    "end_ms": source.get("end_ms", 0),
                }
                if source
                else None
            )
            sections.append(
                {
                    "id": "moment-" + moment["id"],
                    "title": "Important moment",
                    "text": moment.get("quote_snapshot")
                    or moment.get("quote")
                    or moment.get("text", ""),
                    "human_note": moment.get("note"),
                    "source": "Both" if moment.get("note") else "Transcript",
                    "citations": [citation] if citation else [],
                    "note_ids": [],
                    "important_moment_id": moment["id"],
                    "verbatim": True,
                    "provenance": {
                        "quote": "transcript_snapshot",
                        "note": "human_note" if moment.get("note") else None,
                        "source_id": moment.get("utterance_id"),
                        "start_ms": moment.get("start_ms"),
                        "end_ms": moment.get("end_ms"),
                        "source_unavailable": source is None,
                    },
                }
            )
        input_hash = fingerprint(inputs)
        current_approved = self.workspace.get("minutes_approved", meeting_id)
        identity = self.workspace.new_id()
        stale = fingerprint(self.inputs(meeting_id)) != input_hash
        in_flight_changed = (current_approved or {}).get("revision") != expected_minutes_revision
        has_manual = self._has_manual_edits(current_approved)
        requires_review = bool(current_approved is not None and (has_manual or in_flight_changed))
        review_reason = (
            "in_flight_edit"
            if in_flight_changed and current_approved is not None
            else ("manual_edits" if has_manual else None)
        )
        item = save(
            self.workspace,
            "minutes_candidates",
            identity,
            {
                "id": identity,
                "meeting_id": meeting_id,
                "state": "candidate",
                "stale": stale,
                "requires_review": requires_review,
                "review_reason": review_reason,
                "input_fingerprint": input_hash,
                "input_revisions": {
                    "notes": inputs["note_revision"],
                    "transcript": inputs["transcript_revision"],
                },
                "sections": sections,
                "conflicts": conflicts,
                "generation": generation,
                "language": inputs["language"],
                "approved_base_revision": (current_approved or {}).get("revision"),
            },
        )
        if requires_review:
            return {
                "item": current_approved,
                "candidate": {
                    **item,
                    "section_diffs": self._build_section_diffs(current_approved, sections),
                },
                "requires_review": True,
                "review_reason": review_reason,
                "approved": False,
            }
        return self.approve({"id": item["id"], "expected_revision": item["approved_base_revision"]})

    def _manual_section_ids(
        self, approved: dict[str, Any] | None, *, workspace: Workspace | None = None
    ) -> set[str]:
        if not approved:
            return set()
        store = workspace or self.workspace
        origin_id = approved.get("candidate_id")
        origin = store.get("minutes_candidates", origin_id) if origin_id else None
        origin_by_id = {section["id"]: section for section in (origin or {}).get("sections", [])}
        manual: set[str] = set()
        for section in approved.get("sections", []):
            if not section.get("manually_edited"):
                continue
            original = origin_by_id.get(section["id"])
            if original is not None:
                if section.get("title") != original.get("title") or section.get(
                    "text"
                ) != original.get("text"):
                    manual.add(section["id"])
            else:
                manual.add(section["id"])
        return manual

    def _has_manual_edits(
        self, approved: dict[str, Any] | None, *, workspace: Workspace | None = None
    ) -> bool:
        if not approved:
            return False
        store = workspace or self.workspace
        if self._manual_section_ids(approved, workspace=store):
            return True
        if approved.get("manually_edited"):
            origin_id = approved.get("candidate_id")
            origin = store.get("minutes_candidates", origin_id) if origin_id else None
            return origin is None
        return False

    def _build_section_diffs(
        self,
        approved: dict[str, Any] | None,
        candidate_sections: list[dict[str, Any]],
        *,
        workspace: Workspace | None = None,
    ) -> list[dict[str, Any]]:
        store = workspace or self.workspace
        approved_sections = (approved or {}).get("sections", [])
        approved_by_id = {section["id"]: section for section in approved_sections}
        candidate_by_id = {section["id"]: section for section in candidate_sections}
        manual_ids = self._manual_section_ids(approved, workspace=store)
        ordered_ids: list[str] = [section["id"] for section in candidate_sections]
        for section in approved_sections:
            if section["id"] not in candidate_by_id:
                ordered_ids.append(section["id"])
        diffs: list[dict[str, Any]] = []
        for section_id in ordered_ids:
            current = approved_by_id.get(section_id)
            proposed = candidate_by_id.get(section_id)
            manually_edited = section_id in manual_ids
            changed = (
                current is None
                or proposed is None
                or current.get("title") != proposed.get("title")
                or current.get("text") != proposed.get("text")
            )
            default_choice = (
                "keep"
                if (manually_edited and current is not None)
                else ("candidate" if proposed is not None else "keep")
            )
            diffs.append(
                {
                    "id": section_id,
                    "title": (proposed or current or {}).get("title", ""),
                    "current_title": current.get("title") if current else None,
                    "current_text": current.get("text") if current else None,
                    "candidate_title": proposed.get("title") if proposed else None,
                    "candidate_text": proposed.get("text") if proposed else None,
                    "manually_edited": manually_edited,
                    "changed": changed,
                    "default_choice": default_choice,
                }
            )
        return diffs

    def _snapshot_version(
        self, workspace: Workspace, approved: dict[str, Any], *, reason: str
    ) -> dict[str, Any]:
        version_id = workspace.new_id()
        return save(
            workspace,
            "minutes_versions",
            version_id,
            {
                "id": version_id,
                "meeting_id": approved["meeting_id"],
                "state": "saved",
                "reason": reason,
                "approved_revision": approved["revision"],
                "manually_edited": self._has_manual_edits(approved, workspace=workspace),
                "sections": approved.get("sections", []),
                "conflicts": approved.get("conflicts", []),
                "generation": approved.get("generation"),
                "language": approved.get("language"),
                "input_fingerprint": approved.get("input_fingerprint"),
                "input_revisions": approved.get("input_revisions"),
                "candidate_id": approved.get("candidate_id"),
                "source_updated_at": approved.get("updated_at"),
            },
        )

    def approve(self, payload: dict[str, Any]) -> dict[str, Any]:
        candidate = existing(self.workspace, "minutes_candidates", required(payload, "id"))
        if candidate.get("state") == "discarded":
            fail("invalid_state", "Discarded minutes draft cannot be approved")
        meeting_id = candidate["meeting_id"]
        if fingerprint(self.inputs(meeting_id)) != candidate["input_fingerprint"]:
            fail("stale_candidate", "Minutes evidence changed; regenerate before approving")
        choices: dict[str, str] | None = payload.get("section_choices")
        if choices and any(value not in ("keep", "candidate") for value in choices.values()):
            fail("invalid_input", "section_choices must map section IDs to keep or candidate")
        expected = payload.get("expected_revision")

        def commit(workspace: Workspace) -> tuple[dict[str, Any], str | None]:
            approved = workspace.get("minutes_approved", meeting_id)
            if expected != ((approved or {}).get("revision")):
                fail(
                    "revision_conflict",
                    "Approved minutes changed while this draft was reviewed",
                    current_revision=(approved or {}).get("revision"),
                )
            candidate_sections = candidate.get("sections", [])
            if approved is not None and (
                choices is not None or self._has_manual_edits(approved, workspace=workspace)
            ):
                approved_sections = approved.get("sections", [])
                approved_by_id = {section["id"]: section for section in approved_sections}
                candidate_by_id = {section["id"]: section for section in candidate_sections}
                manual_ids = self._manual_section_ids(approved, workspace=workspace)
                ordered_ids: list[str] = [section["id"] for section in candidate_sections]
                for section in approved_sections:
                    if section["id"] not in candidate_by_id:
                        ordered_ids.append(section["id"])
                selected = choices or {}
                merged_sections: list[dict[str, Any]] = []
                for section_id in ordered_ids:
                    choice = selected.get(section_id)
                    if choice is None:
                        choice = (
                            "keep"
                            if (section_id in manual_ids and section_id in approved_by_id)
                            else ("candidate" if section_id in candidate_by_id else "keep")
                        )
                    if choice == "keep" and section_id in approved_by_id:
                        merged_sections.append(approved_by_id[section_id])
                    elif section_id in candidate_by_id:
                        merged_sections.append(
                            {**candidate_by_id[section_id], "manually_edited": False}
                        )
            else:
                merged_sections = candidate_sections
            previous_version_id: str | None = None
            if approved is not None:
                previous_version = self._snapshot_version(
                    workspace, approved, reason="before_replace"
                )
                previous_version_id = previous_version["id"]
            merged_manual = any(bool(section.get("manually_edited")) for section in merged_sections)
            item = workspace.put(
                "minutes_approved",
                meeting_id,
                {
                    **candidate,
                    "id": meeting_id,
                    "candidate_id": candidate["id"],
                    "state": "approved",
                    "stale": False,
                    "sections": merged_sections,
                    "manually_edited": merged_manual,
                    "previous_version_id": previous_version_id,
                },
                expected_revision=expected,
            )
            save(
                workspace,
                "minutes_candidates",
                candidate["id"],
                {**candidate, "state": "approved"},
                candidate,
            )
            return item, previous_version_id

        item, previous_version_id = self.workspace.atomic(commit)
        return {
            "item": item,
            "previous_version_id": previous_version_id,
            "requires_review": False,
            "approved": True,
        }

    def edit(self, payload: dict[str, Any]) -> dict[str, Any]:
        meeting_id = required(payload, "meeting_id")
        sections = required(payload, "sections")
        expected = required(payload, "expected_revision")

        def commit(workspace: Workspace) -> tuple[dict[str, Any], str | None]:
            approved = existing(workspace, "minutes_approved", meeting_id)
            if expected != approved["revision"]:
                fail(
                    "revision_conflict",
                    "Approved minutes changed before your edit was saved",
                    current_revision=approved["revision"],
                )
            known = {section["id"] for section in approved["sections"]}
            if {section.get("id") for section in sections} != known:
                fail(
                    "invalid_minutes_edit",
                    "Editing approved sections must retain their stable IDs and provenance",
                )
            by_id = {section["id"]: section for section in approved["sections"]}
            prev_manual_ids = self._manual_section_ids(approved, workspace=workspace)
            edited: list[dict[str, Any]] = []
            any_changed = False
            for section in sections:
                previous = by_id[section["id"]]
                new_title = section.get("title", previous.get("title"))
                new_text = str(required(section, "text"))
                changed = new_title != previous.get("title") or new_text != previous.get("text")
                if changed:
                    any_changed = True
                edited.append(
                    {
                        **previous,
                        "title": new_title,
                        "text": new_text,
                        "manually_edited": changed or (section["id"] in prev_manual_ids),
                    }
                )
            previous_version_id = approved.get("previous_version_id")
            if any_changed:
                snapshot = self._snapshot_version(workspace, approved, reason="before_edit")
                previous_version_id = snapshot["id"]
            item = workspace.put(
                "minutes_approved",
                approved["id"],
                {
                    **approved,
                    "sections": edited,
                    "manually_edited": any(
                        bool(section.get("manually_edited")) for section in edited
                    ),
                    "previous_version_id": previous_version_id,
                },
                expected_revision=expected,
            )
            return item, previous_version_id if any_changed else None

        item, previous_version_id = self.workspace.atomic(commit)
        return {"item": item, "previous_version_id": previous_version_id}

    def restore(self, payload: dict[str, Any]) -> dict[str, Any]:
        meeting_id = required(payload, "meeting_id")
        version_id = required(payload, "version_id")
        expected = required(payload, "expected_revision")

        def commit(workspace: Workspace) -> tuple[dict[str, Any], str | None]:
            version = existing(workspace, "minutes_versions", version_id)
            if version.get("meeting_id") != meeting_id:
                fail("not_found", "The requested minutes version does not belong to this meeting")
            approved = workspace.get("minutes_approved", meeting_id)
            if expected != ((approved or {}).get("revision")):
                fail(
                    "revision_conflict",
                    "Approved minutes changed before restoring this version",
                    current_revision=(approved or {}).get("revision"),
                )
            previous_version_id: str | None = None
            if approved is not None:
                snapshot = self._snapshot_version(workspace, approved, reason="before_restore")
                previous_version_id = snapshot["id"]
            restored_sections = version.get("sections", [])
            stale = bool(
                version.get("input_fingerprint")
                and fingerprint(self.inputs(meeting_id)) != version.get("input_fingerprint")
            )
            item = workspace.put(
                "minutes_approved",
                meeting_id,
                {
                    "id": meeting_id,
                    "meeting_id": meeting_id,
                    "state": "approved",
                    "stale": stale,
                    "sections": restored_sections,
                    "conflicts": version.get("conflicts", []),
                    "generation": version.get("generation"),
                    "language": version.get("language"),
                    "input_fingerprint": version.get("input_fingerprint"),
                    "input_revisions": version.get("input_revisions"),
                    "candidate_id": version.get("candidate_id"),
                    "manually_edited": bool(version.get("manually_edited")),
                    "restored_from_version_id": version["id"],
                    "previous_version_id": previous_version_id,
                },
                expected_revision=expected,
            )
            return item, previous_version_id

        item, previous_version_id = self.workspace.atomic(commit)
        return {
            "item": item,
            "restored_version_id": version_id,
            "previous_version_id": previous_version_id,
        }

    def discard(self, payload: dict[str, Any]) -> dict[str, Any]:
        candidate = existing(self.workspace, "minutes_candidates", required(payload, "id"))
        if candidate.get("state") == "approved":
            fail("invalid_state", "Approved minutes draft cannot be discarded")
        updated = save(
            self.workspace,
            "minutes_candidates",
            candidate["id"],
            {**candidate, "state": "discarded"},
            candidate,
        )
        return {"item": updated}

    def minutes(self, payload: dict[str, Any]) -> dict[str, Any]:
        meeting_id = required(payload, "meeting_id")
        approved = self.workspace.get("minutes_approved", meeting_id)
        candidates = all_items(self.workspace, "minutes_candidates", {"meeting_id": meeting_id})
        versions = all_items(self.workspace, "minutes_versions", {"meeting_id": meeting_id})
        versions.sort(
            key=lambda entry: (
                entry.get("created_at", 0),
                entry.get("approved_revision", 0),
                entry["id"],
            ),
            reverse=True,
        )
        # Resolving the newest draft must not bring an older generation back for review.
        latest = max(
            candidates, key=lambda entry: (entry.get("created_at", 0), entry["id"]), default=None
        )
        pending_candidate = None
        if latest and latest.get("state") == "candidate" and not latest.get("stale"):
            pending_candidate = {
                **latest,
                "approved_base_revision": (approved or {}).get("revision"),
                "section_diffs": self._build_section_diffs(approved, latest.get("sections", [])),
            }
        return {
            "item": approved,
            "candidates": candidates,
            "pending_candidate": pending_candidate,
            "versions": versions,
        }

    def invalidate(self, meeting_id: str) -> None:
        for candidate in all_items(
            self.workspace, "minutes_candidates", {"meeting_id": meeting_id}
        ):
            if not candidate.get("stale"):
                save(
                    self.workspace,
                    "minutes_candidates",
                    candidate["id"],
                    {**candidate, "stale": True},
                    candidate,
                )
        approved = self.workspace.get("minutes_approved", meeting_id)
        if approved and not approved.get("stale"):
            save(
                self.workspace,
                "minutes_approved",
                meeting_id,
                {**approved, "stale": True},
                approved,
            )
