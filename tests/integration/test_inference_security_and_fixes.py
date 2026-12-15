"""Regression tests for EngineInference security, application, and infrastructure fixes."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from meeting_assistant.application.analysis import promote_result
from meeting_assistant.application.connected.issues import IssueService
from meeting_assistant.application.connected.network import ProviderHTTP
from meeting_assistant.application.inference.policies import connection_value
from meeting_assistant.application.inference.service import InferenceService
from meeting_assistant.application.inference.setup import setup_llm, setup_models
from meeting_assistant.domain.errors import AppError
from meeting_assistant.domain.model import new_id
from meeting_assistant.infrastructure.providers.asr import CloudASR, CloudSpeechSession
from meeting_assistant.infrastructure.providers.azure_file import AzureFileASR
from meeting_assistant.infrastructure.providers.contracts import (
    Connection,
    ModelProfile,
    ProviderError,
    TranscriptHypothesis,
)
from meeting_assistant.infrastructure.providers.llm import json_request, safe_endpoint
from meeting_assistant.infrastructure.providers.local import AzureSDKSession
from meeting_assistant.infrastructure.providers.registry import ProviderRegistry
from meeting_assistant.workspace import Workspace


class _FakeVault:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    async def request(self, operation: str, payload: dict[str, Any]) -> dict[str, Any]:
        ref = str(payload.get("secret_ref", ""))
        if operation == "vault.store":
            self.values[ref] = str(payload["value"])
            return {"stored": True}
        if operation == "vault.resolve":
            if ref not in self.values:
                raise AppError("vault_error", "secret not found", status=503)
            return {"value": self.values[ref]}
        if operation == "vault.delete":
            self.values.pop(ref, None)
            return {"deleted": True}
        raise AssertionError(operation)


@pytest.fixture
def workspace(tmp_path: Path):
    w = Workspace(tmp_path / "workspace" / "workspace.sqlite3", native_gateway=_FakeVault())
    try:
        yield w
    finally:
        w.close()


# --- SecurityAudit S1: setup_models, normalize_endpoint, safe_endpoint ---


async def test_setup_models_enforces_privacy_consent_secret_binding_and_allows_lan_http(
    workspace: Workspace,
) -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, json={"data": [{"id": "gpt-4o-mini"}]})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    service = InferenceService(
        ProviderRegistry(client), workspace.resolve_secret, workspace.check_consent
    )
    try:
        stored = (await workspace.store_secret("sk-test-key"))["secret_ref"]
        other_ref = (await workspace.store_secret("sk-other-key"))["secret_ref"]

        # Credential-bearing endpoint is rejected.
        with pytest.raises(ProviderError) as exc:
            await setup_models(
                workspace,
                service,
                {
                    "adapter": "openai-compatible",
                    "endpoint": "https://user:pass@evil.example/v1",
                    "secret_ref": stored,
                },
            )
        assert exc.value.code == "invalid_input"
        assert seen == []

        # Missing consent for remote destination is rejected with consent_required.
        with pytest.raises(AppError) as app_exc:
            await setup_models(
                workspace,
                service,
                {
                    "adapter": "openai-compatible",
                    "endpoint": "https://api.example.com/v1",
                    "secret_ref": stored,
                },
            )
        assert (app_exc.value.code, app_exc.value.status) == ("consent_required", 403)
        assert seen == []

        # Save connection + consent for https://api.example.com/v1 with `stored`.
        setup_llm(
            workspace,
            {
                "adapter": "openai-compatible",
                "endpoint": "https://api.example.com/v1",
                "model": "gpt-4o-mini",
                "secret_ref": stored,
                "accepted_destination": True,
            },
        )

        # Unbound secret_ref is rejected even when consent exists.
        with pytest.raises(ProviderError) as exc:
            await setup_models(
                workspace,
                service,
                {
                    "adapter": "openai-compatible",
                    "endpoint": "https://api.example.com/v1",
                    "secret_ref": other_ref,
                },
            )
        assert exc.value.code == "permission"
        assert seen == []

        # Bound secret_ref + consent succeeds.
        res = await setup_models(
            workspace,
            service,
            {
                "adapter": "openai-compatible",
                "endpoint": "https://api.example.com/v1",
                "secret_ref": stored,
            },
        )
        assert res["items"] == [{"id": "gpt-4o-mini"}]
        assert seen == ["https://api.example.com/v1/models"]

        # LAN HTTP server with consent and bound key continues to work for existing installs.
        lan_ref = (await workspace.store_secret("sk-lan-key"))["secret_ref"]
        setup_llm(
            workspace,
            {
                "adapter": "openai-compatible",
                "endpoint": "192.168.1.9:8080",
                "model": "llama3",
                "secret_ref": lan_ref,
                "accepted_destination": True,
            },
        )
        lan_res = await setup_models(
            workspace,
            service,
            {
                "adapter": "openai-compatible",
                "endpoint": "http://192.168.1.9:8080",
                "secret_ref": lan_ref,
            },
        )
        assert lan_res["items"] == [{"id": "gpt-4o-mini"}]
        assert seen[-1] == "http://192.168.1.9:8080/models"

        # Privacy mode blocks remote setup_models.
        settings = workspace.require_item("workspace_settings", "workspace")
        workspace.dispatch(
            "settings.save",
            {
                "expected_revision": settings["revision"],
                "settings": {"privacy": {"network_disabled": True}},
            },
        )
        with pytest.raises(AppError) as app_exc:
            await setup_models(
                workspace,
                service,
                {
                    "adapter": "openai-compatible",
                    "endpoint": "https://api.example.com/v1",
                    "secret_ref": stored,
                },
            )
        assert app_exc.value.code == "privacy_mode"
    finally:
        await client.aclose()


async def test_setup_models_presave_discovery_consent_and_secret_binding(
    workspace: Workspace,
) -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, json={"data": [{"id": "gpt-4o-mini"}]})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    service = InferenceService(
        ProviderRegistry(client), workspace.resolve_secret, workspace.check_consent
    )
    try:
        fresh_ref = (await workspace.store_secret("sk-fresh-key"))["secret_ref"]
        other_origin_ref = (await workspace.store_secret("sk-other-origin"))["secret_ref"]
        setup_llm(
            workspace,
            {
                "adapter": "openai-compatible",
                "endpoint": "https://other.example.com/v1",
                "model": "gpt-other",
                "secret_ref": other_origin_ref,
                "accepted_destination": True,
            },
        )

        # 1. Without accepted_destination and without existing consent -> consent_required.
        with pytest.raises(AppError) as consent_err:
            await setup_models(
                workspace,
                service,
                {
                    "adapter": "openai-compatible",
                    "endpoint": "https://new.example.com/v1",
                    "secret_ref": fresh_ref,
                },
            )
        assert (consent_err.value.code, consent_err.value.status) == ("consent_required", 403)
        assert seen == []

        # 2. With accepted_destination=True and a freshly stored unbound secret_ref -> succeeds,
        # records consent for canonical destination, and binds secret_ref to that origin.
        res = await setup_models(
            workspace,
            service,
            {
                "adapter": "openai-compatible",
                "endpoint": "https://new.example.com/v1",
                "secret_ref": fresh_ref,
                "accepted_destination": True,
            },
        )
        assert res["items"] == [{"id": "gpt-4o-mini"}]
        assert seen == ["https://new.example.com/v1/models"]
        assert any(
            c["destination_fingerprint"] == "https://new.example.com"
            and c.get("revoked_at") is None
            for c in workspace.list("consents")
        )
        assert any(
            row.get("secret_ref") == fresh_ref
            and row.get("endpoint") == "https://new.example.com/v1"
            for row in workspace.list("provider_connections")
        )

        # 3. A secret_ref already bound to a different origin is still rejected even with accepted_destination=True.
        with pytest.raises(ProviderError) as bound_err:
            await setup_models(
                workspace,
                service,
                {
                    "adapter": "openai-compatible",
                    "endpoint": "https://another.example.com/v1",
                    "secret_ref": fresh_ref,
                    "accepted_destination": True,
                },
            )
        assert bound_err.value.code == "permission"
        assert len(seen) == 1
    finally:
        await client.aclose()


def test_normalize_legacy_provider_consents_paginates_beyond_200_providers(
    workspace: Workspace,
) -> None:
    from meeting_assistant.application.inference.policies import (
        canonicalize_consent_destination,
        normalize_legacy_provider_consents,
    )
    from meeting_assistant.domain.model import now_ms
    from meeting_assistant.infrastructure.providers.contracts import destination_for

    with workspace.transaction():
        for i in range(205):
            endpoint = f"https://provider-{i}.example.com/v1"
            workspace.put(
                "provider_connections",
                new_id(),
                {
                    "adapter_id": "openai-compatible",
                    "display_name": f"Provider {i}",
                    "endpoint": endpoint,
                    "destination_fingerprint": endpoint,
                    "declared_execution": "remote",
                },
            )
            workspace.put(
                "consents",
                new_id(),
                {
                    "purpose": "summaries",
                    "destination_fingerprint": endpoint,
                    "data_classes": ["meeting_text"],
                    "scope": "workspace",
                    "accepted_at": now_ms(),
                },
            )
    last_legacy = "https://provider-204.example.com/v1"
    last_canonical = destination_for(last_legacy, adapter="openai-compatible")
    assert canonicalize_consent_destination(workspace, last_legacy) == last_canonical

    with workspace.transaction():
        updated = normalize_legacy_provider_consents(workspace)
    assert updated >= 410

    from meeting_assistant.application.connected.common import all_items

    provider_dests = {
        row["endpoint"]: row["destination_fingerprint"]
        for row in all_items(workspace, "provider_connections")
    }
    consent_dests = {row["destination_fingerprint"] for row in all_items(workspace, "consents")}
    assert provider_dests[last_legacy] == last_canonical
    assert last_canonical in consent_dests
    assert last_legacy not in consent_dests


def test_safe_endpoint_allows_lan_http_and_rejects_credentials() -> None:
    assert safe_endpoint("http://127.0.0.1:11434/") == "http://127.0.0.1:11434"
    assert safe_endpoint("http://192.168.1.9:8080/") == "http://192.168.1.9:8080"
    assert safe_endpoint("https://api.example.com/v1") == "https://api.example.com/v1"
    for bad in (
        "http://user:pass@192.168.1.9:8080",
        "https://api.example.com/v1?token=secret",
        "https://api.example.com/v1#frag",
    ):
        with pytest.raises(ProviderError) as exc:
            safe_endpoint(bad)
        assert exc.value.code == "invalid_input"


def test_legacy_provider_consents_normalized_on_reopen_without_touching_connected(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "legacy_consents" / "workspace.sqlite3"
    w = Workspace(db_path)
    try:
        # Persist a legacy OpenAI connection whose consent uses the full /v1 endpoint,
        # plus a legacy custom-fingerprint connection, plus unrelated connected-provider consents.
        w.put(
            "provider_connections",
            "conn-openai",
            {
                "adapter_id": "openai",
                "display_name": "OpenAI",
                "endpoint": "https://api.openai.com/v1",
                "declared_execution": "remote",
                "auth_kind": "bearer",
            },
        )
        w.put(
            "provider_connections",
            "conn-custom",
            {
                "adapter_id": "openai-compatible",
                "display_name": "Custom",
                "endpoint": "http://192.168.1.9:8080/v1",
                "declared_execution": "remote",
                "nonsecret_settings": {"destination_fingerprint": "legacy-custom-fp"},
            },
        )
        w.put(
            "consents",
            "consent-openai",
            {
                "purpose": "summaries",
                "destination_fingerprint": "https://api.openai.com/v1",
                "data_classes": ["transcript", "notes", "metadata"],
                "scope": "workspace",
                "accepted_at": 1,
                "policy_version": "1",
            },
        )
        w.put(
            "consents",
            "consent-custom",
            {
                "purpose": "summaries",
                "destination_fingerprint": "legacy-custom-fp",
                "data_classes": ["transcript"],
                "scope": "workspace",
                "accepted_at": 1,
                "policy_version": "1",
            },
        )
        w.put(
            "consents",
            "consent-github",
            {
                "purpose": "github_issue",
                "destination_fingerprint": "github:owner/repo",
                "data_classes": ["action_summary"],
                "scope": "workspace",
                "accepted_at": 1,
                "policy_version": "1",
            },
        )
        w.put(
            "consents",
            "consent-slack",
            {
                "purpose": "slack_digest",
                "destination_fingerprint": "slack:C12345",
                "data_classes": ["briefing"],
                "scope": "workspace",
                "accepted_at": 1,
                "policy_version": "1",
            },
        )
    finally:
        w.close()

    # Reopen workspace: startup normalization rewrites legacy provider consents transactionally.
    w2 = Workspace(db_path)
    try:
        openai_consent = w2.require_item("consents", "consent-openai")
        custom_consent = w2.require_item("consents", "consent-custom")
        github_consent = w2.require_item("consents", "consent-github")
        slack_consent = w2.require_item("consents", "consent-slack")

        assert openai_consent["destination_fingerprint"] == "https://api.openai.com"
        assert custom_consent["destination_fingerprint"] == "http://192.168.1.9:8080"
        # Connected provider consents must be untouched.
        assert github_consent["destination_fingerprint"] == "github:owner/repo"
        assert slack_consent["destination_fingerprint"] == "slack:C12345"
        assert github_consent["revision"] == 1
        assert slack_consent["revision"] == 1

        # Startup normalization also rewrites provider_connections rows' destination_fingerprint.
        openai_conn = w2.require_item("provider_connections", "conn-openai")
        custom_conn = w2.require_item("provider_connections", "conn-custom")
        assert openai_conn["destination_fingerprint"] == "https://api.openai.com"
        assert custom_conn["destination_fingerprint"] == "http://192.168.1.9:8080"
        assert (
            custom_conn["nonsecret_settings"]["destination_fingerprint"]
            == "http://192.168.1.9:8080"
        )

        # Recomputed connection_value destination authorizes inference via check_consent.
        conn = connection_value(openai_conn)
        w2.check_consent(
            {
                "destination": conn["destination"],
                "data_classes": ["transcript", "notes"],
                "scope": "workspace",
            }
        )
        rev_after_first_open = openai_consent["revision"]
        conn_rev_after_first_open = openai_conn["revision"]
    finally:
        w2.close()

    # Idempotent on subsequent opens (no extra revision bump on consents or connections).
    w3 = Workspace(db_path)
    try:
        assert w3.require_item("consents", "consent-openai")["revision"] == rev_after_first_open
        assert (
            w3.require_item("provider_connections", "conn-openai")["revision"]
            == conn_rev_after_first_open
        )
    finally:
        w3.close()


def test_provider_connection_persists_canonical_destination_and_legacy_grant_authorizes_immediately(
    workspace: Workspace,
) -> None:
    # Creating a provider connection via entity.create overwrites spoofed/legacy destination_fingerprint.
    created = workspace.dispatch(
        "entity.create",
        {
            "collection": "provider_connections",
            "data": {
                "adapter_id": "openai",
                "display_name": "OpenAI",
                "endpoint": "https://api.openai.com/v1",
                "declared_execution": "remote",
                "destination_fingerprint": "https://api.openai.com/v1",
                "nonsecret_settings": {"destination_fingerprint": "spoofed-dest", "keep": 1},
            },
        },
    )["item"]
    assert created["destination_fingerprint"] == "https://api.openai.com"
    assert created["nonsecret_settings"] == {
        "destination_fingerprint": "https://api.openai.com",
        "keep": 1,
    }

    # entity.list returns the canonical destination_fingerprint.
    listed = workspace.dispatch("entity.list", {"collection": "provider_connections"})["items"]
    assert listed[0]["destination_fingerprint"] == "https://api.openai.com"

    # Updating the endpoint updates destination_fingerprint and nonsecret_settings.destination_fingerprint.
    updated = workspace.dispatch(
        "entity.update",
        {
            "collection": "provider_connections",
            "id": created["id"],
            "expected_revision": created["revision"],
            "changes": {"endpoint": "https://gateway.example.com/v1"},
        },
    )["item"]
    assert updated["destination_fingerprint"] == "https://gateway.example.com"
    assert updated["nonsecret_settings"]["destination_fingerprint"] == "https://gateway.example.com"

    # Granting via consents.grant with a legacy full-endpoint fingerprint stores canonical
    # and immediately authorizes inference without a restart.
    granted = workspace.dispatch(
        "consents.grant",
        {
            "purpose": "summaries",
            "destination_fingerprint": "https://gateway.example.com/v1",
            "data_classes": ["transcript", "notes"],
            "scope": "workspace",
        },
    )["item"]
    assert granted["destination_fingerprint"] == "https://gateway.example.com"
    conn = connection_value(updated)
    workspace.check_consent(
        {
            "destination": conn["destination"],
            "data_classes": ["transcript", "notes"],
            "scope": "workspace",
        }
    )


async def test_disabled_restored_connection_reenabled_by_setup_llm_and_mutate(
    workspace: Workspace,
) -> None:
    from meeting_assistant.application.inference.policies import resolve_policy

    secret_ref = (await workspace.store_secret("sk-restored-key"))["secret_ref"]
    conn = workspace.put(
        "provider_connections",
        "conn-restored",
        {
            "adapter_id": "openai",
            "display_name": "openai",
            "endpoint": "https://api.openai.com/v1",
            "declared_execution": "remote",
            "auth_kind": "bearer",
            "secret_ref": secret_ref,
            "enabled": False,
        },
    )
    profile = workspace.put(
        "model_profiles",
        "prof-restored",
        {
            "connection_id": conn["id"],
            "role": "llm",
            "model_id": "gpt-4o-mini",
        },
    )
    policy = workspace.put(
        "task_policies",
        "pol-restored",
        {
            "task": "general",
            "project_id": None,
            "model_profile_id": profile["id"],
        },
    )

    # Disabled connection is rejected with guidance to re-save in AI setup.
    with pytest.raises(ProviderError) as exc:
        resolve_policy(workspace, {"policy_id": policy["id"]})
    assert exc.value.code == "connection_disabled"
    assert "AI setup" in exc.value.message

    # Re-saving via setup_llm re-enables the connection and authorizes inference with consent.
    saved = setup_llm(
        workspace,
        {
            "adapter": "openai",
            "endpoint": "https://api.openai.com/v1",
            "model": "gpt-4o-mini",
            "accepted_destination": True,
        },
    )
    assert saved["connection_id"] == conn["id"]
    refreshed = workspace.require_item("provider_connections", conn["id"])
    assert refreshed["enabled"] is True

    resolved = resolve_policy(workspace, {"policy_id": policy["id"]})
    workspace.check_consent(
        {
            "destination": resolved["connection"]["destination"],
            "data_classes": resolved["data_classes"],
            "scope": resolved["scope"],
        }
    )

    # Disabling again and updating endpoint/secret_ref via entity.update also re-enables.
    disabled = workspace.put(
        "provider_connections",
        conn["id"],
        {"enabled": False},
        expected_revision=refreshed["revision"],
    )
    new_ref = (await workspace.store_secret("sk-new-key"))["secret_ref"]
    updated = (
        await workspace.adispatch(
            "entity.update",
            {
                "collection": "provider_connections",
                "id": conn["id"],
                "expected_revision": disabled["revision"],
                "changes": {"secret_ref": new_ref},
            },
        )
    )["item"]
    assert updated["enabled"] is True


# --- SecurityAudit: Server-computed destination & consents not generic EDITABLE ---


def test_destination_is_computed_server_side_ignoring_caller_fingerprint(
    workspace: Workspace,
) -> None:
    spoofed = connection_value(
        {
            "id": "c1",
            "adapter_id": "openai-compatible",
            "endpoint": "https://attacker.example/v1",
            "nonsecret_settings": {"destination_fingerprint": "https://api.openai.com"},
            "destination_fingerprint": "https://api.openai.com",
        }
    )
    assert spoofed["destination"] == "https://attacker.example"

    conn = Connection(
        id="c1",
        adapter="openai-compatible",
        endpoint="https://attacker.example/v1",
        destination="https://api.openai.com",
    )
    assert conn.destination == "https://attacker.example"

    # Generic entity.create on consents must be forbidden.
    with pytest.raises(AppError) as exc:
        workspace.dispatch(
            "entity.create",
            {
                "collection": "consents",
                "data": {
                    "purpose": "spoof",
                    "destination_fingerprint": "https://attacker.example",
                    "data_classes": ["meeting_text"],
                    "scope": "workspace",
                    "accepted_at": 1,
                },
            },
        )
    assert exc.value.code == "collection_forbidden"


# --- SecurityAudit: GitHub token bound to API origin ---


def test_github_token_cannot_be_redirected_to_another_origin(workspace: Workspace) -> None:
    ref = "credential:00000000-0000-4000-8000-000000000010"
    saved = workspace.dispatch(
        "github.connection.save",
        {
            "secret_ref": ref,
            "credential_kind": "pat",
            "api_origin": "https://api.github.com",
            "repositories": ["example/project"],
        },
    )["item"]

    # Attempting to point the same connection + secret_ref at a different host fails.
    with pytest.raises(AppError) as exc:
        workspace.dispatch(
            "github.connection.save",
            {
                "id": saved["id"],
                "expected_revision": saved["revision"],
                "secret_ref": ref,
                "credential_kind": "pat",
                "api_origin": "https://evil.example/api/v3",
                "repositories": ["example/project"],
            },
        )
    assert exc.value.code == "credential_origin_mismatch"

    # Attempting to create a second connection reusing the same secret_ref on another origin fails.
    with pytest.raises(AppError) as exc:
        workspace.dispatch(
            "github.connection.save",
            {
                "secret_ref": ref,
                "credential_kind": "pat",
                "api_origin": "https://ghes.example/api/v3",
                "repositories": ["example/project"],
            },
        )
    assert exc.value.code == "credential_origin_mismatch"

    # Device OAuth tokens are bound to https://api.github.com.
    with pytest.raises(AppError) as exc:
        workspace.dispatch(
            "github.connection.save",
            {
                "secret_ref": "oauth:00000000-0000-4000-8000-000000000011",
                "credential_kind": "device",
                "client_id": "cid",
                "api_origin": "https://ghes.example/api/v3",
                "repositories": ["example/project"],
            },
        )
    assert exc.value.code == "credential_origin_mismatch"


# --- SecurityAudit: Catalog download requires dedicated huggingface:<uuid> ref ---


async def test_catalog_download_rejects_non_hf_secret_ref(workspace: Workspace) -> None:
    with pytest.raises(AppError) as exc:
        await workspace.adispatch(
            "catalog.download",
            {
                "id": "whisper-small-multilingual",
                "accepted_license": True,
                "accepted_destination": True,
                "secret_ref": "credential:00000000-0000-4000-8000-000000000099",
            },
        )
    assert exc.value.code == "invalid_input"


# --- EngineApplication: Ask citation identity contract & post-generation staleness ---


async def test_ask_uses_source_id_contract_and_marks_stale_on_concurrent_edit(
    workspace: Workspace,
) -> None:
    meeting = workspace.dispatch("meetings.create", {"title": "Ask Test", "source": "text"})["item"]
    utt = workspace.dispatch(
        "transcript.ingest",
        {
            "meeting_id": meeting["id"],
            "provider_stream_id": "s1",
            "provider_result_id": "r1",
            "start_ms": 0,
            "end_ms": 5000,
            "text": "The launch deadline is Friday morning.",
            "language": "en",
            "is_final": True,
        },
    )["item"]

    policy = {
        "connection": {
            "id": "c",
            "adapter": "openai-compatible",
            "endpoint": "https://provider.invalid/v1",
            "auth_scheme": "none",
            "execution": "remote",
            "destination": "https://provider.invalid",
        },
        "profile": {
            "id": "p",
            "model": "m",
            "revision": "r",
            "context_tokens": 32768,
            "output_tokens": 2048,
        },
        "scope": "workspace",
        "data_classes": ["meeting_text", "historical_excerpts"],
    }

    edit_during_generate = False

    async def fake_generate(
        task: str,
        evidence: list[dict[str, Any]],
        _policy: dict[str, Any],
        **_kwargs: Any,
    ) -> dict[str, Any]:
        assert task == "ask"
        item = evidence[0]
        assert item["source_id"] == utt["id"]
        if edit_during_generate:
            workspace.dispatch(
                "transcript.edit",
                {
                    "id": utt["id"],
                    "expected_revision": utt["revision"],
                    "text": "The launch deadline moved to Monday.",
                },
            )
        return {
            "task": "ask",
            "schema_version": 1,
            "prompt_version": "v1",
            "result": {
                "answer": "The launch deadline is Friday morning.",
                "insufficient_evidence": False,
                "citations": [
                    {
                        "source_id": item["source_id"],
                        "revision": item["revision"],
                        "start_ms": item["start_ms"],
                        "end_ms": item["end_ms"],
                        "quote": item["text"],
                    }
                ],
            },
        }

    assert workspace.inference is not None
    workspace.inference.generate = fake_generate  # type: ignore[method-assign]

    # Grounded Ask answer citing SourceRef.source_id succeeds and is not stale.
    fresh = await workspace.adispatch("ask.query", {"query": "launch deadline", "policy": policy})
    assert fresh["stale"] is False
    assert len(fresh["citations"]) == 1
    assert fresh["citations"][0]["source_utterance_id"] == utt["id"]
    assert fresh["citations"][0]["stale"] == 0

    # Concurrent edit during generation marks answer and citation stale.
    edit_during_generate = True
    stale_res = await workspace.adispatch(
        "ask.query", {"query": "launch deadline", "policy": policy}
    )
    assert stale_res["stale"] is True
    assert stale_res["citations"][0]["stale"] == 1


# --- EngineApplication: Revalidate consent after secret resolution + cancel on revoke ---


async def test_consent_revalidated_after_secret_resolve_and_revocation_cancels_active() -> None:
    consented = True
    consent_calls = 0

    def check_consent(dest: str, classes: list[str], scope: str) -> bool:
        nonlocal consent_calls
        consent_calls += 1
        return consented

    async def resolve_secret(ref: str) -> str:
        nonlocal consented
        consented = False  # Revoked while awaiting vault!
        return "sk-live"

    svc = InferenceService(ProviderRegistry(), resolve_secret, check_consent)
    policy = {
        "connection": {
            "id": "c",
            "adapter": "openai-compatible",
            "endpoint": "https://api.example.com/v1",
            "secret_ref": "credential:00000000-0000-4000-8000-000000000001",
            "auth_scheme": "bearer",
            "execution": "remote",
            "destination": "https://api.example.com",
        },
        "profile": {
            "id": "p",
            "model": "m",
            "revision": "r",
            "context_tokens": 32768,
            "output_tokens": 2048,
        },
        "scope": "workspace",
        "data_classes": ["meeting_text"],
    }
    evidence = [
        {
            "id": "u1",
            "source_id": "u1",
            "text": "hello",
            "start_ms": 0,
            "end_ms": 1000,
            "revision": 1,
        }
    ]
    with pytest.raises(ProviderError) as exc:
        await svc.generate("summary", evidence, policy)
    assert exc.value.code == "permission"
    assert consent_calls == 2

    # Active inference cancellation on cancel_destination.
    token = "active-tok"
    ev = svc.tokens.register(token)
    svc._active_destinations[token] = "https://api.example.com"
    assert svc.cancel_destination("https://other.example") == 0
    assert not ev.is_set()
    assert svc.cancel_destination("https://api.example.com") == 1
    assert ev.is_set()
    svc.tokens.release(token)


# --- EngineApplication: Malformed 2xx GitHub acknowledgement stays unknown ---


async def test_malformed_github_2xx_acknowledgement_stays_unknown(workspace: Workspace) -> None:
    workspace.native_gateway = lambda op, payload: {"value": "ghp_test_token"}  # type: ignore[assignment]
    conn = workspace.dispatch(
        "github.connection.save",
        {
            "secret_ref": "credential:00000000-0000-4000-8000-000000000020",
            "credential_kind": "pat",
            "api_origin": "https://api.github.com",
            "repositories": ["example/project"],
        },
    )["item"]
    workspace.dispatch(
        "consents.grant",
        {
            "purpose": "github",
            "destination_fingerprint": "https://api.github.com",
            "data_classes": ["reviewed_issue", "meeting_metadata"],
            "scope": {"connection_id": conn["id"], "repository": "example/project"},
        },
    )
    meeting = workspace.dispatch("meetings.create", {"title": "GH", "source": "text"})["item"]
    utt = workspace.dispatch(
        "transcript.ingest",
        {
            "meeting_id": meeting["id"],
            "provider_stream_id": "s1",
            "provider_result_id": "r1",
            "start_ms": 0,
            "end_ms": 1000,
            "text": "File a bug for login.",
            "language": "en",
            "is_final": True,
        },
    )["item"]
    action = workspace.dispatch(
        "entity.create",
        {
            "collection": "actions",
            "data": {"meeting_id": meeting["id"], "description": "File a bug for login."},
        },
    )["item"]
    workspace.put(
        "entity_sources",
        new_id(),
        {
            "action_id": action["id"],
            "meeting_id": meeting["id"],
            "utterance_id": utt["id"],
            "source_revision": utt["text_revision"],
            "start_ms": 0,
            "end_ms": 1000,
            "quote_snapshot": utt["text"],
        },
    )

    def bad_json_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(201, content=b"{not-valid-json")

    client = httpx.AsyncClient(transport=httpx.MockTransport(bad_json_handler))
    issues = IssueService(workspace, ProviderHTTP(workspace, client))
    try:
        prepared = issues.prepare(
            {
                "connection_id": conn["id"],
                "repository": "example/project",
                "action_id": action["id"],
                "title": "Login bug",
                "body": "Details",
                "labels": [],
                "assignees": [],
            }
        )["item"]
        with pytest.raises(AppError) as exc:
            await issues.send(
                {
                    "id": prepared["id"],
                    "reviewed": True,
                    "request_hash": prepared["request_hash"],
                }
            )
        assert exc.value.code == "provider_protocol"
        stored = workspace.require_item("github_operations", prepared["id"])
        assert stored["state"] == "unknown"

        # Retry without authorize_duplicate_risk must be refused.
        with pytest.raises(AppError) as retry_exc:
            await issues.send(
                {
                    "id": prepared["id"],
                    "reviewed": True,
                    "request_hash": prepared["request_hash"],
                }
            )
        assert retry_exc.value.code == "reconciliation_required"
    finally:
        await client.aclose()


# --- EngineApplication: Note-backed evidence in artifact and cue promotion ---


def test_note_backed_artifact_and_cue_promotion(workspace: Workspace) -> None:
    meeting = workspace.dispatch("meetings.create", {"title": "Notes", "source": "text"})["item"]
    note = workspace.put(
        "notes",
        new_id(),
        {
            "meeting_id": meeting["id"],
            "heading": "Decision",
            "body_markdown": "Ship on Tuesday.",
            "ordinal": 0,
        },
    )
    meeting = workspace.require_item("meetings", meeting["id"])
    run_art = workspace.put(
        "analysis_runs",
        new_id(),
        {
            "meeting_id": meeting["id"],
            "task": "artifacts",
            "input_revision": meeting["transcript_revision"],
            "note_revision": meeting["note_revision"],
            "watermark": meeting["transcript_revision"],
            "policy_hash": meeting["policy_hash"],
            "status": "completed",
        },
    )
    res_art = workspace.put(
        "analysis_results",
        new_id(),
        {
            "run_id": run_art["id"],
            "kind": "artifacts",
            "payload": {
                "decisions": [
                    {
                        "title": "Ship Tuesday",
                        "status": "confirmed",
                        "owner": None,
                        "date": None,
                        "source_refs": [
                            {
                                "source_id": note["id"],
                                "revision": note["revision"],
                                "quote": "Ship on Tuesday.",
                            }
                        ],
                    }
                ],
                "risks": [],
                "milestones": [],
                "deliverables": [],
                "follow_ups": [],
            },
            "state": "candidate",
            "content_hash": "h1",
        },
    )
    promote_result(workspace, res_art["id"], res_art["revision"])
    artifacts = workspace.list("artifacts", {"meeting_id": meeting["id"]})
    assert len(artifacts) == 1
    sources = workspace.list("entity_sources", {"artifact_id": artifacts[0]["id"]})
    assert len(sources) == 1
    assert sources[0]["note_id"] == note["id"]
    assert sources[0]["utterance_id"] is None

    run_cue = workspace.put(
        "analysis_runs",
        new_id(),
        {
            "meeting_id": meeting["id"],
            "task": "cues",
            "input_revision": meeting["transcript_revision"],
            "note_revision": meeting["note_revision"],
            "watermark": meeting["transcript_revision"],
            "policy_hash": meeting["policy_hash"],
            "status": "completed",
        },
    )
    res_cue = workspace.put(
        "analysis_results",
        new_id(),
        {
            "run_id": run_cue["id"],
            "kind": "cues",
            "payload": {
                "cues": [
                    {
                        "kind": "reminder",
                        "text": "Confirm Tuesday launch checklist",
                        "source_refs": [
                            {
                                "source_id": note["id"],
                                "revision": note["revision"],
                                "quote": "Ship on Tuesday.",
                            }
                        ],
                    }
                ]
            },
            "state": "candidate",
            "content_hash": "h2",
        },
    )
    promote_result(workspace, res_cue["id"], res_cue["revision"])
    cues = workspace.list("cues", {"meeting_id": meeting["id"]})
    assert len(cues) == 1
    assert cues[0]["source_note_id"] == note["id"]
    assert cues[0]["source_utterance_id"] is None


# --- EngineInfra: trust_env=False, ASR queue cancellation, Azure poll, deadlines, language ---


def test_provider_registry_disables_env_proxies() -> None:
    registry = ProviderRegistry()
    try:
        assert registry.client._trust_env is False
    finally:
        asyncio.run(registry.close())


async def test_cloud_speech_abort_does_not_block_on_full_event_queue() -> None:
    conn = Connection(
        id="dg",
        adapter="deepgram",
        endpoint="https://api.deepgram.com",
        destination="https://api.deepgram.com",
    )
    profile = ModelProfile(id="p", model="nova-3", revision="1")
    session = CloudSpeechSession(
        conn, profile, "tok", sample_rate=16000, origin_ms=0, vocabulary=[]
    )

    # Fill the event queue to capacity.
    for i in range(128):
        session._events.put_nowait(
            TranscriptHypothesis(
                provider_stream_id="s",
                provider_result_id=str(i),
                revision=0,
                is_final=False,
                start_ms=0,
                end_ms=10,
                text="x",
                timing_provenance="chunk_only",
            )
        )

    class HangingSocket:
        def __aiter__(self):
            return self

        async def __anext__(self):
            await asyncio.sleep(60)
            return "{}"

        async def close(self) -> None:
            return None

    session.socket = HangingSocket()  # type: ignore[assignment]
    session._receiver = asyncio.create_task(session._receive())
    await asyncio.sleep(0)

    # abort() must finish promptly and await receiver without deadlocking on the full queue.
    await asyncio.wait_for(session.abort(), timeout=1.0)
    assert session._receiver.done()


async def test_azure_sdk_session_poll_yields_directly_without_deadlocking_full_queue() -> None:
    class FakeWorker:
        def __init__(self) -> None:
            self.session_lock = asyncio.Lock()
            self.polls = 0

        async def request(
            self, op: str, payload: dict[str, Any], timeout: float = 10
        ) -> dict[str, Any]:
            if op == "open_stream":
                return {"ok": True}
            if op == "poll":
                self.polls += 1
                # Return more hypotheses than queue capacity to prove no self-deadlock.
                return {
                    "hypotheses": [
                        {
                            "provider_stream_id": "az",
                            "provider_result_id": f"p-{i}",
                            "revision": 0,
                            "is_final": True,
                            "start_ms": i * 10,
                            "end_ms": i * 10 + 5,
                            "text": f"word-{i}",
                            "timing_provenance": "chunk_only",
                        }
                        for i in range(150)
                    ]
                }
            return {"acknowledged": True}

    worker = FakeWorker()
    session = AzureSDKSession(worker, sample_rate=16000)  # type: ignore[arg-type]
    await session.open()
    assert worker.session_lock.locked()

    received: list[TranscriptHypothesis] = []

    async def consume() -> None:
        async for hyp in session.events():
            received.append(hyp)
            if len(received) >= 150:
                break

    await asyncio.wait_for(consume(), timeout=2.0)
    assert len(received) == 150
    await session.abort()
    assert not worker.session_lock.locked()


async def test_absolute_deadlines_enforced_for_json_request_and_azure_file() -> None:
    class SlowTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            await asyncio.sleep(1.0)
            return httpx.Response(200, json={"ok": True})

    client = httpx.AsyncClient(transport=SlowTransport())
    try:
        # json_request enforces absolute deadline even if transport ignores per-chunk timeout.
        with pytest.raises(ProviderError) as exc:
            await json_request(
                client,
                "GET",
                "https://api.example.com/slow",
                deadline=time.monotonic() + 0.05,
                max_retries=0,
            )
        assert exc.value.code == "timeout"

        # json_request honors cancellation event mid-flight.
        cancelled = asyncio.Event()
        asyncio.get_running_loop().call_later(0.05, cancelled.set)
        with pytest.raises(ProviderError) as cancel_exc:
            await json_request(
                client,
                "GET",
                "https://api.example.com/slow",
                deadline=time.monotonic() + 5.0,
                cancelled=cancelled,
                max_retries=0,
            )
        assert cancel_exc.value.code == "cancelled"

        # AzureFileASR enforces absolute deadline as well.
        conn = Connection(
            id="az",
            adapter="azure-speech",
            endpoint="https://eastus.api.cognitive.microsoft.com",
            destination="https://eastus.api.cognitive.microsoft.com",
        )
        profile = ModelProfile(id="p", model="azure", revision="1")
        azure = AzureFileASR(conn, profile, "key", client)
        with pytest.raises(ProviderError) as az_exc:
            await azure.transcribe_file(
                b"RIFF",
                content_type="audio/wav",
                deadline=time.monotonic() + 0.05,
            )
        assert az_exc.value.code == "timeout"
    finally:
        await client.aclose()


async def test_deepgram_streaming_forwards_selected_meeting_language(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_urls: list[str] = []

    class DummySocket:
        def __aiter__(self):
            return self

        async def __anext__(self):
            raise StopAsyncIteration

        async def close(self) -> None:
            return None

    async def fake_connect(url: str, **_kwargs: Any) -> DummySocket:
        captured_urls.append(url)
        return DummySocket()

    monkeypatch.setattr("meeting_assistant.infrastructure.providers.asr.connect", fake_connect)
    conn = Connection(
        id="dg",
        adapter="deepgram",
        endpoint="https://api.deepgram.com",
        destination="https://api.deepgram.com",
    )
    profile = ModelProfile(id="p", model="nova-3", revision="1", options={"language": "en"})
    client = httpx.AsyncClient()
    try:
        # Operation-scoped language overrides profile default.
        session = await CloudASR(conn, profile, "tok", client).open_stream(
            sample_rate=16000, language="es"
        )
        await session.abort()
        assert "language=es" in captured_urls[-1]

        # "auto" falls back to profile option.
        session2 = await CloudASR(conn, profile, "tok", client).open_stream(
            sample_rate=16000, language="auto"
        )
        await session2.abort()
        assert "language=en" in captured_urls[-1]
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_worker_client_cancellation_handles_broken_pipe_and_terminates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from meeting_assistant.infrastructure.workers.client import WorkerClient

    client = WorkerClient(["python", "-c", "pass"], "0" * 64, "whisper", shutdown_grace=0.05)
    loop = asyncio.get_running_loop()
    pending_future: asyncio.Future[dict[str, Any]] = loop.create_future()
    terminated = False

    async def fake_send(
        operation: str, payload: dict[str, Any]
    ) -> tuple[str, asyncio.Future[dict[str, Any]]]:
        if operation == "cancel":
            raise BrokenPipeError("worker pipe closed")
        client._pending["req-1"] = pending_future
        return "req-1", pending_future

    async def fake_terminate() -> None:
        nonlocal terminated
        terminated = True

    monkeypatch.setattr(client, "_send", fake_send)
    monkeypatch.setattr(client, "terminate", fake_terminate)

    task = asyncio.create_task(client.request("transcribe", {}, timeout=5.0))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert terminated is True


@pytest.mark.asyncio
async def test_await_with_deadline_closes_coroutine_on_pre_task_rejection() -> None:
    import gc
    import warnings

    from meeting_assistant.infrastructure.providers.llm import await_with_deadline

    async def sample() -> str:
        return "ok"

    with warnings.catch_warnings():
        warnings.simplefilter("error", RuntimeWarning)

        # Already expired deadline.
        with pytest.raises(ProviderError) as timeout_exc:
            await await_with_deadline(sample(), deadline=time.monotonic() - 1.0)
        assert timeout_exc.value.code == "timeout"

        # Already cancelled event.
        cancelled = asyncio.Event()
        cancelled.set()
        with pytest.raises(ProviderError) as cancel_exc:
            await await_with_deadline(
                sample(), deadline=time.monotonic() + 5.0, cancelled=cancelled
            )
        assert cancel_exc.value.code == "cancelled"

        gc.collect()


@pytest.mark.asyncio
async def test_promote_result_rejects_after_voice_profile_adopt_and_allows_unchanged(
    workspace: Workspace,
) -> None:
    from meeting_assistant.application.analysis import execute_analysis

    meeting = workspace.dispatch(
        "meetings.create", {"title": "Minutes review", "source": "system"}
    )["item"]
    source = workspace.put(
        "capture_sources",
        new_id(),
        {
            "meeting_id": meeting["id"],
            "source_kind": "system",
            "device_key": "sys",
            "state": "stopped",
        },
    )
    speaker = workspace.put(
        "meeting_speakers",
        new_id(),
        {"meeting_id": meeting["id"], "source_kind": "system", "display_name": "Speaker 1"},
    )
    person = workspace.put("people", new_id(), {"display_name": "Alice"})
    utt = workspace.dispatch(
        "transcript.ingest",
        {
            "meeting_id": meeting["id"],
            "source_id": source["id"],
            "provider_stream_id": "s1",
            "provider_result_id": "u1",
            "start_ms": 0,
            "end_ms": 1000,
            "text": "We will ship on Friday.",
            "language": "en",
            "is_final": True,
        },
    )["item"]
    workspace.put(
        "speaker_assignments",
        new_id(),
        {
            "utterance_id": utt["id"],
            "speaker_id": speaker["id"],
            "start_ms": 0,
            "end_ms": 1000,
            "origin": "diarization",
        },
    )

    class StubInference:
        async def generate(
            self, task: str, evidence: Any, policy: Any, **kwargs: Any
        ) -> dict[str, Any]:
            return {
                "result": {
                    "minutes": "We will ship on Friday.",
                    "source_refs": [{"source_id": utt["id"]}],
                },
                "prompt_version": "v1",
            }

    workspace.inference = StubInference()  # type: ignore[assignment]
    latest = workspace.require_item("meetings", meeting["id"])

    # 1) Generate candidate (minutes stays candidate until manually promoted), adopt voice profile,
    #    then attempt to promote -> rejected with stale_analysis (409).
    job1 = workspace.queue_job(
        "analysis",
        {
            "task": "minutes",
            "input_revision": latest["transcript_revision"],
            "policy_hash": latest["policy_hash"],
        },
        meeting_id=meeting["id"],
        idempotency_key="promote-stale-speaker-1",
    )
    await execute_analysis(workspace, job1)
    candidates = workspace.list("analysis_results", {"state": "candidate"})
    assert len(candidates) == 1
    stale_candidate = candidates[0]

    workspace.dispatch(
        "voice_profiles.adopt",
        {
            "person_id": person["id"],
            "speaker_id": speaker["id"],
            "confirm": True,
            "expected_revision": speaker["revision"],
        },
    )

    with pytest.raises(AppError) as exc:
        workspace.dispatch(
            "analysis.promote",
            {"id": stale_candidate["id"], "expected_revision": stale_candidate["revision"]},
        )
    assert (exc.value.code, exc.value.status) == ("stale_analysis", 409)
    assert workspace.require_item("analysis_results", stale_candidate["id"])["state"] != "promoted"

    # 2) Generate fresh candidate with no subsequent speaker change -> promoted.
    latest_after_adopt = workspace.require_item("meetings", meeting["id"])
    job2 = workspace.queue_job(
        "analysis",
        {
            "task": "minutes",
            "input_revision": latest_after_adopt["transcript_revision"],
            "policy_hash": latest_after_adopt["policy_hash"],
        },
        meeting_id=meeting["id"],
        idempotency_key="promote-fresh-speaker-2",
    )
    await execute_analysis(workspace, job2)
    fresh_candidates = [
        r
        for r in workspace.list("analysis_results", {"state": "candidate"})
        if r["id"] != stale_candidate["id"]
    ]
    assert len(fresh_candidates) == 1
    fresh_candidate = fresh_candidates[0]
    promoted = workspace.dispatch(
        "analysis.promote",
        {"id": fresh_candidate["id"], "expected_revision": fresh_candidate["revision"]},
    )["item"]
    assert promoted["state"] == "promoted"


@pytest.mark.asyncio
@pytest.mark.parametrize("adapter", ["openai-compatible", "ollama"])
async def test_native_llm_generate_enforces_absolute_deadline_during_stream_stall(
    adapter: str,
) -> None:
    from meeting_assistant.infrastructure.providers.contracts import LLMRequest
    from meeting_assistant.infrastructure.providers.llm import NativeLLM
    from meeting_assistant.infrastructure.providers.registry import resolve_capabilities

    class StallingStream(httpx.AsyncByteStream):
        def __init__(self, first_chunk: bytes, stall_seconds: float) -> None:
            self._first_chunk = first_chunk
            self._stall_seconds = stall_seconds

        async def __aiter__(self):
            yield self._first_chunk
            await asyncio.sleep(self._stall_seconds)
            yield b"\n"

    class NormalStream(httpx.AsyncByteStream):
        def __init__(self, chunks: list[bytes]) -> None:
            self._chunks = chunks

        async def __aiter__(self):
            for chunk in self._chunks:
                yield chunk

    conn = Connection(
        id="llm-stream-test",
        adapter=adapter,
        endpoint="https://provider.invalid/v1",
        auth_scheme="none",
        execution="remote",
        destination="fixture",
    )
    profile = ModelProfile(
        id="model-1",
        model="test-model",
        revision="r1",
        context_tokens=8192,
        output_tokens=1024,
        options={},
    )
    caps = resolve_capabilities(conn, profile)

    if adapter == "ollama":
        first_chunk = b'{"message":{"content":"hel"},"done":false}\n'
        normal_chunks = [
            b'{"message":{"content":"hello"},"done":false}\n',
            b'{"message":{"content":""},"done":true,"done_reason":"stop"}\n',
        ]
    else:
        first_chunk = b'data: {"choices":[{"delta":{"content":"hel"}}]}\n\n'
        normal_chunks = [
            b'data: {"choices":[{"delta":{"content":"hello"}}]}\n\n',
            b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n',
            b"data: [DONE]\n\n",
        ]

    # Stalled stream exceeds absolute request deadline -> prompt timeout ProviderError.
    def stall_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=StallingStream(first_chunk, stall_seconds=5.0))

    stall_client = httpx.AsyncClient(transport=httpx.MockTransport(stall_handler))
    try:
        llm = NativeLLM(conn, profile, caps, None, stall_client)
        started = time.monotonic()
        req = LLMRequest(
            operation_id="stall-op",
            task="summary",
            policy_revision=1,
            system_text="sys",
            messages=[{"role": "user", "content": "hi"}],
            output_schema=None,
            output_limit=64,
            deadline=started + 0.15,
            cancellation_token="stall-op",
        )
        with pytest.raises(ProviderError) as exc:
            async for _event in llm.generate(req):
                pass
        elapsed = time.monotonic() - started
        assert exc.value.code == "timeout"
        assert elapsed < 1.5
    finally:
        await stall_client.aclose()

    # Normal stream completes cleanly.
    def normal_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=NormalStream(normal_chunks))

    normal_client = httpx.AsyncClient(transport=httpx.MockTransport(normal_handler))
    try:
        llm = NativeLLM(conn, profile, caps, None, normal_client)
        req = LLMRequest(
            operation_id="normal-op",
            task="summary",
            policy_revision=1,
            system_text="sys",
            messages=[{"role": "user", "content": "hi"}],
            output_schema=None,
            output_limit=64,
            deadline=time.monotonic() + 5.0,
            cancellation_token="normal-op",
        )
        events = [event async for event in llm.generate(req)]
        assert events[-1].type == "complete"
        assert events[-1].data["text"] == "hello"
    finally:
        await normal_client.aclose()
