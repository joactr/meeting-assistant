from __future__ import annotations

import asyncio
import hashlib
import json
import math
from contextlib import suppress
from typing import TYPE_CHECKING, Any, cast

from meeting_assistant.application.transcripts import active_run, all_items
from meeting_assistant.domain.errors import require
from meeting_assistant.domain.model import canonical, new_id, now_ms
from meeting_assistant.domain.ports import CommandRegistry

if TYPE_CHECKING:
    from meeting_assistant.workspace import Workspace


# Default cosine needed to reuse a speaker. Window voiceprints of one voice minutes apart scored
# ~0.5 against its running mean; different voices stayed under ~0.2. Settings → Speakers
# overrides it.
MATCH_THRESHOLD = 0.45
# Rolling windows truncate the previous assignment at the window start, while the model's first
# frame lands a few tens of ms later; same-speaker pieces this close are one turn.
MERGE_GAP_MS = 200


def cosine(left: list[float], right: list[float]) -> float:
    require(
        len(left) == len(right) and bool(left),
        "voice_space_mismatch",
        "Speaker vectors have incompatible dimensions.",
        status=422,
    )
    numerator = sum(a * b for a, b in zip(left, right, strict=True))
    denominator = math.sqrt(sum(a * a for a in left) * sum(b * b for b in right))
    return numerator / denominator if denominator else -1


