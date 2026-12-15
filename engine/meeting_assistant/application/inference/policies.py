"""Translate persisted resource fields once at the application boundary."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

from ...infrastructure.providers.contracts import (
    ProviderError,
    destination_for,
    normalize_endpoint,
)
from ..connected.common import all_items

if TYPE_CHECKING:
    from ...workspace import Workspace


def connection_value(item: dict[str, Any]) -> dict[str, Any]:
    if "adapter" in item:
        endpoint = normalize_endpoint(item["endpoint"])
        return {
            **item,
            "endpoint": endpoint,
            "destination": destination_for(
                endpoint, adapter=item.get("adapter"), region=item.get("region")
            ),
        }
    settings = item.get("nonsecret_settings", {})
    endpoint = normalize_endpoint(item["endpoint"])
    return {
        "id": item["id"],
        "adapter": item["adapter_id"],
        "endpoint": endpoint,
        "secret_ref": item.get("secret_ref"),
        "auth_scheme": item.get("auth_kind", "none"),
        "execution": item.get("declared_execution", "unknown"),
        "region": item.get("region"),
        "api_version": settings.get("api_version"),
        "destination": destination_for(
            endpoint, adapter=item.get("adapter_id"), region=item.get("region")
        ),
    }


def canonical_connection_fields(
    data: dict[str, Any], *, existing: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Return provider_connections fields with normalized endpoint and authoritative destination_fingerprint."""
    merged = {**(existing or {}), **data}
    raw_endpoint = merged.get("endpoint")
    if not isinstance(raw_endpoint, str) or not raw_endpoint.strip():
        return data
    normalized = normalize_endpoint(raw_endpoint)
    canonical = destination_for(
        normalized, adapter=merged.get("adapter_id"), region=merged.get("region")
    )
    updated: dict[str, Any] = {
        **data,
        "endpoint": normalized,
        "destination_fingerprint": canonical,
    }
    raw_settings = (
        data["nonsecret_settings"]
        if "nonsecret_settings" in data
        else (existing.get("nonsecret_settings") if existing else None)
    )
    if isinstance(raw_settings, dict):
        settings_dict = cast(dict[str, Any], raw_settings)
        if "destination_fingerprint" in settings_dict:
            updated["nonsecret_settings"] = {
                **settings_dict,
                "destination_fingerprint": canonical,
            }
    return updated


def canonicalize_consent_destination(workspace: Workspace, destination: str) -> str:
    """If `destination` matches any provider connection's legacy or canonical destination, return canonical."""
    for row in all_items(workspace, "provider_connections"):
        raw_endpoint = row.get("endpoint")
        if not isinstance(raw_endpoint, str) or not raw_endpoint.strip():
            continue
        try:
            normalized = normalize_endpoint(raw_endpoint)
        except Exception:
            continue
        canonical = destination_for(
            normalized, adapter=row.get("adapter_id"), region=row.get("region")
        )
        if destination == canonical:
            return canonical
        settings = row.get("nonsecret_settings")
        settings_dict = cast(dict[str, Any], settings) if isinstance(settings, dict) else None
        legacy_candidates: list[object] = [
            normalized,
            raw_endpoint.strip(),
            row.get("destination_fingerprint"),
            settings_dict.get("destination_fingerprint") if settings_dict is not None else None,
        ]
        if destination in legacy_candidates:
            return canonical
    return destination


def normalize_legacy_provider_consents(workspace: Workspace) -> int:
    """Rewrite legacy provider_connections and consent destinations to canonical destination_for(...) values.

    Runs inside an existing transaction on workspace open; idempotent and scoped strictly to
    destinations matching persisted provider_connections (never touches calendar/GitHub/Slack/SMTP).
    """
    mapping: dict[str, str] = {}
    updated = 0
    for row in all_items(workspace, "provider_connections"):
        raw_endpoint = row.get("endpoint")
        if not isinstance(raw_endpoint, str) or not raw_endpoint.strip():
            continue
        try:
            normalized = normalize_endpoint(raw_endpoint)
        except Exception:
            continue
        canonical = destination_for(
            normalized, adapter=row.get("adapter_id"), region=row.get("region")
        )
        settings = row.get("nonsecret_settings")
        settings_dict = cast(dict[str, Any], settings) if isinstance(settings, dict) else None
        legacy_candidates: list[object] = [
            normalized,
            raw_endpoint.strip(),
            row.get("destination_fingerprint"),
            settings_dict.get("destination_fingerprint") if settings_dict is not None else None,
        ]
        for candidate in legacy_candidates:
            if isinstance(candidate, str) and candidate and candidate != canonical:
                mapping[candidate] = canonical
        changes: dict[str, Any] = {}
        if row.get("destination_fingerprint") != canonical:
            changes["destination_fingerprint"] = canonical
        if (
            settings_dict is not None
            and "destination_fingerprint" in settings_dict
            and settings_dict.get("destination_fingerprint") != canonical
        ):
            changes["nonsecret_settings"] = {
                **settings_dict,
                "destination_fingerprint": canonical,
            }
        if changes:
            workspace.put(
                "provider_connections",
                row["id"],
                changes,
                expected_revision=row["revision"],
            )
            updated += 1
    if mapping:
        for consent in all_items(workspace, "consents"):
            dest = consent.get("destination_fingerprint")
            if isinstance(dest, str) and dest in mapping:
                workspace.put(
                    "consents",
                    consent["id"],
                    {"destination_fingerprint": mapping[dest]},
                    expected_revision=consent["revision"],
                )
                updated += 1
    return updated


