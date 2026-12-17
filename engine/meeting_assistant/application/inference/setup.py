"""First-run provisioning: turn a downloaded model or a chosen LLM into a ready task route."""

from __future__ import annotations

from collections.abc import Awaitable
from typing import TYPE_CHECKING, Any

import httpx

from ...domain.errors import AppError, require
from ...domain.model import new_id, now_ms
from ...infrastructure.providers.contracts import (
    Connection,
    ModelProfile,
    ProviderError,
    destination_for,
    endpoint_origin,
    is_loopback,
    normalize_endpoint,
)
from ...infrastructure.providers.llm import http_message
from ...infrastructure.providers.registry import DESCRIPTORS, resolve_capabilities
from ...infrastructure.workers.models import FAMILIES
from ..connected.common import all_items, privacy_guard
from ..routing import task_policy
from .policies import canonical_connection_fields, connection_value, profile_value
from .service import InferenceService

if TYPE_CHECKING:
    from ...workspace import Workspace

OLLAMA = "http://127.0.0.1:11434"
FIXED_ENDPOINTS = {
    "ollama": OLLAMA,
    "openrouter": "https://openrouter.ai/api/v1",
    "openai": "https://api.openai.com/v1",
    "anthropic": "https://api.anthropic.com/v1",
    "gemini": "https://generativelanguage.googleapis.com/v1beta",
}
BEARER_LISTING = {"openai", "openrouter", "openai-compatible"}
LOCAL_ROLES = ("asr", "diarization", "embeddings")
ADAPTERS = {family: adapter for adapter, family in FAMILIES.items()}


def is_ollama_cloud_model(model: str) -> bool:
    """True when an Ollama model name routes to Ollama's remote cloud service."""
    lower = model.strip().lower()
    return lower == "cloud" or lower.endswith((":cloud", "-cloud")) or lower.endswith("cloud")


def ensure(
    w: Workspace, collection: str, match: dict[str, Any], data: dict[str, Any]
) -> dict[str, Any]:
    """Create the row identified by `match`, or bring an existing one up to `data`."""
    for row in w.list(collection):
        if all(row.get(key) == value for key, value in match.items()):
            if all(row.get(key) == value for key, value in data.items()):
                return row
            return w.put(collection, row["id"], data, expected_revision=row["revision"])
    return w.put(collection, new_id(), {**match, **data})


def provision_local(
    w: Workspace, entry: dict[str, Any], runtime_id: str, gpu: bool
) -> dict[str, Any] | None:
    """Connection, profile and global task policy (switched to this model) for an installed local model."""
    role = entry.get("role")
    adapter = ADAPTERS.get(entry.get("runtime", {}).get("family", ""))
    if role not in LOCAL_ROLES or adapter is None:
        return None
    with w.transaction():
        local_endpoint = "local://" + adapter
        connection = ensure(
            w,
            "provider_connections",
            {"adapter_id": adapter, "endpoint": local_endpoint},
            canonical_connection_fields(
                {
                    "adapter_id": adapter,
                    "endpoint": local_endpoint,
                    "display_name": adapter,
                    "auth_kind": "none",
                    "declared_execution": "local",
                }
            ),
        )
        profile = ensure(
            w,
            "model_profiles",
            {"connection_id": connection["id"], "role": role, "model_id": entry["id"]},
            {
                "options": {
                    "catalog_id": entry["id"],
                    "revision": entry["revision"],
                    "runtime_id": runtime_id,
                    **({"device": "cuda"} if gpu else {}),
                }
            },
        )
        policy = ensure(
            w,
            "task_policies",
            {"task": role, "project_id": None},
            {"model_profile_id": profile["id"]},
        )
        policy_id = policy["id"]
    return {"connection_id": connection["id"], "profile_id": profile["id"], "policy_id": policy_id}


def current_choice(w: Workspace, tasks: tuple[str, ...]) -> dict[str, Any] | None:
    """The profile a task is routed to, as {profile_id, model_id, label, gpu, adapter}."""
    for task in tasks:
        route = task_policy(w, task)
        policy = (
            w.get("task_policies", route["policy_id"]) if route and "policy_id" in route else None
        )
        profile = (
            w.get(
                "model_profiles", policy.get("model_profile_id") or policy.get("profile_id") or ""
            )
            if policy
            else None
        )
        connection = w.get("provider_connections", profile["connection_id"]) if profile else None
        if profile and connection:
            return {
                "profile_id": profile["id"],
                "model_id": profile["model_id"],
                "label": profile["model_id"],
                "gpu": profile.get("options", {}).get("device") == "cuda",
                "adapter": connection["adapter_id"],
            }
    return None