class SpeakerEvidence:
    def __init__(self, workspace: Workspace) -> None:
        self.workspace = workspace

    def vector(self, object_id: str) -> list[float]:
        obj = self.workspace.require_item("objects", object_id)
        path = (self.workspace.root / obj["relative_path"]).resolve()
        require(
            path.is_relative_to(self.workspace.root),
            "unsafe_object",
            "Speaker vector path escapes workspace.",
            status=422,
        )
        content = path.read_bytes()
        require(
            hashlib.sha256(content).hexdigest() == obj["sha256"],
            "voice_integrity",
            "Stored voice evidence failed integrity validation.",
            status=409,
        )
        value: object = json.loads(content)
        require(
            isinstance(value, list)
            and 0 < len(cast(list[object], value)) <= 4096
            and all(
                isinstance(x, (float, int)) and math.isfinite(x) for x in cast(list[object], value)
            ),
            "invalid_voice_vector",
            "Speaker vector is invalid.",
            status=422,
        )
        return cast(list[float], value)

    def store_vector(self, vector: list[float], owner: str) -> str:
        require(
            0 < len(vector) <= 4096 and all(math.isfinite(x) for x in vector),
            "invalid_voice_vector",
            "Speaker evidence must be finite and bounded.",
            status=422,
        )
        identity = new_id()
        relative = "objects/" + identity + ".json"
        path = self.workspace.root / relative
        path.parent.mkdir(exist_ok=True, mode=0o700)
        content = canonical(vector).encode()
        path.write_bytes(content)
        path.chmod(0o600)
        self.workspace.put(
            "objects",
            identity,
            {
                "kind": "voice_vector",
                "relative_path": relative,
                "sha256": hashlib.sha256(content).hexdigest(),
                "bytes": len(content),
                "owning_entity_id": owner,
            },
        )
        return identity

    def match_threshold(self) -> float:
        speakers = self.workspace.settings().get("speakers")
        value = (
            cast(dict[str, Any], speakers).get("match_threshold")
            if isinstance(speakers, dict)
            else None
        )
        return float(value) if isinstance(value, (int, float)) else MATCH_THRESHOLD

    def centroid(self, clusters: list[dict[str, Any]]) -> list[float]:
        """A speaker's voiceprint: the mean of its unit-length window vectors."""
        total: list[float] = []
        for cluster in clusters:
            vector = self.vector(cluster["embedding_object_ref"])
            norm = math.sqrt(sum(x * x for x in vector))
            if norm:
                base = total or [0.0] * len(vector)
                total = [a + b / norm for a, b in zip(base, vector, strict=True)]
        return [x / len(clusters) for x in total]

    def apply(self, meeting_id: str, source_kind: str, result: dict[str, Any]) -> dict[str, Any]:
        w = self.workspace
        fingerprint = result["model_fingerprint"]
        vectors: dict[str, list[float]] = result.get("speaker_embeddings", {})
        mapping: dict[str, str] = {}
        suggestions: list[dict[str, Any]] = []
        with w.transaction():
            # ponytail: voiceprints are recomputed from every stored window vector per call; keep a
            # running sum per speaker if long meetings lag.
            members: dict[str, list[dict[str, Any]]] = {}
            for cluster in all_items(
                w,
                "speaker_clusters",
                {
                    "meeting_id": meeting_id,
                    "model_fingerprint": fingerprint,
                    "source_kind": source_kind,
                },
            ):
                if cluster.get("embedding_object_ref") and cluster.get("mapped_speaker_id"):
                    members.setdefault(cluster["mapped_speaker_id"], []).append(cluster)
            centroids = {
                speaker: centroid
                for speaker, rows in members.items()
                if (centroid := self.centroid(rows))
            }
            threshold = self.match_threshold()
            for label, vector in vectors.items():
                if not any(vector):
                    continue  # pyannote zero-pads speakers it counted but could not cluster
                # Closest voiceprint wins even when another is near: requiring a lead split one
                # voice into new speakers that it could then never match again.
                ranked = sorted(
                    (
                        (cosine(vector, centroid), speaker)
                        for speaker, centroid in centroids.items()
                    ),
                    reverse=True,
                )
                if ranked and ranked[0][0] >= threshold:
                    speaker_id = ranked[0][1]
                else:
                    # Number speakers across the whole meeting, not per window or source.
                    number = (
                        len(
                            {
                                c["mapped_speaker_id"]
                                for c in all_items(
                                    w, "speaker_clusters", {"meeting_id": meeting_id}
                                )
                            }
                        )
                        + 1
                    )
                    speaker = w.put(
                        "meeting_speakers",
                        new_id(),
                        {
                            "meeting_id": meeting_id,
                            "source_kind": source_kind,
                            "display_name": f"Speaker {number}",
                            "color_token": f"speaker-{number}",
                        },
                    )
                    speaker_id = speaker["id"]
                object_id = self.store_vector(vector, meeting_id)
                w.put(
                    "speaker_clusters",
                    new_id(),
                    {
                        "meeting_id": meeting_id,
                        "source_kind": source_kind,
                        "provider_session_id": result.get("provider_session_id", meeting_id),
                        "provider_speaker_id": str(label),
                        "mapped_speaker_id": speaker_id,
                        "model_fingerprint": fingerprint,
                        "embedding_object_ref": object_id,
                    },
                )
                mapping[str(label)] = speaker_id
                meeting = w.require_item("meetings", meeting_id)
                for profile in w.list(
                    "voice_profiles", {"model_fingerprint": fingerprint, "enabled": 1}
                ):
                    scope = profile["matching_scope"]
                    allowed = (
                        scope.get("scope") == "workspace"
                        or scope.get("project_id") == meeting.get("project_id")
                        and meeting.get("project_id") is not None
                    )
                    if not allowed:
                        continue
                    similarity = cosine(vector, self.vector(profile["vector_object_ref"]))
                    if similarity >= threshold:
                        suggestion = {
                            "speaker_id": speaker_id,
                            "person_id": profile["person_id"],
                            "profile_id": profile["id"],
                            "similarity": similarity,
                            "requires_confirmation": not profile.get("trusted_auto_match", False),
                        }
                        suggestions.append(suggestion)
                        if profile.get("trusted_auto_match"):
                            person = w.require_item("people", profile["person_id"])
                            speaker = w.require_item("meeting_speakers", speaker_id)
                            if not speaker["manual_name_lock"]:
                                w.put(
                                    "meeting_speakers",
                                    speaker_id,
                                    {
                                        "person_id": person["id"],
                                        "display_name": person["display_name"],
                                    },
                                    expected_revision=speaker["revision"],
                                )
            run = active_run(w, meeting_id)
            utterances = all_items(w, "utterances", {"run_id": run["id"]})
            turns = result.get("exclusive_turns", [])
            overlaps = [turn for turn in result.get("turns", []) if turn.get("overlap")]
            raw_coverage: object = result.get("coverage")
            window_start: int | None = None
            window_end: int | None = None
            if isinstance(raw_coverage, dict):
                coverage = cast(dict[str, Any], raw_coverage)
                if coverage.get("start_ms") is not None and coverage.get("end_ms") is not None:
                    window_start = int(coverage["start_ms"])
                    window_end = int(coverage["end_ms"])
            if window_start is None or window_end is None:
                all_turns = turns + overlaps
                if all_turns:
                    window_start = min(int(t["start_ms"]) for t in all_turns)
                    window_end = max(int(t["end_ms"]) for t in all_turns)
            for utterance in utterances:
                if (
                    utterance.get("source_id")
                    and w.require_item("capture_sources", utterance["source_id"])["source_kind"]
                    != source_kind
                ):
                    continue
                if utterance["manual_speaker_lock"]:
                    continue
                relevant = [
                    turn
                    for turn in turns
                    if max(turn["start_ms"], utterance["start_ms"])
                    < min(turn["end_ms"], utterance["end_ms"])
                    and str(turn["local_speaker_id"]) in mapping
                ]
                if not relevant:
                    continue
                w_start = (
                    max(window_start, utterance["start_ms"])
                    if window_start is not None
                    else utterance["start_ms"]
                )
                w_end = (
                    min(window_end, utterance["end_ms"])
                    if window_end is not None
                    else utterance["end_ms"]
                )
                preserved: list[dict[str, Any]] = []
                for old in w.list("speaker_assignments", {"utterance_id": utterance["id"]}):
                    if old["manual_lock"]:
                        continue
                    if old["end_ms"] <= w_start or old["start_ms"] >= w_end:
                        preserved.append(old)
                        continue
                    w.delete("speaker_assignments", old["id"], expected_revision=old["revision"])
                    if old["start_ms"] < w_start:
                        preserved.append(
                            w.put(
                                "speaker_assignments",
                                new_id(),
                                {
                                    "utterance_id": utterance["id"],
                                    "speaker_id": old["speaker_id"],
                                    "start_ms": old["start_ms"],
                                    "end_ms": w_start,
                                    "origin": old["origin"],
                                    "overlap": old["overlap"],
                                    "confidence": old.get("confidence"),
                                },
                            )
                        )
                    if old["end_ms"] > w_end:
                        preserved.append(
                            w.put(
                                "speaker_assignments",
                                new_id(),
                                {
                                    "utterance_id": utterance["id"],
                                    "speaker_id": old["speaker_id"],
                                    "start_ms": w_end,
                                    "end_ms": old["end_ms"],
                                    "origin": old["origin"],
                                    "overlap": old["overlap"],
                                    "confidence": old.get("confidence"),
                                },
                            )
                        )
                added: list[dict[str, Any]] = []
                for turn in relevant + overlaps:
                    if str(turn["local_speaker_id"]) not in mapping:
                        continue
                    start = max(turn["start_ms"], utterance["start_ms"])
                    end = min(turn["end_ms"], utterance["end_ms"])
                    if start >= end:
                        continue
                    added.append(
                        w.put(
                            "speaker_assignments",
                            new_id(),
                            {
                                "utterance_id": utterance["id"],
                                "speaker_id": mapping[str(turn["local_speaker_id"])],
                                "start_ms": start,
                                "end_ms": end,
                                "origin": "diarization",
                                "overlap": int(turn.get("overlap", False)),
                                "confidence": turn.get("confidence"),
                            },
                        )
                    )
                # Merge adjacent compatible non-manual assignments to avoid fragmentation across windows.
                candidates = sorted(
                    preserved + added,
                    key=lambda item: (
                        item["overlap"],
                        item["start_ms"],
                        item["end_ms"],
                        item["id"],
                    ),
                )
                merged: list[dict[str, Any]] = []
                for item in candidates:
                    if (
                        merged
                        and merged[-1]["speaker_id"] == item["speaker_id"]
                        and merged[-1]["overlap"] == item["overlap"]
                        and merged[-1]["origin"] == item["origin"]
                        and merged[-1]["end_ms"] + MERGE_GAP_MS >= item["start_ms"]
                    ):
                        prev = merged[-1]
                        w.delete(
                            "speaker_assignments", item["id"], expected_revision=item["revision"]
                        )
                        merged[-1] = w.put(
                            "speaker_assignments",
                            prev["id"],
                            {"end_ms": max(prev["end_ms"], item["end_ms"])},
                            expected_revision=prev["revision"],
                        )
                    else:
                        merged.append(item)
                latest = w.require_item("utterances", utterance["id"])
                w.put(
                    "utterances",
                    latest["id"],
                    {"speaker_revision": latest["speaker_revision"] + 1},
                    expected_revision=latest["revision"],
                )
                w.emit(
                    "transcript.utterance_updated",
                    {"text_changed": False, "speaker_changed": True},
                    meeting_id=meeting_id,
                    entity_id=latest["id"],
                    revision=latest["revision"] + 1,
                )
            for suggestion in suggestions:
                w.emit(
                    "speaker.profile_suggestion",
                    suggestion,
                    meeting_id=meeting_id,
                    entity_id=suggestion["speaker_id"],
                )
            return {
                "mapping": mapping,
                "suggestions": suggestions,
                "coverage": result.get("coverage"),
                "model_fingerprint": fingerprint,
            }

    def finalize(self, meeting_id: str) -> dict[str, Any]:
        w = self.workspace
        clusters = all_items(w, "speaker_clusters", {"meeting_id": meeting_id})
        if not clusters:
            return {"state": "skipped", "reason": "No speaker evidence"}
        groups: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
        for cluster in clusters:
            if cluster.get("embedding_object_ref") and cluster.get("mapped_speaker_id"):
                key = (
                    cluster["model_fingerprint"],
                    cluster["source_kind"],
                    cluster["mapped_speaker_id"],
                )
                groups.setdefault(key, []).append(cluster)
        threshold = self.match_threshold()
        kept: list[tuple[tuple[str, str, str], list[float]]] = []
        mapping: dict[str, str] = {}
        with w.transaction():
            # Speakers heard first absorb later ones whose voiceprints match theirs.
            for key, rows in sorted(
                groups.items(), key=lambda item: min(c["created_at"] for c in item[1])
            ):
                speaker = w.get("meeting_speakers", key[2])
                centroid = self.centroid(rows)
                if not speaker or not centroid:
                    continue
                ranked = (
                    []
                    if speaker["manual_name_lock"]
                    else sorted(
                        (
                            (cosine(centroid, other), other_key[2])
                            for other_key, other in kept
                            if other_key[:2] == key[:2]
                        ),
                        reverse=True,
                    )
                )
                if ranked and ranked[0][0] >= threshold:
                    owner = mapping[speaker["id"]] = ranked[0][1]
                else:
                    kept.append((key, centroid))
                    owner = mapping.setdefault(speaker["id"], speaker["id"])
                for cluster in rows:
                    w.put(
                        "speaker_clusters",
                        cluster["id"],
                        {"mapped_speaker_id": owner, "finalized": True},
                        expected_revision=cluster["revision"],
                    )
            for assignment in all_items(w, "speaker_assignments"):
                target = mapping.get(assignment["speaker_id"])
                if not target or target == assignment["speaker_id"] or assignment["manual_lock"]:
                    continue
                utterance = w.require_item("utterances", assignment["utterance_id"])
                if utterance["meeting_id"] != meeting_id or utterance["manual_speaker_lock"]:
                    continue
                w.put(
                    "speaker_assignments",
                    assignment["id"],
                    {"speaker_id": target, "origin": "final_clustering"},
                    expected_revision=assignment["revision"],
                )
            for source, target in mapping.items():
                speaker = w.get("meeting_speakers", source)
                if (
                    source != target
                    and speaker
                    and not speaker.get("person_id")
                    and not w.list("speaker_assignments", {"speaker_id": source})
                ):
                    w.delete("meeting_speakers", source, expected_revision=speaker["revision"])
            w.emit(
                "speakers.finalized",
                {
                    "mapping": mapping,
                    "method": "speaker_centroids_v2",
                    "full_retained_audio": False,
                },
                meeting_id=meeting_id,
            )
        return {"mapping": mapping, "method": "speaker_centroids_v2"}

    async def diarize_retained(self, meeting_id: str, job_id: str) -> dict[str, Any]:
        w = self.workspace
        meeting = w.require_item("meetings", meeting_id)
        policy = meeting["config_snapshot"].get("diarization_policy")
        require(
            bool(policy),
            "diarization_policy_required",
            "Select a ready diarization policy before final processing.",
            status=503,
        )
        assert w.inference is not None
        for media in all_items(
            w, "media_segments", {"meeting_id": meeting_id, "state": "committed"}
        ):
            relative = "staging/" + new_id() + ".f32"
            path = w.root / relative
            try:
                decode_task = asyncio.create_task(
                    w.native(
                        "media.decode_existing",
                        {
                            "media_id": media["id"],
                            "relative_path": media["relative_path"],
                            "meeting_id": meeting_id,
                            "job_id": job_id,
                            "temporary_decode_consent": True,
                            "output_relative_path": relative,
                            "timeline_start_ms": media["start_ms"],
                        },
                    )
                )
                try:
                    asset = await asyncio.shield(decode_task)
                except asyncio.CancelledError:
                    with suppress(Exception):
                        await w.native("media.decode_cancel", {"job_id": job_id})
                    with suppress(Exception, asyncio.CancelledError):
                        await decode_task
                    raise
                require(
                    path.is_file()
                    and asset["decoded_relative_path"] == relative
                    and asset["sample_rate"] == 16000
                    and asset["channels"] == 1
                    and path.stat().st_size == asset["frames"] * 4,
                    "decoder_protocol",
                    "Retained-media decoder returned invalid canonical audio.",
                    status=422,
                )
                source = (
                    w.get("capture_sources", media["source_id"]) if media.get("source_id") else None
                )
                if (
                    source
                    and source["source_kind"] == "mic"
                    and meeting["config_snapshot"].get("source") == "both"
                ):
                    continue
                with path.open("rb") as stream:
                    offset = 0
                    while pcm := stream.read(12000 * 16 * 4):
                        require(
                            not w.require_item("jobs", job_id)["cancellation_requested"],
                            "cancelled",
                            "Final diarization cancelled.",
                        )
                        result = await w.inference.diarize(
                            pcm_float32=pcm,
                            sample_rate=16000,
                            policy=policy,
                            origin_ms=media["start_ms"] + offset,
                            final=True,
                            meeting=meeting,
                        )
                        self.apply(meeting_id, source["source_kind"] if source else "file", result)
                        offset += len(pcm) // 64
            finally:
                path.unlink(missing_ok=True)
        return {**self.finalize(meeting_id), "full_retained_audio": True}


