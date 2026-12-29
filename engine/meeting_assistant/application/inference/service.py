"""Consent-first grounded inference orchestration; no SQL or implicit model download."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import re
import time
import uuid
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar, cast

from pydantic import Field, ValidationError

from ...infrastructure.providers.contracts import (
    CancellationTokens,
    Connection,
    EmbeddingBatch,
    EmbeddingResult,
    LLMRequest,
    ModelProfile,
    ProviderError,
    Value,
    fingerprint,
)
from ...infrastructure.providers.registry import (
    CloudEmbedder,
    ProviderRegistry,
    resolve_capabilities,
)
from ...infrastructure.resources import resource_root
from .results import RESULT_MODELS, prune_sources, validate_sources

if TYPE_CHECKING:
    from ...infrastructure.providers.asr import CloudSpeechSession
    from ...infrastructure.providers.llm import NativeLLM
    from ...infrastructure.providers.local import AzureSDKSession, ChunkASRSession
    from ...infrastructure.workers.client import WorkerClient
    from ...infrastructure.workers.models import ModelRuntime

T = TypeVar("T")
LANGUAGE_TAG = r"[A-Za-z]{2,8}(?:-[A-Za-z0-9]{1,8})*"


class Budget(Value):
    deadline_seconds: float | None = Field(default=None, gt=0, le=3600)
    output_tokens: int | None = Field(default=None, gt=0, le=1000000)
    max_requests: int = Field(default=2, ge=1, le=10)
    max_cost: float | None = Field(default=None, ge=0)
    input_price_per_million: float | None = Field(default=None, ge=0)
    output_price_per_million: float | None = Field(default=None, ge=0)


class Route(Value):
    connection: Connection
    profile: ModelProfile
    scope: str
    data_classes: list[str] = Field(default_factory=lambda: ["meeting_text"])


class TaskPolicy(Route):
    revision: int = Field(default=1, ge=0)
    budgets: Budget = Field(default_factory=Budget)
    fallbacks: list[Route] = Field(default_factory=list[Route], max_length=5)
    output_language: str | None = None


DEFAULTS = {
    "connection_test": (20, 128),
    "cues": (15, 1024),
    "summary": (60, 4096),
    "actions": (60, 4096),
    "topics": (300, 8192),
    "artifacts": (300, 8192),
    "memory": (300, 8192),
    "minutes": (300, 8192),
    "briefings": (300, 8192),
    "digest": (300, 8192),
    "ask": (120, 4096),
}

# Tasks over a whole meeting (or set of meetings) read everything in context-sized chunks.
# Ask keeps its most relevant excerpts and cues the latest moments, so they use one request.
CHUNKED_TASKS = {
    "summary",
    "actions",
    "topics",
    "artifacts",
    "memory",
    "minutes",
    "digest",
    "briefings",
}
# List results merge without another model call.
LIST_FIELDS = {
    "actions": ("candidates",),
    "topics": ("topics",),
    "artifacts": ("decisions", "risks", "milestones", "deliverables", "follow_ups"),
}
# Upper bound on chunk requests per task; what is left over shows as partial coverage.
MAX_CHUNK_CALLS = 40
COMBINE_NOTE = (
    "\n\nCombining partial results: each evidence item is one section of a {task} already"
    " written from a consecutive stretch of the same material, in chronological order."
    " Write one {task} for all of it: merge repeated points, keep every distinct one, and cite"
    " the evidence items each part of your answer comes from (their source_id and revision"
    " only, without times or quotes)."
)


@dataclass
class _Call:
    """What every request of one task on one route shares, plus its running totals."""

    route: Route
    llm: NativeLLM
    task: str
    prompt: str
    schema: dict[str, Any]
    language: str
    target: str
    context: dict[str, Any]
    cap: int
    policy: TaskPolicy
    deadline_seconds: float
    token: str
    cancelled: asyncio.Event
    spent: float
    calls: int = 0
    usage: dict[str, Any] = field(default_factory=dict[str, Any])


def _timed_span(items: list[dict[str, Any]]) -> tuple[int | None, int | None]:
    timed = [i for i in items if i.get("start_ms") is not None and i.get("end_ms") is not None]
    if not timed:
        return None, None
    return min(i["start_ms"] for i in timed), max(i["end_ms"] for i in timed)


def coverage(
    evidence: list[dict[str, Any]], covered: list[dict[str, Any]], requests: int
) -> dict[str, Any]:
    """Which of the evidence the result was written from, for showing a partial result."""
    start, end = _timed_span(covered)
    total_start, total_end = _timed_span(evidence)
    used = {item["source_id"] for item in covered}
    return {
        "complete": len(used) == len(evidence),
        "sources": len(used),
        "total_sources": len(evidence),
        "start_ms": start,
        "end_ms": end,
        "total_start_ms": total_start,
        "total_end_ms": total_end,
        "requests": requests,
    }


def _unique(values: list[Any]) -> list[Any]:
    seen: set[str] = set()
    unique: list[Any] = []
    for value in values:
        key = json.dumps(value, sort_keys=True, ensure_ascii=False)
        if key not in seen:
            seen.add(key)
            unique.append(value)
    return unique


def _finished(task: str, result: dict[str, Any], covered: list[dict[str, Any]]) -> dict[str, Any]:
    prune_sources(result, covered)
    result = RESULT_MODELS[task].model_validate(result).model_dump(mode="json")
    validate_sources(result, covered)
    return result


def _expanded(
    task: str,
    result: dict[str, Any],
    origin: dict[str, dict[str, Any]],
    members: list[dict[str, Any]],
    covered: list[dict[str, Any]],
) -> dict[str, Any]:
    """Replace citations of partial sections with those sections' own sources."""

    def sources(refs: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
        cited = [origin[ref["source_id"]] for ref in refs if ref["source_id"] in origin]
        return _unique([ref for section in cited for ref in section["source_refs"]])[:limit]

    for section in cast(list[dict[str, Any]], result["sections"]):
        if "note_ids" in section:
            cited = [
                origin[r["source_id"]] for r in section["source_refs"] if r["source_id"] in origin
            ]
            section["note_ids"] = sorted({n for c in cited for n in c.get("note_ids", [])})[:100]
        section["source_refs"] = sources(section["source_refs"], 100)
    if "citations" in result:
        result["citations"] = sources(result["citations"], 200)
    for name in ("warnings", "conflicts"):
        if name in result:
            result[name] = _unique(
                [*result[name], *(value for member in members for value in member[name])]
            )[:50]
    return _finished(task, result, covered)


def _concatenated(
    task: str, partials: list[dict[str, Any]], covered: list[dict[str, Any]]
) -> dict[str, Any]:
    """Partial section results in order; minutes sections with the same id are joined."""
    sections: list[dict[str, Any]] = []
    by_id: dict[str, dict[str, Any]] = {}
    for partial in partials:
        for section in cast(list[dict[str, Any]], partial["sections"]):
            joined = by_id.get(section["id"]) if "id" in section else None
            if joined is None:
                sections.append(dict(section))
                if "id" in section:
                    by_id[section["id"]] = sections[-1]
                continue
            joined["body"] = "\n\n".join(b for b in (joined["body"], section["body"]) if b)[:20000]
            joined["source_refs"] = _unique([*joined["source_refs"], *section["source_refs"]])[:100]
            joined["note_ids"] = sorted({*joined["note_ids"], *section["note_ids"]})[:100]
    result: dict[str, Any] = {"sections": sections[: 40 if task == "summary" else 100]}
    for name, limit in (("citations", 200), ("warnings", 50), ("conflicts", 50)):
        if name in partials[0]:
            result[name] = _unique([value for partial in partials for value in partial[name]])[
                :limit
            ]
    return _finished(task, result, covered)


async def maybe_await[T](value: T | Awaitable[T]) -> T:
    return await value if inspect.isawaitable(value) else cast(T, value)


class InferenceService:
    def __init__(
        self,
        registry: ProviderRegistry,
        secret_resolver: Callable[[str], str | None | Awaitable[str | None]],
        consent_checker: Callable[[str, list[str], str], bool | Awaitable[bool]],
        *,
        prompt_root: Path | None = None,
        policy_resolver: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        model_runtime: ModelRuntime | None = None,
    ) -> None:
        self.registry, self.secret_resolver, self.consent_checker = (
            registry,
            secret_resolver,
            consent_checker,
        )
        self.prompt_root = prompt_root or resource_root() / "engine" / "prompts"
        self.policy_resolver = policy_resolver
        self.model_runtime = model_runtime
        self.tokens = CancellationTokens()
        self._active_destinations: dict[str, str] = {}
        self.connection_locks: dict[str, asyncio.Semaphore] = {}
        self.gpu_lock = asyncio.Semaphore(1)

    async def _worker(self, route: Route) -> WorkerClient:
        if self.model_runtime is not None:
            return await self.model_runtime.ensure_ready(route)
        worker = self.registry.worker_runtimes.get(route.profile.id)
        if worker is None:
            raise ProviderError(
                "model_missing",
                "Selected isolated runtime/model is not installed; explicit acquisition is required",
            )
        return worker

    async def _check_consent(self, route: Route) -> None:
        # A loopback URL is not evidence of execution location (Ollama can route cloud models).
        if resolve_capabilities(route.connection, route.profile).execution != "local":
            allowed = await maybe_await(
                self.consent_checker(route.connection.destination, route.data_classes, route.scope)
            )
            if not allowed:
                raise ProviderError(
                    "permission", "This destination/data scope has not been consented"
                )

    async def _authorize(self, route: Route) -> str | None:
        await self._check_consent(route)
        if route.connection.secret_ref:
            secret = await maybe_await(self.secret_resolver(route.connection.secret_ref))
            if not secret:
                raise ProviderError("auth", "Selected credential reference is unavailable")
            await self._check_consent(route)
            return secret
        return None

    def cancel(self, token: str) -> bool:
        return self.tokens.cancel(token)

    def cancel_destination(self, destination: str | None = None) -> int:
        """Cancel active inference tokens bound to `destination` (or all if None)."""
        cancelled = 0
        for token, dest in list(self._active_destinations.items()):
            if destination is None or dest == destination:
                if self.tokens.cancel(token):
                    cancelled += 1
        return cancelled

    def _policy(self, value: dict[str, Any]) -> TaskPolicy:
        try:
            resolved = self.policy_resolver(value) if self.policy_resolver is not None else value
            return TaskPolicy.model_validate(resolved)
        except ValidationError as exc:
            raise ProviderError(
                "invalid_input",
                "Task policy is invalid",
                details={
                    "fields": [".".join(str(part) for part in item["loc"]) for item in exc.errors()]
                },
            ) from None

    async def generate(
        self,
        task: str,
        evidence: list[dict[str, Any]],
        policy: dict[str, Any],
        *,
        language: str = "auto",
        context: dict[str, Any] | None = None,
        cancellation_token: str | None = None,
    ) -> dict[str, Any]:
        if task not in RESULT_MODELS:
            raise ProviderError("unsupported", "Unknown structured analysis task")
        context = context or {}
        if task == "ask" and not evidence:
            return {
                "task": task,
                "schema_version": 1,
                "result": {
                    "answer": "Insufficient evidence in the selected scope.",
                    "citations": [],
                    "insufficient_evidence": True,
                },
                "prompt_version": "v1",
                "input_fingerprint": fingerprint({"evidence": [], "context": context}),
            }
        if task == "briefings" and not evidence:
            return {
                "task": task,
                "schema_version": 1,
                "result": {
                    "sections": [],
                    "warnings": ["No relevant selected inputs are available for a briefing."],
                },
                "prompt_version": "v1",
                "input_fingerprint": fingerprint({"evidence": [], "context": context}),
            }
        parsed = self._policy(policy)
        language = parsed.output_language or language
        if language != "auto" and not re.fullmatch(LANGUAGE_TAG, language):
            raise ProviderError(
                "invalid_input", "Output language must be auto or a valid BCP-47 language tag"
            )
        if language == "auto":
            # Weigh by speech duration: ASR mislabels short noise bursts, so counting
            # utterances let a handful of one-word "ja" segments outvote the real language.
            spoken: dict[str, int] = {}
            for item in evidence:
                code = item.get("detected_language", item.get("language"))
                if code:
                    length = max(1, item.get("end_ms", 0) - item.get("start_ms", 0))
                    spoken[code] = spoken.get(code, 0) + length
            language = (
                max(sorted(spoken), key=lambda code: spoken[code])
                if spoken
                else "the language most of the evidence is written in"
            )
        target = (
            f"the language with BCP-47 tag {language}"
            if re.fullmatch(LANGUAGE_TAG, language)
            else language
        )
        token = cancellation_token or str(uuid.uuid4())
        cancelled = self.tokens.register(token)
        defaults = DEFAULTS[task]
        deadline = time.monotonic() + (parsed.budgets.deadline_seconds or defaults[0])
        estimated_spend = 0.0
        call: _Call | None = None
        schema = RESULT_MODELS[task].model_json_schema()
        prompt = (self.prompt_root / task / "v1.txt").read_text(encoding="utf-8")
        prompt_fingerprint = fingerprint(
            {"task": task, "version": "v1", "text": prompt, "schema": schema}
        )
        evidence = [
            {
                **item,
                "source_id": str(item.get("source_id", item.get("id"))),
                "revision": item.get("revision", item.get("text_revision")),
            }
            for item in evidence
        ]
        if len({item["source_id"] for item in evidence}) != len(evidence):
            self.tokens.release(token)
            raise ProviderError("invalid_input", "Evidence source ids must be unique")
        input_fingerprint = fingerprint(
            {
                "task": task,
                "evidence": evidence,
                "context": context,
                "language": language,
                "policy": parsed.model_dump(mode="json"),
                "prompt": prompt_fingerprint,
            }
        )
        last_error: ProviderError | None = None
        try:
            for route in [
                Route(
                    connection=parsed.connection,
                    profile=parsed.profile,
                    scope=parsed.scope,
                    data_classes=parsed.data_classes,
                ),
                *parsed.fallbacks,
            ]:
                try:
                    # Historical Ask evidence needs its own data-class grant.
                    if task == "ask" and "historical_excerpts" not in route.data_classes:
                        raise ProviderError(
                            "permission",
                            "Ask requires explicit historical_excerpts consent, separate from current meeting text",
                        )
                    self._active_destinations[token] = route.connection.destination
                    secret = await self._authorize(route)
                    llm = self.registry.resolve(route.connection, route.profile, secret)
                    capability = llm.capabilities
                    if not route.profile.context_tokens:
                        raise ProviderError(
                            "invalid_input",
                            "Model context capacity is unknown; supply/test it before budgeted inference",
                        )
                    b = parsed.budgets
                    if b.max_cost is not None and (
                        b.input_price_per_million is None or b.output_price_per_million is None
                    ):
                        raise ProviderError(
                            "invalid_input",
                            "Monetary caps require explicit input/output prices; no price is assumed",
                        )
                    cap = min(
                        b.output_tokens or defaults[1],
                        route.profile.output_tokens or b.output_tokens or defaults[1],
                        # Small windows (Ollama 8192) must keep room for the prompt.
                        route.profile.context_tokens // 4,
                    )
                    call = _Call(
                        route=route,
                        llm=llm,
                        task=task,
                        prompt=prompt,
                        schema=schema,
                        language=language,
                        target=target,
                        context=context,
                        cap=cap,
                        policy=parsed,
                        deadline_seconds=b.deadline_seconds or defaults[0],
                        token=token,
                        cancelled=cancelled,
                        spent=estimated_spend,
                    )
                    chunks = self._plan_chunks(evidence, call, "")
                    if task not in CHUNKED_TASKS:
                        # Ask keeps its most relevant excerpts and cues the latest moments.
                        chunks = chunks[:1]
                    if evidence and not chunks:
                        raise ProviderError(
                            "quota",
                            "No complete source fits within selected context; choose a larger context or narrower source scope",
                        )
                    partials: list[tuple[list[dict[str, Any]], dict[str, Any], list[Any]]] = []
                    for chunk in chunks or [[]]:
                        if partials and call.calls >= MAX_CHUNK_CALLS:
                            break
                        try:
                            partials.append((chunk, *await self._call(call, chunk)))
                        except ProviderError as exc:
                            # Out of money for the rest: keep what is covered and say so.
                            if partials and exc.code == "quota":
                                break
                            raise
                    covered = [item for chunk, _, _ in partials for item in chunk]
                    if len(partials) == 1:
                        result, interpretations = partials[0][1], partials[0][2]
                    else:
                        result = await self._combine(
                            call, [partial for _, partial, _ in partials], covered
                        )
                        interpretations = self._validate_task(task, result, covered, context)
                    return {
                        "task": task,
                        "schema_version": 1,
                        "result": result,
                        "prompt_version": "v1",
                        "prompt_fingerprint": prompt_fingerprint,
                        "input_fingerprint": input_fingerprint,
                        "policy_revision": parsed.revision,
                        "model_fingerprint": capability.fingerprint,
                        **({"destination": route.connection.destination} if task == "ask" else {}),
                        "selected_source_ids": [item["source_id"] for item in covered],
                        "coverage": coverage(evidence, covered, len(partials)),
                        "usage": call.usage,
                        "cancellation_token": token,
                        "interpretations": interpretations,
                        "budget": {
                            "requests": call.calls,
                            "token_estimator": "conservative_utf8_bytes_v1",
                            "cost_is_estimate": True,
                        },
                    }
                except ProviderError as exc:
                    last_error = exc
                    if call is not None:
                        # A fallback route shares the task's monetary estimate cap.
                        estimated_spend = call.spent
                    if exc.code in {
                        "cancelled",
                        "permission",
                        "auth",
                        "invalid_input",
                        "provider_refusal",
                        "invalid_output",
                    }:
                        raise
                    # Only explicitly listed, individually authorized routes can be attempted.
                    if time.monotonic() >= deadline:
                        raise
            raise last_error or ProviderError("unsupported", "No selected inference route")
        finally:
            self._active_destinations.pop(token, None)
            self.tokens.release(token)

    @staticmethod
    def _plan_chunks(
        evidence: list[dict[str, Any]], call: _Call, note: str
    ) -> list[list[dict[str, Any]]]:
        """Pack evidence, in order, into requests that each fit the model's context.

        A single source too large for any request is left out (and shows in coverage)."""
        base = len(
            (
                call.prompt
                + note
                + json.dumps(
                    {
                        "output_language": call.language,
                        "context": call.context,
                        "evidence": [],
                        "output_schema": call.schema,
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
            ).encode()
        )
        room = int(((call.route.profile.context_tokens or 0) - call.cap) / 1.1) - base
        if room <= 0:
            raise ProviderError(
                "quota", "Context cannot reserve schema, prompt, output and ten-percent overhead"
            )
        ordered = (
            evidence[:12]
            if call.task == "ask"
            else sorted(
                evidence,
                key=lambda item: (item.get("start_ms") or 0, item["source_id"]),
                reverse=call.task == "cues",
            )
        )
        chunks: list[list[dict[str, Any]]] = []
        current: list[dict[str, Any]] = []
        available = room
        for item in ordered:
            size = len(json.dumps(item, ensure_ascii=False, separators=(",", ":")).encode()) + 2
            if size > room:
                continue
            if size > available:
                chunks.append(current)
                current, available = [], room
            current.append(item)
            available -= size
        if current:
            chunks.append(current)
        return chunks

    async def _call(
        self, call: _Call, selected: list[dict[str, Any]], note: str = ""
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """One validated structured result for `selected`, repairing once without strict schemas."""
        task, prompt, cap, budgets = call.task, call.prompt, call.cap, call.policy.budgets
        context_tokens = call.route.profile.context_tokens or 0
        payload = {
            "output_language": call.language,
            "context": call.context,
            "evidence": selected,
            "output_schema": call.schema,
        }
        message = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        if budgets.max_cost is not None:
            assert budgets.input_price_per_million is not None
            assert budgets.output_price_per_million is not None
            estimate = (
                len((prompt + message).encode("utf-8")) * budgets.input_price_per_million
                + cap * budgets.output_price_per_million
            ) / 1000000
            if estimate > budgets.max_cost:
                raise ProviderError(
                    "quota",
                    "Conservative estimated request cost exceeds configured cap",
                    details={"estimate": estimate, "estimate_only": True},
                )
        messages: list[dict[str, Any]] = [{"role": "user", "content": message}]
        repairs = 0 if call.llm.capabilities.structured_output.strict_schema else 1
        # max_requests bounds the attempts (first answer plus repairs) for one request.
        attempts = min(repairs + 1, budgets.max_requests)
        for attempt in range(attempts):
            current_input = len((prompt + "".join(m["content"] for m in messages)).encode("utf-8"))
            if current_input * 1.1 + cap > context_tokens:
                raise ProviderError(
                    "quota",
                    "Request cannot reserve output and prompt overhead inside model context",
                )
            if budgets.max_cost is not None:
                assert budgets.input_price_per_million is not None
                assert budgets.output_price_per_million is not None
                reserved = (
                    current_input * budgets.input_price_per_million
                    + cap * budgets.output_price_per_million
                ) / 1000000
                if call.spent + reserved > budgets.max_cost:
                    raise ProviderError(
                        "quota", "Request would exceed the task monetary estimate cap"
                    )
                call.spent += reserved
            call.calls += 1
            request = LLMRequest(
                operation_id=call.token,
                task=task,
                policy_revision=call.policy.revision,
                system_text=f"{prompt}{note}\n\nOutput language: write every generated text field in {call.target}. Quotes, names and human notes stay in their original language.",
                messages=messages,
                output_schema=call.schema,
                output_limit=cap,
                deadline=time.monotonic() + call.deadline_seconds,
                cancellation_token=call.token,
            )
            candidate = None
            await self._check_consent(call.route)
            try:
                candidate, usage = await self._collect(call.llm, request, call.cancelled)
                for key, value in usage.items():
                    if isinstance(value, int | float) and not isinstance(value, bool):
                        call.usage[key] = call.usage.get(key, 0) + value
                if isinstance(candidate, dict):
                    prune_sources(candidate, selected)
                result = RESULT_MODELS[task].model_validate(candidate).model_dump(mode="json")
                validate_sources(result, selected)
                return result, self._validate_task(task, result, selected, call.context)
            except (ValidationError, ProviderError) as exc:
                if isinstance(exc, ProviderError) and exc.code != "invalid_output":
                    raise
                reason = (
                    "; ".join(
                        f"{'.'.join(str(part) for part in item['loc'])}: {item['msg']}"
                        for item in exc.errors()[:3]
                    )
                    if isinstance(exc, ValidationError)
                    else exc.message
                )
                repair = [
                    *(
                        [
                            {
                                "role": "assistant",
                                "content": json.dumps(candidate, ensure_ascii=False),
                            }
                        ]
                        if candidate is not None
                        else []
                    ),
                    {
                        "role": "user",
                        "content": f"The prior output was rejected: {reason}. Repair it: emit exactly one complete JSON object satisfying the supplied exact schema and selected source references. Do not add evidence or invent missing facts. Return only the corrected JSON object.",
                    },
                ]
                repair_input = len(
                    (prompt + "".join(m["content"] for m in [*messages, *repair])).encode("utf-8")
                )
                # No repair left, or none that fits the context: report the rejection
                # itself, not the budget, so the cause (e.g. cut-off output) is visible.
                if attempt + 1 >= attempts or repair_input * 1.1 + cap > context_tokens:
                    raise ProviderError(
                        "invalid_output",
                        f"The model's {task} output was rejected ({reason}). Retry, or choose a model that follows JSON schemas more reliably.",
                        retryable=True,
                        details={"reason": reason},
                    ) from None
                messages.extend(repair)
        raise ProviderError("quota", "Task request budget exhausted")

    async def _combine(
        self, call: _Call, partials: list[dict[str, Any]], covered: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """Merge per-chunk results into one result for everything covered."""
        task = call.task
        if task in LIST_FIELDS:
            merged: dict[str, Any] = {}
            for name in LIST_FIELDS[task]:
                seen: set[str] = set()
                items: list[dict[str, Any]] = []
                for partial in partials:
                    for item in cast(list[dict[str, Any]], partial[name]):
                        # Case, spacing and punctuation differences are the same item.
                        text = str(item.get("description") or item.get("title")).casefold()
                        key = " ".join(re.sub(r"[^\w]+", " ", text).split())
                        if key not in seen:
                            seen.add(key)
                            items.append(item)
                merged[name] = items[:100]
            return merged
        # Section results: the model combines the partial sections, citing them as evidence;
        # each citation then becomes the original sources of the section it cites.
        note = COMBINE_NOTE.format(task=task)
        level = 0
        while len(partials) > 1:
            level += 1
            parts: list[dict[str, Any]] = []
            origin: dict[str, dict[str, Any]] = {}
            owner: dict[str, int] = {}
            for index, partial in enumerate(partials):
                for number, section in enumerate(cast(list[dict[str, Any]], partial["sections"])):
                    if not section["body"]:
                        continue  # nothing to combine (an empty outline section)
                    source_id = f"part-{level}-{index}-{number}"
                    parts.append(
                        {
                            "source_id": source_id,
                            "revision": 0,
                            "kind": "partial",
                            "heading": section["heading"],
                            "text": section["body"],
                        }
                    )
                    origin[source_id] = section
                    owner[source_id] = index
            groups = self._plan_chunks(parts, call, note)
            if (
                not groups
                or sum(len(group) for group in groups) < len(parts)
                or len(groups) >= len(partials)
            ):
                # Nothing to combine, a section too large for any request (planning would
                # leave it out), or no progress: keep the sections in order instead.
                return _concatenated(task, partials, covered)
            combined: list[dict[str, Any]] = []
            for group in groups:
                result, _ = await self._call(call, group, note)
                members = [partials[i] for i in sorted({owner[p["source_id"]] for p in group})]
                combined.append(_expanded(task, result, origin, members, covered))
            partials = combined
        return partials[0]

    async def _cancellable(
        self, awaitable: Coroutine[Any, Any, T], cancelled: asyncio.Event | None, deadline: float
    ) -> T:
        operation = asyncio.create_task(awaitable)
        cancel = asyncio.create_task(cancelled.wait()) if cancelled is not None else None
        try:
            waiters: list[asyncio.Task[T] | asyncio.Task[bool]] = [operation]
            if cancel is not None:
                waiters.append(cancel)
            done, _ = await asyncio.wait(
                waiters,
                timeout=max(0, deadline - time.monotonic()),
                return_when=asyncio.FIRST_COMPLETED,
            )
            if operation in done:
                return operation.result()
            if cancel in done:
                raise ProviderError(
                    "cancelled", "Stopped locally; remote processing or billing may continue"
                )
            raise ProviderError(
                "timeout",
                "The model did not finish within the task's time limit; remote processing or billing may continue",
                retryable=True,
            )
        finally:
            if not operation.done():
                operation.cancel()
            if cancel is not None:
                cancel.cancel()
            draining: list[Awaitable[object]] = [operation]
            if cancel is not None:
                draining.append(cancel)
            await asyncio.gather(*draining, return_exceptions=True)

    async def _collect(
        self, llm: NativeLLM, request: LLMRequest, cancelled: asyncio.Event
    ) -> tuple[Any, dict[str, Any]]:
        async def consume() -> tuple[Any, dict[str, Any]]:
            candidate: Any = None
            usage: dict[str, Any] = {}
            async for event in llm.generate(request, cancelled):
                if event.type == "structured_candidate":
                    candidate = event.data["result"]
                elif event.type == "usage":
                    usage.update(event.data)
            if candidate is None:
                raise ProviderError(
                    "invalid_output", "Provider returned no complete structured candidate"
                )
            return candidate, usage

        lock = self.connection_locks.setdefault(llm.connection.id, asyncio.Semaphore(1))
        await self._cancellable(lock.acquire(), cancelled, request.deadline)
        try:
            return await self._cancellable(consume(), cancelled, request.deadline)
        finally:
            lock.release()

    @staticmethod
    def _validate_task(
        task: str,
        result: dict[str, Any],
        evidence: list[dict[str, Any]],
        context: dict[str, Any],
    ) -> list[dict[str, Any]]:
        interpretations: list[dict[str, Any]] = []
        if task == "actions":
            names = {str(name).casefold() for name in context.get("resolved_people", [])}
            for item in evidence:
                if item.get("speaker_name"):
                    names.add(item["speaker_name"].casefold())
            action_keys: set[tuple[str, tuple[str, ...]]] = set()
            clean: list[dict[str, Any]] = []
            for candidate in result["candidates"]:
                if not any(ref.get("quote") for ref in candidate["source_refs"]):
                    continue  # no quoted commitment: not an action, and nothing is invented
                if candidate["assignee"] and candidate["assignee"].casefold() not in names:
                    candidate["assignee"] = None
                from .deadlines import interpret_deadline

                selected_sources = {
                    str(item.get("source_id", item.get("id"))): item for item in evidence
                }
                if candidate["deadline_text"] and not any(
                    candidate["deadline_text"] in selected_sources[ref["source_id"]].get("text", "")
                    for ref in candidate["source_refs"]
                ):
                    candidate["deadline_text"] = None
                interpretation = interpret_deadline(candidate["deadline_text"], context)
                candidate["due_date"] = interpretation["due_date"]
                if candidate["deadline_text"]:
                    interpretations.append(
                        {
                            "description": candidate["description"],
                            "deadline_text": candidate["deadline_text"],
                            **interpretation,
                        }
                    )
                key = (
                    " ".join(candidate["description"].casefold().split()),
                    tuple(sorted(ref["source_id"] for ref in candidate["source_refs"])),
                )
                if key not in action_keys:
                    action_keys.add(key)
                    clean.append(candidate)
            result["candidates"] = clean
        if task == "topics":
            supported: list[dict[str, Any]] = []
            for topic in result["topics"]:
                starts = [
                    ref["start_ms"] for ref in topic["source_refs"] if ref["start_ms"] is not None
                ]
                ends = [ref["end_ms"] for ref in topic["source_refs"] if ref["end_ms"] is not None]
                if (
                    starts
                    and ends
                    and topic["start_ms"] >= min(starts)
                    and topic["end_ms"] <= max(ends)
                ):
                    supported.append(topic)
            result["topics"] = supported
            by_title: dict[str, dict[str, Any]] = {topic["title"]: topic for topic in supported}
            for topic in supported:
                seen = {topic["title"]}
                parent = topic["parent_key"]
                while parent is not None:
                    if parent not in by_title or parent in seen:
                        topic["parent_key"] = None  # unknown parent or cycle: top level
                        break
                    seen.add(parent)
                    parent = by_title[parent]["parent_key"]
                if not context.get("topic_sentiment_enabled", False):
                    topic["sentiment"] = None
        if task == "minutes":
            ids = [section["id"] for section in result["sections"]]
            if len(ids) != len(set(ids)):
                raise ProviderError("invalid_output", "Minutes section ids are not unique")
            outline = [
                cast(dict[str, Any], item)
                for item in cast(list[Any], context.get("outline", []))
                if isinstance(item, dict) and cast(dict[str, Any], item).get("id")
            ]
            outline_ids = [item["id"] for item in outline]
            remaining = iter(outline_ids)
            if outline_ids and all(i in remaining for i in ids):
                # Pruning drops a section whose text cites nothing valid; the outline keeps
                # its slot, empty, as when the meeting had nothing for it.
                sections = cast(list[dict[str, Any]], result["sections"])
                by_id = {section["id"]: section for section in sections}
                filled: list[dict[str, Any]] = [
                    by_id.get(item["id"])
                    or {
                        "id": item["id"],
                        "heading": str(item.get("heading") or item["id"])[:200],
                        "body": "",
                        "source_refs": [],
                        "provenance": "Transcript",
                        "note_ids": [],
                    }
                    for item in outline
                ]
                result["sections"] = filled
            elif outline_ids:
                raise ProviderError(
                    "invalid_output", "Minutes must preserve the selected human outline ids/order"
                )
            body = "\n".join(
                str(section["body"]) for section in cast(list[dict[str, Any]], result["sections"])
            )
            for moment in context.get("important_moments", []):
                if moment.get("include_in_minutes"):
                    for field in ("quote_snapshot", "note"):
                        if moment.get(field) and moment[field] not in body:
                            raise ProviderError(
                                "invalid_output",
                                "Selected important-moment quote/note was not retained verbatim",
                            )
        return interpretations

    def embedding_descriptor(self, policy: dict[str, Any]) -> dict[str, Any]:
        parsed = self._policy(policy)
        caps = resolve_capabilities(parsed.connection, parsed.profile)
        local = parsed.connection.adapter == "e5-onnx"
        return {
            "execution": caps.execution,
            "fingerprint": caps.fingerprint,
            "dimensions": 384 if local else parsed.profile.dimensions,
            "preparation_version": "e5-prefix-attention-mean-l2-v1"
            if local
            else "raw-provider-l2-v1",
            "normalization": "l2",
            "embedding_tokens": caps.limits.embedding_tokens,
            "prefixes": {"query": "query: ", "document": "passage: "} if local else None,
            "tokenizer": parsed.profile.tokenizer
            or ("multilingual-e5-small-pinned" if local else None),
        }

    async def embed(
        self, batch: dict[str, Any] | EmbeddingBatch, policy: dict[str, Any]
    ) -> dict[str, Any]:
        parsed = self._policy(policy)
        caps = resolve_capabilities(parsed.connection, parsed.profile)
        secret = await self._authorize(parsed)
        value = batch if isinstance(batch, EmbeddingBatch) else EmbeddingBatch.model_validate(batch)
        if value.model_fingerprint != caps.fingerprint:
            raise ProviderError(
                "invalid_input",
                "Embedding request fingerprint differs from the selected model and preparation",
            )
        if parsed.connection.adapter != "e5-onnx":
            limit = caps.limits.embedding_tokens or parsed.profile.context_tokens
            if limit is None:
                raise ProviderError(
                    "invalid_input",
                    "Declare the selected embedding model's input token limit before budgeted requests",
                )
            token_upper_bounds = [len(text.encode("utf-8")) for text in value.texts]
            if any(count > limit for count in token_upper_bounds):
                raise ProviderError(
                    "quota",
                    "Embedding input exceeds its conservative UTF-8 token budget; split using the selected tokenizer",
                )
            if parsed.budgets.max_cost is not None:
                price = parsed.budgets.input_price_per_million
                if price is None:
                    raise ProviderError(
                        "unsupported",
                        "A monetary embedding budget requires an explicit input price",
                    )
                if (
                    sum(token_upper_bounds) * price * parsed.budgets.max_requests / 1000000
                    > parsed.budgets.max_cost
                ):
                    raise ProviderError(
                        "quota",
                        "Embedding requests and allowed retries exceed the configured monetary budget",
                    )
        if parsed.connection.adapter == "e5-onnx":
            worker = await self._worker(parsed)
            result = await worker.request("embed", value.model_dump(), timeout=120)
            return EmbeddingResult.model_validate(result).model_dump()
        llm = self.registry.resolve(parsed.connection, parsed.profile, secret)
        result = await CloudEmbedder(llm).embed(
            value,
            deadline=time.monotonic() + (parsed.budgets.deadline_seconds or 120),
            max_retries=parsed.budgets.max_requests - 1,
        )
        return result.model_dump()

    async def discover_models(
        self, connection: dict[str, Any], *, scope: str = "connection_test"
    ) -> list[dict[str, Any]]:
        # Discovery can disclose the connection destination even without meeting text.
        route = Route(
            connection=Connection.model_validate(connection),
            profile=ModelProfile(id="discovery", model="discovery", revision="discovery"),
            scope=scope,
            data_classes=["connection_test"],
        )
        secret = await self._authorize(route)
        return await self.registry.discover_models(route.connection, secret)

    async def prepare_runtime(self, policy: dict[str, Any]) -> dict[str, Any]:
        selected = self._policy(policy)
        await self._authorize(selected)
        worker = await self._worker(selected)
        return {
            "available": True,
            "capabilities": worker.capabilities,
            "model_fingerprint": worker.model_fingerprint,
        }

    async def test_connection(
        self, connection: dict[str, Any], profile: dict[str, Any], *, scope: str = "connection_test"
    ) -> dict[str, Any]:
        route = Route(
            connection=Connection.model_validate(connection),
            profile=ModelProfile.model_validate(profile),
            scope=scope,
            data_classes=["connection_test"],
        )
        secret = await self._authorize(route)
        caps = resolve_capabilities(route.connection, route.profile)
        if route.connection.adapter in {"deepgram", "assemblyai"}:
            from ...infrastructure.providers.asr import CloudASR

            if not secret:
                raise ProviderError("auth", "Selected cloud speech credential is unavailable")
            session = await CloudASR(
                route.connection, route.profile, secret, self.registry.client
            ).open_stream(sample_rate=16000)
            await session.abort()
            return {
                "available": True,
                "capabilities": caps.model_dump(),
                "probe": "actual-cloud-stream-handshake",
                "audio_uploaded": False,
                "outbound_destination": route.connection.destination,
            }
        if route.connection.adapter == "azure-speech":
            from ...infrastructure.providers.local import AzureSDKSession

            worker = await self._worker(route)
            session = AzureSDKSession(
                worker, sample_rate=16000, languages=route.profile.options.get("languages", [])
            )
            try:
                await session.open()
                await session.close()
                return {
                    "available": True,
                    "capabilities": caps.model_dump(),
                    "probe": "actual-sdk-cloud-session",
                    "audio_uploaded": False,
                    "outbound_destination": route.connection.destination,
                }
            finally:
                await worker.close()
        if route.connection.adapter in {
            "faster-whisper",
            "sherpa-parakeet",
            "fermion-phonon",
            "tinyasr",
            "cohere-transcribe",
            "community-1",
            "e5-onnx",
            "azure-speech",
        }:
            worker = await self._worker(route)
            return {
                "available": True,
                "capabilities": caps.model_dump(),
                "probe": "actual-worker-handshake",
                "runtime_capabilities": worker.capabilities,
                "outbound_destination": route.connection.destination,
            }
        if route.profile.options.get("role") == "embeddings":
            value = EmbeddingBatch(
                purpose="query",
                texts=["Explicit user connection test."],
                model_fingerprint=caps.fingerprint,
            )
            output = await CloudEmbedder(
                self.registry.resolve(route.connection, route.profile, secret)
            ).embed(value, deadline=time.monotonic() + 20, max_retries=0)
            return {
                "available": True,
                "capabilities": caps.model_dump(),
                "probe": "actual-embedding",
                "dimensions": output.dimensions,
                "outbound_destination": route.connection.destination,
            }
        llm = self.registry.resolve(route.connection, route.profile, secret)
        probe_schema = {
            "type": "object",
            "properties": {"connected": {"type": "boolean"}},
            "required": ["connected"],
            "additionalProperties": False,
        }
        request = LLMRequest(
            operation_id=str(uuid.uuid4()),
            task="connection_test",
            policy_revision=0,
            system_text='This is an explicit user connection test. Emit only the complete JSON object {"connected":true}.',
            messages=[{"role": "user", "content": "Connection test; no meeting data is included."}],
            output_schema=probe_schema,
            output_limit=min(128, route.profile.output_tokens or 128),
            deadline=time.monotonic() + 20,
            cancellation_token=str(uuid.uuid4()),
        )
        candidate: Any = None
        async for event in llm.generate(request):
            if event.type == "structured_candidate":
                candidate = event.data["result"]
        if (
            not isinstance(candidate, dict)
            or set(cast(dict[str, Any], candidate)) != {"connected"}
            or cast(dict[str, Any], candidate)["connected"] is not True
        ):
            raise ProviderError(
                "invalid_output", "Connection probe returned an invalid complete structured result"
            )
        return {
            "available": True,
            "capabilities": llm.capabilities.model_dump(),
            "probe": "actual-structured-generation",
            "outbound_destination": route.connection.destination,
        }

    async def close(self) -> None:
        for worker in self.registry.worker_runtimes.values():
            await worker.close()
        await self.registry.close()

    async def transcribe(
        self,
        pcm_float32: bytes,
        *,
        sample_rate: int,
        policy: dict[str, Any],
        origin_ms: int = 0,
        stream_id: str | None = None,
        chunk_id: str | None = None,
        vocabulary: list[str] | None = None,
        language: str | None = None,
        cancelled: asyncio.Event | None = None,
        on_hypothesis: Callable[[dict[str, Any]], None | Awaitable[None]] | None = None,
    ) -> list[dict[str, Any]]:
        import io
        import wave
        from array import array

        from ...infrastructure.providers.asr import CloudASR
        from ...infrastructure.providers.azure_file import AzureFileASR
        from ...infrastructure.providers.contracts import TranscriptHypothesis

        parsed = self._policy(policy)
        secret = await self._authorize(parsed)
        adapter = parsed.connection.adapter
        if len(pcm_float32) % 4 or sample_rate <= 0:
            raise ProviderError(
                "invalid_input",
                "ASR requires mono little-endian float32 PCM and a valid sample rate",
            )
        if adapter in {
            "faster-whisper",
            "sherpa-parakeet",
            "fermion-phonon",
            "tinyasr",
            "cohere-transcribe",
        }:
            worker = await self._worker(parsed)
            async with worker.pcm(pcm_float32, sample_rate) as grant:
                output = await worker.request(
                    "transcribe",
                    {
                        **grant,
                        "origin_ms": origin_ms,
                        "stream_id": stream_id or str(uuid.uuid4()),
                        "chunk_id": chunk_id or str(uuid.uuid4()),
                        "language": None if not language or language == "auto" else language,
                        "vocabulary": vocabulary or [],
                    },
                    timeout=120,
                    cancelled=cancelled,
                )
            return [
                TranscriptHypothesis.model_validate(row).model_dump()
                for row in output["hypotheses"]
            ]
        if adapter not in {"deepgram", "assemblyai", "azure-speech"}:
            raise ProviderError("unsupported", "Selected adapter is not an ASR protocol")
        if not secret:
            raise ProviderError("auth", "Cloud ASR requires an available credential")
        samples = array("f")
        samples.frombytes(pcm_float32)
        import sys

        if sys.byteorder != "little":
            samples.byteswap()
        import math

        if any(not math.isfinite(value) for value in samples):
            raise ProviderError("invalid_input", "Audio contains non-finite samples")
        integer = array("h", (round(max(-1, min(1, value)) * 32767) for value in samples))
        if sys.byteorder != "little":
            integer.byteswap()
        if on_hypothesis is not None:
            deadline = time.monotonic() + (parsed.budgets.deadline_seconds or 120)
            session = await self._cancellable(
                self.open_asr_stream(
                    policy=policy,
                    sample_rate=sample_rate,
                    origin_ms=origin_ms,
                    vocabulary=vocabulary,
                    language=language,
                    diarization=bool(parsed.profile.options.get("diarization", False)),
                ),
                cancelled,
                deadline,
            )
            finals: dict[tuple[str, str], dict[str, Any]] = {}
            data = pcm_float32 if adapter == "azure-speech" else integer.tobytes()
            chunk_bytes = max(1, sample_rate // 10) * (4 if adapter == "azure-speech" else 2)

            async def send_audio() -> None:
                for offset in range(0, len(data), chunk_bytes):
                    await session.push(data[offset : offset + chunk_bytes])
                await session.flush()
                await session.close()

            async def receive_hypotheses() -> None:
                async for hypothesis in session.events():
                    row = TranscriptHypothesis.model_validate(hypothesis).model_dump()
                    identity = (row["provider_stream_id"], row["provider_result_id"])
                    if row["is_final"]:
                        previous = finals.get(identity)
                        if previous is None or row["revision"] >= previous["revision"]:
                            finals[identity] = row
                    else:
                        await maybe_await(on_hypothesis(row))

            async def stream_audio() -> None:
                sender = asyncio.create_task(send_audio())
                receiver = asyncio.create_task(receive_hypotheses())
                try:
                    await asyncio.gather(sender, receiver)
                finally:
                    for task in (sender, receiver):
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(sender, receiver, return_exceptions=True)

            try:
                await self._cancellable(stream_audio(), cancelled, deadline)
                return sorted(
                    finals.values(),
                    key=lambda row: (
                        row["start_ms"],
                        row["provider_stream_id"],
                        row["provider_result_id"],
                    ),
                )
            finally:
                await session.abort()
        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as audio:
            audio.setnchannels(1)
            audio.setsampwidth(2)
            audio.setframerate(sample_rate)
            audio.writeframes(integer.tobytes())
        provider = (
            AzureFileASR(parsed.connection, parsed.profile, secret, self.registry.client)
            if adapter == "azure-speech"
            else CloudASR(parsed.connection, parsed.profile, secret, self.registry.client)
        )
        output = await provider.transcribe_file(
            buffer.getvalue(),
            content_type="audio/wav",
            deadline=time.monotonic() + (parsed.budgets.deadline_seconds or 120),
            origin_ms=origin_ms,
            vocabulary=vocabulary or [],
            **({"language": language} if adapter != "azure-speech" else {}),
            diarization=bool(parsed.profile.options.get("diarization", False)),
            cancelled=cancelled,
        )
        return [row.model_dump() for row in output]

    async def open_asr_stream(
        self,
        *,
        policy: dict[str, Any],
        sample_rate: int,
        origin_ms: int = 0,
        vocabulary: list[str] | None = None,
        language: str | None = None,
        diarization: bool = False,
    ) -> CloudSpeechSession | AzureSDKSession | ChunkASRSession:
        from ...infrastructure.providers.asr import CloudASR
        from ...infrastructure.providers.local import AzureSDKSession, ChunkASRSession

        parsed = self._policy(policy)
        secret = await self._authorize(parsed)
        if parsed.connection.adapter in {
            "faster-whisper",
            "sherpa-parakeet",
            "fermion-phonon",
            "tinyasr",
            "cohere-transcribe",
            "azure-speech",
        }:
            worker = await self._worker(parsed)
            if parsed.connection.adapter == "azure-speech":
                return await AzureSDKSession(
                    worker,
                    sample_rate=sample_rate,
                    origin_ms=origin_ms,
                    vocabulary=vocabulary,
                    languages=[language]
                    if language
                    else parsed.profile.options.get("languages", []),
                    diarization=diarization,
                ).open()
            return ChunkASRSession(
                worker,
                sample_rate=sample_rate,
                origin_ms=origin_ms,
                language=language,
                vocabulary=vocabulary,
            )
        if not secret:
            raise ProviderError("auth", "Selected cloud speech credential is unavailable")
        return await CloudASR(
            parsed.connection, parsed.profile, secret, self.registry.client
        ).open_stream(
            sample_rate=sample_rate,
            origin_ms=origin_ms,
            vocabulary=vocabulary,
            language=language,
            diarization=diarization,
        )

    async def diarize(
        self,
        *,
        pcm_float32: bytes | None = None,
        sample_rate: int = 16000,
        policy: dict[str, Any] | None = None,
        origin_ms: int = 0,
        final: bool = False,
        meeting: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if pcm_float32 is None or policy is None:
            raise ProviderError(
                "model_missing",
                "Diarization needs explicitly granted retained or bounded-window PCM plus a selected policy; no full recording is implied",
            )
        parsed = self._policy(policy)
        await self._authorize(parsed)
        worker = await self._worker(parsed)
        caps = resolve_capabilities(parsed.connection, parsed.profile)
        # The pyannote worker runs on CPU unless the profile picks a device; holding the GPU
        # lock there would stall live ASR for every diarization window.
        on_gpu = parsed.profile.options.get("device", "cpu") != "cpu"
        async with self.gpu_lock if on_gpu else contextlib.nullcontext():
            async with worker.pcm(pcm_float32, sample_rate) as grant:
                return await worker.request(
                    "diarize_final" if final else "diarize",
                    {
                        **grant,
                        "origin_ms": origin_ms,
                        "model_fingerprint": caps.fingerprint,
                        "session_id": (meeting or {}).get("id", str(uuid.uuid4())),
                    },
                    timeout=180,
                )

    async def count_vocabulary_tokens(self, profile: dict[str, Any], texts: list[str]) -> list[int]:
        if self.policy_resolver is None:
            worker = self.registry.worker_runtimes.get(profile["id"])
            if worker is None:
                raise ProviderError("model_missing", "The selected tokenizer worker is not ready")
        else:
            parsed = self._policy({"model_profile_id": profile["id"]})
            if parsed.connection.adapter not in {"faster-whisper", "e5-onnx"}:
                raise ProviderError(
                    "unsupported",
                    "This adapter does not supply a local authoritative tokenizer; use a visibly conservative byte bound",
                )
            worker = await self._worker(parsed)
        result = await worker.request("tokenize", {"texts": texts}, timeout=20)
        return result["counts"]

    async def tokenize(self, texts: list[str], *, policy: dict[str, Any]) -> dict[str, Any]:
        parsed = self._policy(policy)
        if parsed.connection.adapter != "e5-onnx":
            raise ProviderError(
                "unsupported",
                "Exact retrieval token offsets require the selected E5 tokenizer runtime",
            )
        worker = await self._worker(parsed)
        return await worker.request("tokenize", {"texts": texts}, timeout=20)

    async def preflight_asr(self, policy: dict[str, Any]) -> dict[str, Any]:
        parsed = self._policy(policy)
        caps = resolve_capabilities(parsed.connection, parsed.profile)
        if not caps.execution == "local" and not {"live_audio", "audio"}.intersection(
            parsed.data_classes
        ):
            raise ProviderError(
                "permission",
                "Cloud capture requires explicit live_audio data-class consent before Start",
            )
        await self._authorize(parsed)
        if parsed.connection.adapter == "azure-speech":
            from ...infrastructure.providers.local import AzureSDKSession

            worker = await self._worker(parsed)
            session = AzureSDKSession(
                worker, sample_rate=16000, languages=parsed.profile.options.get("languages", [])
            )
            try:
                await session.open()
                await session.close()
                return {
                    "available": True,
                    "capabilities": caps.model_dump(),
                    "probe": "actual-sdk-cloud-session",
                    "audio_uploaded": False,
                }
            finally:
                await worker.close()
        if parsed.connection.adapter in {
            "faster-whisper",
            "sherpa-parakeet",
            "fermion-phonon",
            "tinyasr",
            "cohere-transcribe",
        }:
            worker = await self._worker(parsed)
            return {
                "available": True,
                "capabilities": caps.model_dump(),
                "runtime_capabilities": worker.capabilities,
            }
        if parsed.connection.adapter not in {"deepgram", "assemblyai"}:
            raise ProviderError("unsupported", "Selected capture policy is not an ASR adapter")
        session = await self.open_asr_stream(policy=policy, sample_rate=16000)
        await session.abort()
        return {
            "available": True,
            "capabilities": caps.model_dump(),
            "probe": "actual-cloud-stream-handshake",
            "audio_uploaded": False,
        }