def ollama_chat_models(rows: list[dict[str, Any]]) -> list[str]:
    """Ollama /api/tags names that can chat, largest first; embedding-only models can't summarize."""
    models: list[tuple[int, str]] = []
    for row in rows:
        if not isinstance(row, dict):  # pyright: ignore[reportUnnecessaryIsInstance]
            continue
        name = row.get("name")
        if not isinstance(name, str) or not name:
            continue
        details: dict[str, Any] = row["details"] if isinstance(row.get("details"), dict) else {}
        families: list[Any] = [details.get("family"), *(details.get("families") or [])]
        if "embed" in name.lower() or any(
            isinstance(family, str) and "bert" in family for family in families
        ):
            continue
        size = row.get("size")
        models.append((size if isinstance(size, int) else 0, name))
    return [name for _, name in sorted(models, key=lambda model: -model[0])]


async def setup_status(w: Workspace, service: InferenceService) -> dict[str, Any]:
    ollama: dict[str, Any] = {"available": False, "models": []}
    try:
        response = await service.registry.client.get(OLLAMA + "/api/tags", timeout=1.0)
        response.raise_for_status()
        ollama = {"available": True, "models": ollama_chat_models(response.json()["models"])}
    except Exception:  # noqa: BLE001 - an absent or odd Ollama only means "not available"
        pass
    asr = current_choice(w, ("asr",))
    diarization = current_choice(w, ("diarization",))
    runtime = service.model_runtime
    return {
        "asr_ready": task_policy(w, "asr") is not None,
        "llm_ready": task_policy(w, "summary") is not None,
        "ollama": ollama,
        "asr": asr and {**asr, "language_selectable": FAMILIES.get(asr["adapter"]) == "whisper"},
        "diarization": diarization
        and {
            **diarization,
            "state": runtime.state(diarization["profile_id"]) if runtime else "stopped",
        },
        "llm": current_choice(w, ("summary", "general")),
    }