def register_speakers(w: Workspace, r: CommandRegistry) -> None:
    service = SpeakerEvidence(w)
    w.speaker_evidence = service

    def create(p: dict[str, Any]) -> dict[str, Any]:
        require(
            p.get("consent") is True,
            "biometric_consent_required",
            "Voice profile enrollment is explicit opt-in; no calendar identity inference.",
            status=403,
        )
        person = w.require_item("people", p["person_id"])
        speaker = w.require_item("meeting_speakers", p["meeting_speaker_id"])
        meeting = w.require_item("meetings", speaker["meeting_id"])
        scope = p.get("scope", "workspace")
        require(
            scope in ("workspace", "project"),
            "invalid_scope",
            "Voice matching scope must be project or workspace.",
            status=422,
        )
        if scope == "project":
            require(
                p.get("project_id") == meeting.get("project_id")
                and p.get("project_id") is not None,
                "scope_mismatch",
                "Select the speaker meeting project explicitly.",
                status=422,
            )
        clusters = w.list("speaker_clusters", {"mapped_speaker_id": speaker["id"]})
        require(
            bool(clusters),
            "voice_evidence_unavailable",
            "Enable diarization and select sufficient speaker audio first. Enrollment cannot invent a voice vector.",
            status=503,
        )
        fingerprint = clusters[-1]["model_fingerprint"]
        profile_id = new_id()
        with w.transaction():
            object_id = service.store_vector(
                service.centroid(
                    [
                        c
                        for c in clusters
                        if c["model_fingerprint"] == fingerprint and c.get("embedding_object_ref")
                    ]
                ),
                profile_id,
            )
            profile = w.put(
                "voice_profiles",
                profile_id,
                {
                    "person_id": person["id"],
                    "model_fingerprint": fingerprint,
                    "vector_object_ref": object_id,
                    "consent_at": now_ms(),
                    "matching_scope": {"scope": scope, "project_id": p.get("project_id")},
                    "enabled": 1,
                    "trusted_auto_match": bool(p.get("trusted_auto_match", False)),
                },
            )
            return {
                "item": profile,
                "sensitivity_notice": "Voice vectors are biometric data stored only in this workspace. Delete independently from transcript.",
            }

    r["voice_profiles.create"] = create

    def delete(p: dict[str, Any]) -> dict[str, Any]:
        with w.transaction():
            profile = w.require_item("voice_profiles", p["id"])
            obj = w.require_item("objects", profile["vector_object_ref"])
            result = w.delete(
                "voice_profiles", p["id"], expected_revision=cast(int, p.get("expected_revision"))
            )
            w.purge_objects([obj["id"]], profile["id"])
            return result

    r["voice_profiles.delete"] = delete

    def adopt(p: dict[str, Any]) -> dict[str, Any]:
        require(
            p.get("confirm") is True,
            "confirmation_required",
            "Confirm adopting a recurring person identity.",
            status=422,
        )
        with w.transaction():
            person = w.require_item("people", p["person_id"])
            speaker = w.require_item("meeting_speakers", p["speaker_id"])
            item = w.put(
                "meeting_speakers",
                speaker["id"],
                {
                    "person_id": person["id"],
                    "display_name": person["display_name"],
                    "manual_name_lock": 1,
                },
                expected_revision=p.get("expected_revision"),
            )
            w.invalidate(speaker["meeting_id"])
            return {"item": item}

    r["voice_profiles.adopt"] = adopt
