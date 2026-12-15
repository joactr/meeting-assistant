from __future__ import annotations

import base64
import io
import json
import stat
import sys
import zipfile
from collections.abc import Generator
from pathlib import Path
from typing import Any

import pytest
from meeting_assistant.application.import_export import backup
from meeting_assistant.domain.errors import AppError
from meeting_assistant.workspace import Workspace


class FakeNativeVault:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.fail_store_values: set[str] = set()
        self.corrupt_resolve_values: set[str] = set()
        self.fail_all_store = False

    async def request(self, operation: str, payload: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((operation, dict(payload)))
        ref = str(payload.get("secret_ref", ""))
        if operation == "vault.store":
            val = str(payload["value"])
            if self.fail_all_store or val in self.fail_store_values:
                raise AppError("vault_error", "Simulated OS vault store error", status=503)
            self.values[ref] = val
            return {"stored": True}
        if operation == "vault.resolve":
            if ref not in self.values:
                raise AppError("vault_error", "secret not found", status=503)
            val = self.values[ref]
            if val in self.corrupt_resolve_values:
                return {"value": "corrupted-value"}
            return {"value": val}
        if operation == "vault.delete":
            self.values.pop(ref, None)
            return {"deleted": True}
        raise AssertionError(f"Unexpected native op: {operation}")


@pytest.fixture
def vault() -> FakeNativeVault:
    return FakeNativeVault()


@pytest.fixture
def workspace(tmp_path: Path, vault: FakeNativeVault) -> Generator[Workspace, None, None]:
    w = Workspace(tmp_path / "workspace" / "workspace.sqlite3", native_gateway=vault)
    try:
        yield w
    finally:
        w.close()


def _read_secrets(workspace: Workspace) -> dict[str, str]:
    path = workspace.root / "secrets.json"
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


async def _create_connection(
    workspace: Workspace,
    secret_ref: str,
    *,
    endpoint: str = "https://api.openai.com/v1",
) -> dict[str, Any]:
    result = await workspace.adispatch(
        "entity.create",
        {
            "collection": "provider_connections",
            "data": {
                "adapter_id": "openai",
                "display_name": "OpenAI",
                "endpoint": endpoint,
                "auth_kind": "bearer",
                "secret_ref": secret_ref,
                "declared_execution": "remote",
            },
        },
    )
    return result["item"]


async def _create_profile(
    workspace: Workspace, connection_id: str, model_id: str = "gpt-4o"
) -> dict[str, Any]:
    result = await workspace.adispatch(
        "entity.create",
        {
            "collection": "model_profiles",
            "data": {
                "connection_id": connection_id,
                "role": "llm",
                "model_id": model_id,
            },
        },
    )
    return result["item"]


@pytest.mark.asyncio
async def test_deleting_connection_and_last_profile_deletes_secret(
    workspace: Workspace, vault: FakeNativeVault
) -> None:
    stored1 = await workspace.adispatch("secrets.store", {"value": "sk-test-conn-delete"})
    ref1 = str(stored1["secret_ref"])
    conn1 = await _create_connection(workspace, ref1)
    assert ref1 in vault.values
    assert not (workspace.root / "secrets.json").exists()

    await workspace.adispatch(
        "entity.delete",
        {
            "collection": "provider_connections",
            "id": conn1["id"],
            "expected_revision": conn1["revision"],
        },
    )
    assert ref1 not in vault.values

    stored2 = await workspace.adispatch("secrets.store", {"value": "sk-test-profile-delete"})
    ref2 = str(stored2["secret_ref"])
    conn2 = await _create_connection(workspace, ref2)
    profile = await _create_profile(workspace, str(conn2["id"]))
    assert ref2 in vault.values

    await workspace.adispatch(
        "entity.delete",
        {
            "collection": "model_profiles",
            "id": profile["id"],
            "expected_revision": profile["revision"],
        },
    )
    assert ref2 not in vault.values
    updated_conn2 = workspace.get("provider_connections", str(conn2["id"]))
    assert updated_conn2 is not None
    assert updated_conn2.get("secret_ref") is None


@pytest.mark.asyncio
async def test_shared_secret_ref_kept_until_all_references_removed(
    workspace: Workspace, vault: FakeNativeVault
) -> None:
    stored = await workspace.adispatch("secrets.store", {"value": "sk-test-shared"})
    ref = str(stored["secret_ref"])
    conn_a = await _create_connection(workspace, ref, endpoint="https://api.openai.com/v1")
    conn_b = await _create_connection(workspace, ref, endpoint="https://api.openrouter.ai/v1")

    await workspace.adispatch(
        "entity.delete",
        {
            "collection": "provider_connections",
            "id": conn_a["id"],
            "expected_revision": conn_a["revision"],
        },
    )
    assert ref in vault.values

    await workspace.adispatch(
        "entity.delete",
        {
            "collection": "provider_connections",
            "id": conn_b["id"],
            "expected_revision": conn_b["revision"],
        },
    )
    assert ref not in vault.values


@pytest.mark.asyncio
async def test_replacing_connection_secret_deletes_old_secret(
    workspace: Workspace, vault: FakeNativeVault
) -> None:
    old_ref = str(
        (await workspace.adispatch("secrets.store", {"value": "sk-test-old"}))["secret_ref"]
    )
    new_ref = str(
        (await workspace.adispatch("secrets.store", {"value": "sk-test-new"}))["secret_ref"]
    )
    conn = await _create_connection(workspace, old_ref)

    await workspace.adispatch(
        "entity.update",
        {
            "collection": "provider_connections",
            "id": conn["id"],
            "expected_revision": conn["revision"],
            "changes": {"secret_ref": new_ref},
        },
    )
    assert old_ref not in vault.values
    assert vault.values[new_ref] == "sk-test-new"


@pytest.mark.asyncio
async def test_secrets_excluded_from_backup_archive(
    workspace: Workspace, vault: FakeNativeVault
) -> None:
    vault_secret = "sk-backup-vault-must-not-leak-12345"
    legacy_secret = "sk-backup-legacy-must-not-leak-67890"
    await workspace.adispatch("secrets.store", {"value": vault_secret})
    workspace._write_local_secrets(
        {"credential:00000000-0000-4000-8000-000000000099": legacy_secret}
    )
    assert (workspace.root / "secrets.json").is_file()

    archive_result = backup(workspace, {"plain_warning_accepted": True})
    archive_bytes = base64.b64decode(archive_result["content"])
    with zipfile.ZipFile(io.BytesIO(archive_bytes)) as zf:
        names = zf.namelist()
        assert not any("secrets.json" in name for name in names)
        manifest = json.loads(zf.read("manifest.json"))
        assert not any("secrets.json" in entry["path"] for entry in manifest["files"])
        for name in names:
            content = zf.read(name)
            assert vault_secret.encode("utf-8") not in content
            assert legacy_secret.encode("utf-8") not in content


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX mode bits are not enforced on Windows")
async def test_secrets_json_created_with_0600_mode_on_posix(workspace: Workspace) -> None:
    workspace._write_local_secrets(
        {"credential:00000000-0000-4000-8000-000000000077": "sk-posix-mode-test"}
    )
    secrets_path = workspace.root / "secrets.json"
    mode = stat.S_IMODE(secrets_path.stat().st_mode)
    assert mode == 0o600


@pytest.mark.asyncio
async def test_new_secret_stored_in_vault_and_round_trip_verified(
    workspace: Workspace, vault: FakeNativeVault
) -> None:
    result = await workspace.adispatch("secrets.store", {"value": "  sk-vault-roundtrip  "})
    ref = str(result["secret_ref"])
    assert ref.startswith("credential:")
    assert vault.values[ref] == "sk-vault-roundtrip"
    assert not (workspace.root / "secrets.json").exists()
    assert [op for op, _ in vault.calls] == ["vault.store", "vault.resolve"]
    assert await workspace.resolve_secret(ref) == "sk-vault-roundtrip"


@pytest.mark.asyncio
async def test_vault_unavailable_or_verification_failure_writes_no_plaintext(
    tmp_path: Path,
) -> None:
    # 1. No native gateway -> vault_unavailable, no secrets.json created.
    headless = Workspace(tmp_path / "headless" / "workspace.sqlite3")
    try:
        with pytest.raises(AppError) as exc:
            await headless.adispatch("secrets.store", {"value": "sk-no-native"})
        assert exc.value.code == "vault_unavailable"
        assert not (headless.root / "secrets.json").exists()
    finally:
        headless.close()

    # 2. Native store fails -> vault_unavailable, no secrets.json created.
    failing_vault = FakeNativeVault()
    failing_vault.fail_all_store = True
    w_fail = Workspace(tmp_path / "fail" / "workspace.sqlite3", native_gateway=failing_vault)
    try:
        with pytest.raises(AppError) as exc:
            await w_fail.adispatch("secrets.store", {"value": "sk-store-fails"})
        assert exc.value.code == "vault_unavailable"
        assert not (w_fail.root / "secrets.json").exists()
        assert failing_vault.values == {}
    finally:
        w_fail.close()

    # 3. Round-trip verification mismatch -> vault_unavailable, vault entry cleaned up, no plaintext.
    corrupt_vault = FakeNativeVault()
    corrupt_vault.corrupt_resolve_values.add("sk-corrupt-verify")
    w_corrupt = Workspace(tmp_path / "corrupt" / "workspace.sqlite3", native_gateway=corrupt_vault)
    try:
        with pytest.raises(AppError) as exc:
            await w_corrupt.adispatch("secrets.store", {"value": "sk-corrupt-verify"})
        assert exc.value.code == "vault_unavailable"
        assert not (w_corrupt.root / "secrets.json").exists()
        assert corrupt_vault.values == {}
    finally:
        w_corrupt.close()


@pytest.mark.asyncio
async def test_legacy_secrets_json_migrates_atomically_and_removes_file(tmp_path: Path) -> None:
    db_path = tmp_path / "migrate" / "workspace.sqlite3"
    legacy_ref_1 = "credential:11111111-1111-4111-8111-111111111111"
    legacy_ref_2 = "credential:22222222-2222-4222-8222-222222222222"

    # Seed a legacy workspace with secrets.json and references across collections.
    w_seed = Workspace(db_path)
    try:
        w_seed._write_local_secrets(
            {
                legacy_ref_1: "sk-legacy-provider-key",
                legacy_ref_2: "https://hooks.slack.com/services/legacy",
            }
        )
        conn = await _create_connection(w_seed, legacy_ref_1)
        delivery = w_seed.put(
            "delivery_settings",
            "del-1",
            {
                "transport": "slack",
                "destination": "#general",
                "secret_ref": legacy_ref_2,
                "enabled": True,
            },
        )
        # Legacy refs resolve without native gateway (headless/dev mode).
        assert await w_seed.resolve_secret(legacy_ref_1) == "sk-legacy-provider-key"
        assert (
            await w_seed.resolve_secret(legacy_ref_2) == "https://hooks.slack.com/services/legacy"
        )
    finally:
        w_seed.close()

    # Re-open with native vault -> start() migrates entries, rewrites refs, deletes secrets.json.
    vault = FakeNativeVault()
    w_live = Workspace(db_path, native_gateway=vault)
    await w_live.start()
    try:
        assert not (w_live.root / "secrets.json").exists()
        updated_conn = w_live.require_item("provider_connections", conn["id"])
        updated_delivery = w_live.require_item("delivery_settings", delivery["id"])
        new_ref_1 = str(updated_conn["secret_ref"])
        new_ref_2 = str(updated_delivery["secret_ref"])
        assert new_ref_1 != legacy_ref_1 and new_ref_1.startswith("credential:")
        assert new_ref_2 != legacy_ref_2 and new_ref_2.startswith("credential:")
        assert await w_live.resolve_secret(new_ref_1) == "sk-legacy-provider-key"
        assert await w_live.resolve_secret(new_ref_2) == "https://hooks.slack.com/services/legacy"
        # Idempotent on repeat call.
        second = await w_live.migrate_local_secrets()
        assert second == {"migrated": 0, "failed": 0, "remaining": 0}
        diag = (await w_live.adispatch("diagnostics.get", {}))["item"]
        assert diag["secrets_migration"] == {
            "pending_legacy_secrets": 0,
            "failed_count": 0,
            "attention_required": False,
        }
    finally:
        await w_live.stop()


@pytest.mark.asyncio
async def test_partial_migration_failure_keeps_failing_entry_records_attention_and_retries(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "partial" / "workspace.sqlite3"
    ok_ref = "credential:33333333-3333-4333-8333-333333333333"
    bad_ref = "credential:44444444-4444-4444-8444-444444444444"

    w_seed = Workspace(db_path)
    try:
        w_seed._write_local_secrets({ok_ref: "sk-good-key", bad_ref: "sk-flaky-key"})
        conn_ok = await _create_connection(w_seed, ok_ref, endpoint="https://api.openai.com/v1")
        conn_bad = await _create_connection(
            w_seed, bad_ref, endpoint="https://api.openrouter.ai/v1"
        )
    finally:
        w_seed.close()

    # First open: bad_ref fails to store -> ok_ref migrates, bad_ref stays in file and resolves.
    vault = FakeNativeVault()
    vault.fail_store_values.add("sk-flaky-key")
    w1 = Workspace(db_path, native_gateway=vault)
    await w1.start()
    try:
        remaining = _read_secrets(w1)
        assert ok_ref not in remaining
        assert remaining == {bad_ref: "sk-flaky-key"}
        migrated_ok = w1.require_item("provider_connections", conn_ok["id"])
        untouched_bad = w1.require_item("provider_connections", conn_bad["id"])
        assert migrated_ok["secret_ref"] != ok_ref
        assert untouched_bad["secret_ref"] == bad_ref
        # Both keys still resolve.
        assert await w1.resolve_secret(str(migrated_ok["secret_ref"])) == "sk-good-key"
        assert await w1.resolve_secret(bad_ref) == "sk-flaky-key"
        # Attention event and diagnostics recorded.
        diag = (await w1.adispatch("diagnostics.get", {}))["item"]
        assert diag["secrets_migration"] == {
            "pending_legacy_secrets": 1,
            "failed_count": 1,
            "attention_required": True,
        }
        events = w1.events()["items"]
        assert any(e["type"] == "secrets.migration_attention" for e in events)
    finally:
        await w1.stop()

    # Second open: vault accepts sk-flaky-key -> retries, finishes migration, deletes secrets.json.
    vault.fail_store_values.clear()
    w2 = Workspace(db_path, native_gateway=vault)
    await w2.start()
    try:
        assert not (w2.root / "secrets.json").exists()
        migrated_bad = w2.require_item("provider_connections", conn_bad["id"])
        assert migrated_bad["secret_ref"] != bad_ref
        assert await w2.resolve_secret(str(migrated_bad["secret_ref"])) == "sk-flaky-key"
        diag = (await w2.adispatch("diagnostics.get", {}))["item"]
        assert diag["secrets_migration"] == {
            "pending_legacy_secrets": 0,
            "failed_count": 0,
            "attention_required": False,
        }
    finally:
        await w2.stop()