async def setup_models(
    w: Workspace, service: InferenceService, p: dict[str, Any]
) -> dict[str, list[dict[str, Any]]]:
    """List the models a provider offers: [{id, name?, context_length?}]. Unsupported adapters list none."""
    adapter = p["adapter"]
    if adapter != "ollama" and adapter not in BEARER_LISTING:
        return {"items": []}
    base = (
        FIXED_ENDPOINTS["openrouter"]
        if adapter == "openrouter"
        else p.get("endpoint") or FIXED_ENDPOINTS.get(adapter)
    )
    if not base:
        raise ProviderError("invalid_input", "This provider needs an endpoint")
    try:
        base = normalize_endpoint(base)
    except AppError as exc:
        raise ProviderError("invalid_input", exc.message) from None
    loopback = is_loopback(base)
    accepted_destination = p.get("accepted_destination") is True
    destination = destination_for(base, adapter=adapter)

    def has_active_consent() -> bool:
        return any(
            c["destination_fingerprint"] == destination and c.get("revoked_at") is None
            for c in all_items(w, "consents")
        )

    if not loopback:
        privacy_guard(w)
        if not has_active_consent():
            require(
                accepted_destination,
                "consent_required",
                "Explicit consent for this destination is required before listing models.",
                status=403,
                details={
                    "destination_fingerprint": destination,
                    "data_classes": ["model_listing"],
                    "scope": "workspace",
                },
            )
    headers: dict[str, str] = {}
    bind_connection = False
    if adapter != "ollama":
        secret_ref = p.get("secret_ref")
        if not secret_ref:
            raise ProviderError("invalid_input", "Store an API key to list models")
        requested_origin = endpoint_origin(base)
        connections = all_items(w, "provider_connections")
        bound_rows = [row for row in connections if row.get("secret_ref") == secret_ref]
        if bound_rows:
            bound_to_requested = any(
                row.get("adapter_id") == adapter
                and row.get("endpoint")
                and endpoint_origin(row["endpoint"]) == requested_origin
                for row in bound_rows
            )
            if not bound_to_requested:
                raise ProviderError(
                    "permission",
                    "This API key reference is already bound to a different endpoint.",
                )
        elif not loopback and not accepted_destination:
            raise ProviderError(
                "permission",
                "This API key reference is not bound to a saved connection for this endpoint.",
            )
        else:
            bind_connection = True
        if not loopback and accepted_destination:
            with w.transaction():
                if not has_active_consent():
                    w.put(
                        "consents",
                        new_id(),
                        {
                            "purpose": "model_listing",
                            "destination_fingerprint": destination,
                            "data_classes": ["model_listing"],
                            "scope": "workspace",
                            "accepted_at": now_ms(),
                        },
                    )
                if bind_connection:
                    existing_connection = next(
                        (
                            row
                            for row in connections
                            if row.get("adapter_id") == adapter and row.get("endpoint") == base
                        ),
                        None,
                    )
                    ensure(
                        w,
                        "provider_connections",
                        {"adapter_id": adapter, "endpoint": base},
                        canonical_connection_fields(
                            {
                                "adapter_id": adapter,
                                "endpoint": base,
                                "display_name": adapter,
                                "declared_execution": "remote",
                                "enabled": True,
                                "auth_kind": "bearer",
                                "secret_ref": secret_ref,
                            },
                            existing=existing_connection,
                        ),
                    )
        elif bind_connection and loopback:
            with w.transaction():
                existing_connection = next(
                    (
                        row
                        for row in connections
                        if row.get("adapter_id") == adapter and row.get("endpoint") == base
                    ),
                    None,
                )
                ensure(
                    w,
                    "provider_connections",
                    {"adapter_id": adapter, "endpoint": base},
                    canonical_connection_fields(
                        {
                            "adapter_id": adapter,
                            "endpoint": base,
                            "display_name": adapter,
                            "declared_execution": "local",
                            "enabled": True,
                            "auth_kind": "bearer",
                            "secret_ref": secret_ref,
                        },
                        existing=existing_connection,
                    ),
                )
        headers["Authorization"] = f"Bearer {await w.resolve_secret(secret_ref)}"
        if not loopback:
            privacy_guard(w)
            if not has_active_consent():
                require(
                    False,
                    "consent_required",
                    "Explicit consent for this destination is required before listing models.",
                    status=403,
                    details={
                        "destination_fingerprint": destination,
                        "data_classes": ["model_listing"],
                        "scope": "workspace",
                    },
                )
    elif not loopback and accepted_destination:
        with w.transaction():
            if not has_active_consent():
                w.put(
                    "consents",
                    new_id(),
                    {
                        "purpose": "model_listing",
                        "destination_fingerprint": destination,
                        "data_classes": ["model_listing"],
                        "scope": "workspace",
                        "accepted_at": now_ms(),
                    },
                )
    url = base.rstrip("/") + ("/api/tags" if adapter == "ollama" else "/models")
    try:
        response = await service.registry.client.get(url, headers=headers, timeout=10.0)
        response.raise_for_status()
        body: dict[str, Any] = response.json()
    except httpx.HTTPStatusError as exc:
        code = "invalid_input" if exc.response.status_code in (401, 403) else "unavailable"
        raise ProviderError(code, http_message("", exc.response.status_code)) from exc
    except (httpx.HTTPError, ValueError) as exc:
        raise ProviderError(
            "unavailable", "Couldn't reach the AI provider to list its models."
        ) from exc
    rows: list[dict[str, Any]] = body.get("models" if adapter == "ollama" else "data") or []
    if adapter == "ollama":
        return {"items": [{"id": name} for name in ollama_chat_models(rows)]}
    items: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):  # pyright: ignore[reportUnnecessaryIsInstance]
            continue
        model_id = row.get("id")
        if not isinstance(model_id, str) or not model_id:
            continue
        item: dict[str, Any] = {"id": model_id}
        if isinstance(row.get("name"), str):
            item["name"] = row["name"]
        if isinstance(row.get("context_length"), int):
            item["context_length"] = row["context_length"]
        items.append(item)
    return {"items": items}