def profile_value(item: dict[str, Any]) -> dict[str, Any]:
    if "model" in item:
        return item
    options = {**item.get("options", {}), "role": item.get("role", "llm")}
    caps = item.get("resolved_capabilities", {})
    limits = caps.get("limits", {})
    return {
        "id": item["id"],
        "model": item["model_id"],
        "revision": item.get("artifact_fingerprint")
        or options.get("revision")
        or f"user-profile-revision-{item.get('revision', 1)}",
        "options": options,
        "context_tokens": item.get("context_window")
        or options.get("context_tokens")
        or limits.get("context_tokens"),
        "output_tokens": options.get("output_tokens") or limits.get("output_tokens"),
        "dimensions": options.get("dimensions"),
        "tokenizer": options.get("tokenizer"),
    }


def resolve_policy(workspace: Workspace, value: dict[str, Any]) -> dict[str, Any]:
    if value.get("policy_id"):
        stored = workspace.get("task_policies", value["policy_id"])
        if stored is None:
            raise ProviderError("invalid_input", "Selected task policy no longer exists")
        value = {**stored, **{k: v for k, v in value.items() if k != "policy_id"}}
    if value.get("connection") and value.get("profile"):
        return {
            **value,
            "connection": connection_value(value["connection"]),
            "profile": profile_value(value["profile"]),
        }
    profile_id = value.get("model_profile_id", value.get("profile_id"))
    if not profile_id:
        raise ProviderError("invalid_input", "Task policy must select an explicit model profile")
    profile = workspace.get("model_profiles", profile_id)
    if profile is None:
        raise ProviderError("model_missing", "Selected model profile no longer exists")
    connection = workspace.get("provider_connections", profile["connection_id"])
    if connection is None:
        raise ProviderError("model_missing", "Selected provider connection no longer exists")
    if connection.get("enabled") is False:
        raise ProviderError(
            "connection_disabled",
            "Selected provider connection is disabled. Re-save the connection in AI setup to re-enable it.",
        )
    fallbacks: list[dict[str, Any]] = []
    for fallback_id in value.get("fallback_ids", []):
        fallback = resolve_policy(
            workspace,
            {
                "model_profile_id": fallback_id,
                "scope": value.get("scope", "workspace"),
                "data_classes": value.get("data_classes", ["meeting_text"]),
            },
        )
        fallbacks.append(
            {key: fallback[key] for key in ("connection", "profile", "scope", "data_classes")}
        )
    return {
        "connection": connection_value(connection),
        "profile": profile_value(profile),
        "scope": value.get("scope", "workspace"),
        "data_classes": value.get("data_classes", ["meeting_text"]),
        "revision": value.get("revision", 1),
        "output_language": value.get("language", value.get("output_language")),
        "fallbacks": fallbacks,
        "budgets": value.get(
            "budgets",
            {
                # 60000 is the column default, not a user choice; the task's own default applies.
                "deadline_seconds": value["deadline_ms"] / 1000
                if value.get("deadline_ms") not in (None, 60000)
                else None,
                "output_tokens": value.get("token_limit"),
                "max_requests": value.get("max_requests", 2),
                "max_cost": value.get("budget_limit") if value.get("budget_limit", 0) > 0 else None,
                "input_price_per_million": value.get("input_price_per_million"),
                "output_price_per_million": value.get("output_price_per_million"),
            },
        ),
    }