def setup_llm(w: Workspace, p: dict[str, Any]) -> dict[str, Any] | Awaitable[dict[str, Any]]:
    adapter = p["adapter"]
    if not any(d["id"] == adapter and "llm" in d["roles"] for d in DESCRIPTORS):
        raise ProviderError("invalid_input", "Choose a supported AI provider")
    endpoint = FIXED_ENDPOINTS.get(adapter) if adapter == "openrouter" else None
    endpoint = endpoint or p.get("endpoint") or FIXED_ENDPOINTS.get(adapter)
    if not endpoint:
        raise ProviderError("invalid_input", "This provider needs an endpoint")
    endpoint = normalize_endpoint(endpoint)
    loopback = is_loopback(endpoint)
    # Ollama also serves cloud models (`*:cloud`, `*-cloud`, `*cloud`) that leave this machine.
    ollama_local = adapter == "ollama" and loopback and not is_ollama_cloud_model(p["model"])
    replaced_secret_ref: str | None = None
    with w.transaction():
        existing_connection = next(
            (
                row
                for row in w.list("provider_connections")
                if row.get("adapter_id") == adapter and row.get("endpoint") == endpoint
            ),
            None,
        )
        if (
            existing_connection
            and p.get("secret_ref")
            and existing_connection.get("secret_ref")
            and existing_connection["secret_ref"] != p["secret_ref"]
        ):
            replaced_secret_ref = existing_connection["secret_ref"]
        connection = ensure(
            w,
            "provider_connections",
            {"adapter_id": adapter, "endpoint": endpoint},
            canonical_connection_fields(
                {
                    "adapter_id": adapter,
                    "endpoint": endpoint,
                    "display_name": adapter,
                    "declared_execution": "local" if loopback else "remote",
                    "enabled": True,
                    # A payload without a key keeps the saved one.
                    **(
                        {"auth_kind": "bearer", "secret_ref": p["secret_ref"]}
                        if p.get("secret_ref")
                        else {}
                    ),
                },
                existing=existing_connection,
            ),
        )
        profile = ensure(
            w,
            "model_profiles",
            {"connection_id": connection["id"], "role": "llm", "model_id": p["model"]},
            {
                "options": {"execution_confirmed": True} if ollama_local else {},
                "context_window": p.get("context_window", 8192),
            },
        )
        ensure(
            w,
            "task_policies",
            {"task": "general", "project_id": None},
            {"model_profile_id": profile["id"]},
        )
        for row in w.list("task_policies"):
            if (
                row["task"] == "summary"
                and row.get("project_id") is None
                and row.get("model_profile_id") != profile["id"]
            ):
                w.put(
                    "task_policies",
                    row["id"],
                    {"model_profile_id": profile["id"]},
                    expected_revision=row["revision"],
                )
        destination = connection_value(connection)["destination"]
        local = (
            resolve_capabilities(
                Connection.model_validate(connection_value(connection)),
                ModelProfile.model_validate(profile_value(profile)),
            ).execution
            == "local"
        )
        route = task_policy(w, "general")
        if not local and route:
            classes, scope = route["data_classes"], route["scope"]
            if not any(
                c["destination_fingerprint"] == destination
                and c.get("revoked_at") is None
                and c["scope"] == scope
                and set(classes) <= set(c["data_classes"])
                for c in w.list("consents")
            ):
                require(
                    p.get("accepted_destination") is True,
                    "consent_required",
                    "Explicit destination, data-class and scope consent is required.",
                    status=403,
                    details={
                        "destination_fingerprint": destination,
                        "data_classes": classes,
                        "scope": scope,
                    },
                )
                w.put(
                    "consents",
                    new_id(),
                    {
                        "purpose": "summaries",
                        "destination_fingerprint": destination,
                        "data_classes": classes,
                        "scope": scope,
                        "accepted_at": now_ms(),
                    },
                )
    output = {"connection_id": connection["id"], "profile_id": profile["id"]}
    if replaced_secret_ref:
        pending = w.schedule_delete_secret(replaced_secret_ref)
        if pending is not None:

            async def _finish_setup(
                coro: Awaitable[bool] = pending, res: dict[str, Any] = output
            ) -> dict[str, Any]:
                await coro
                return res

            return _finish_setup()
    return output
