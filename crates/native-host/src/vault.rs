//! OS vault only. No plaintext fallback is possible through this broker.
use anyhow::{ensure, Result};
use rand::RngCore;
use std::sync::{Arc, RwLock};
use zeroize::Zeroizing;

const CHUNKED: &str = "\u{1}chunks:";
const CHUNKED_V2: &str = "\u{1}chunks:v2:";

trait KeyStore: Send + Sync {
    fn get(&self, key: &str) -> Result<Option<String>>;
    fn set(&self, key: &str, value: &str) -> Result<()>;
    fn delete(&self, key: &str) -> Result<()>;
}

struct KeyringStore {
    service: String,
}

impl KeyStore for KeyringStore {
    fn get(&self, key: &str) -> Result<Option<String>> {
        match keyring::Entry::new(&self.service, key)?.get_password() {
            Ok(value) => Ok(Some(value)),
            Err(keyring::Error::NoEntry) => Ok(None),
            Err(e) => Err(e.into()),
        }
    }
    fn set(&self, key: &str, value: &str) -> Result<()> {
        keyring::Entry::new(&self.service, key)?.set_password(value)?;
        Ok(())
    }
    fn delete(&self, key: &str) -> Result<()> {
        match keyring::Entry::new(&self.service, key)?.delete_credential() {
            Ok(()) | Err(keyring::Error::NoEntry) => Ok(()),
            Err(e) => Err(e.into()),
        }
    }
}

#[derive(Debug, PartialEq, Eq)]
enum Manifest {
    Inline,
    ChunkedV1 { count: usize },
    ChunkedV2 { generation: String, count: usize },
}

fn parse_manifest(head: &str) -> Result<Manifest> {
    if !head.starts_with(CHUNKED) {
        return Ok(Manifest::Inline);
    }
    if let Some(rest) = head.strip_prefix(CHUNKED_V2) {
        let (generation, count_str) = rest
            .split_once(':')
            .ok_or_else(|| anyhow::anyhow!("invalid v2 chunk manifest"))?;
        ensure!(
            !generation.is_empty() && generation.chars().all(|c| c.is_ascii_hexdigit()),
            "invalid chunk generation"
        );
        let count: usize = count_str.parse()?;
        ensure!(count > 0, "empty chunk manifest");
        return Ok(Manifest::ChunkedV2 {
            generation: generation.to_owned(),
            count,
        });
    }
    let count: usize = head[CHUNKED.len()..].parse()?;
    ensure!(count > 0, "empty chunk manifest");
    Ok(Manifest::ChunkedV1 { count })
}

fn fresh_generation(avoid: Option<&str>) -> String {
    loop {
        let mut bytes = [0u8; 8];
        rand::thread_rng().fill_bytes(&mut bytes);
        let candidate = hex::encode(bytes);
        if avoid != Some(candidate.as_str()) {
            return candidate;
        }
    }
}

fn chunk_key_v1(reference: &str, index: usize) -> String {
    format!("{reference}#{index}")
}

fn chunk_key_v2(reference: &str, generation: &str, index: usize) -> String {
    format!("{reference}#{generation}#{index}")
}

#[derive(Clone)]
pub struct Vault {
    store: Arc<dyn KeyStore>,
    lock: Arc<RwLock<()>>,
}

impl Vault {
    pub fn new(service: String) -> Self {
        Self::with_store(Arc::new(KeyringStore { service }))
    }

    fn with_store(store: Arc<dyn KeyStore>) -> Self {
        Self {
            store,
            lock: Arc::new(RwLock::new(())),
        }
    }

    fn validate_reference(reference: &str) -> Result<()> {
        let (prefix, id) = reference
            .split_once(':')
            .ok_or_else(|| anyhow::anyhow!("invalid opaque secret reference"))?;
        ensure!(
            ["credential", "oauth", "backup", "huggingface"].contains(&prefix)
                && reference.len() <= 64,
            "invalid opaque secret reference"
        );
        uuid::Uuid::parse_str(id)?;
        Ok(())
    }

    fn read_manifest(&self, reference: &str) -> Result<Option<Manifest>> {
        match self.store.get(reference)? {
            Some(head) => Ok(Some(parse_manifest(&Zeroizing::new(head))?)),
            None => Ok(None),
        }
    }

    fn delete_manifest_chunks(&self, reference: &str, manifest: &Manifest) -> Result<()> {
        match manifest {
            Manifest::Inline => Ok(()),
            Manifest::ChunkedV1 { count } => {
                let mut first_err: Option<anyhow::Error> = None;
                for index in 1..=*count {
                    if let Err(err) = self.store.delete(&chunk_key_v1(reference, index)) {
                        if first_err.is_none() {
                            first_err = Some(err);
                        }
                    }
                }
                match first_err {
                    Some(err) => Err(err),
                    None => Ok(()),
                }
            }
            Manifest::ChunkedV2 { generation, count } => {
                let mut first_err: Option<anyhow::Error> = None;
                for index in 1..=*count {
                    if let Err(err) = self
                        .store
                        .delete(&chunk_key_v2(reference, generation, index))
                    {
                        if first_err.is_none() {
                            first_err = Some(err);
                        }
                    }
                }
                match first_err {
                    Some(err) => Err(err),
                    None => Ok(()),
                }
            }
        }
    }

    /// Windows Credential Manager caps a value at 2560 bytes (1280 UTF-16 units); OAuth token
    /// responses are larger, so long values are split across generation-scoped chunk entries and
    /// the main entry holds the manifest. New chunks are written before switching the manifest,
    /// and the previous generation is removed only after the manifest update succeeds.
    pub fn store(&self, reference: &str, value: &str) -> Result<()> {
        Self::validate_reference(reference)?;
        ensure!(value.len() <= 256 * 1024, "secret too large");
        let _guard = self
            .lock
            .write()
            .map_err(|_| anyhow::anyhow!("vault lock poisoned"))?;
        let old = self.read_manifest(reference)?;
        let mut chunks = vec![Zeroizing::new(String::new())];
        let mut units = 0;
        for c in value.chars() {
            if units + c.len_utf16() > 1200 {
                chunks.push(Zeroizing::new(String::new()));
                units = 0;
            }
            units += c.len_utf16();
            chunks.last_mut().expect("one chunk").push(c);
        }
        if chunks.len() == 1 && !value.starts_with(CHUNKED) {
            self.store.set(reference, value)?;
        } else {
            let old_gen = match &old {
                Some(Manifest::ChunkedV2 { generation, .. }) => Some(generation.as_str()),
                _ => None,
            };
            let generation = fresh_generation(old_gen);
            let mut written = 0usize;
            for (index, chunk) in chunks.iter().enumerate() {
                let key = chunk_key_v2(reference, &generation, index + 1);
                if let Err(err) = self.store.set(&key, chunk) {
                    for cleanup in 1..=written {
                        let _ = self
                            .store
                            .delete(&chunk_key_v2(reference, &generation, cleanup));
                    }
                    return Err(err);
                }
                written = index + 1;
            }
            let manifest = format!("{CHUNKED_V2}{generation}:{}", chunks.len());
            if let Err(err) = self.store.set(reference, &manifest) {
                for cleanup in 1..=written {
                    let _ = self
                        .store
                        .delete(&chunk_key_v2(reference, &generation, cleanup));
                }
                return Err(err);
            }
        }
        if let Some(old_manifest) = old {
            let _ = self.delete_manifest_chunks(reference, &old_manifest);
        }
        Ok(())
    }

    pub fn resolve(&self, reference: &str) -> Result<Zeroizing<String>> {
        Self::validate_reference(reference)?;
        let _guard = self
            .lock
            .read()
            .map_err(|_| anyhow::anyhow!("vault lock poisoned"))?;
        let head = Zeroizing::new(
            self.store
                .get(reference)?
                .ok_or_else(|| anyhow::anyhow!("secret not found"))?,
        );
        match parse_manifest(&head)? {
            Manifest::Inline => Ok(head),
            Manifest::ChunkedV1 { count } => {
                let mut value = Zeroizing::new(String::new());
                for index in 1..=count {
                    let part = self
                        .store
                        .get(&chunk_key_v1(reference, index))?
                        .ok_or_else(|| anyhow::anyhow!("missing vault chunk"))?;
                    value.push_str(&Zeroizing::new(part));
                }
                Ok(value)
            }
            Manifest::ChunkedV2 { generation, count } => {
                let mut value = Zeroizing::new(String::new());
                for index in 1..=count {
                    let part = self
                        .store
                        .get(&chunk_key_v2(reference, &generation, index))?
                        .ok_or_else(|| anyhow::anyhow!("missing vault chunk"))?;
                    value.push_str(&Zeroizing::new(part));
                }
                Ok(value)
            }
        }
    }

    pub fn delete(&self, reference: &str) -> Result<()> {
        Self::validate_reference(reference)?;
        let _guard = self
            .lock
            .write()
            .map_err(|_| anyhow::anyhow!("vault lock poisoned"))?;
        let old = self.read_manifest(reference)?;
        // Delete chunks before removing the manifest so a failed chunk delete keeps the
        // manifest in place and a subsequent retry can still locate and clean up every chunk.
        if let Some(old_manifest) = old {
            self.delete_manifest_chunks(reference, &old_manifest)?;
        }
        self.store.delete(reference)?;
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use anyhow::bail;
    use std::collections::HashMap;
    use std::sync::Mutex;

    struct MemoryStore {
        data: Mutex<HashMap<String, String>>,
        fail_on_set_nth: Mutex<Option<usize>>,
        set_calls: Mutex<usize>,
        fail_on_delete_nth: Mutex<Option<usize>>,
        delete_calls: Mutex<usize>,
    }

    impl MemoryStore {
        fn new() -> Self {
            Self {
                data: Mutex::new(HashMap::new()),
                fail_on_set_nth: Mutex::new(None),
                set_calls: Mutex::new(0),
                fail_on_delete_nth: Mutex::new(None),
                delete_calls: Mutex::new(0),
            }
        }

        fn fail_after(&self, nth: usize) {
            *self.set_calls.lock().unwrap() = 0;
            *self.fail_on_set_nth.lock().unwrap() = Some(nth);
        }

        fn clear_failure(&self) {
            *self.fail_on_set_nth.lock().unwrap() = None;
        }

        fn fail_delete_after(&self, nth: usize) {
            *self.delete_calls.lock().unwrap() = 0;
            *self.fail_on_delete_nth.lock().unwrap() = Some(nth);
        }

        fn clear_delete_failure(&self) {
            *self.fail_on_delete_nth.lock().unwrap() = None;
        }

        fn key_count(&self) -> usize {
            self.data.lock().unwrap().len()
        }
    }

    impl KeyStore for MemoryStore {
        fn get(&self, key: &str) -> Result<Option<String>> {
            Ok(self.data.lock().unwrap().get(key).cloned())
        }

        fn set(&self, key: &str, value: &str) -> Result<()> {
            let mut calls = self.set_calls.lock().unwrap();
            *calls += 1;
            if *self.fail_on_set_nth.lock().unwrap() == Some(*calls) {
                bail!("simulated crash during vault write");
            }
            self.data
                .lock()
                .unwrap()
                .insert(key.to_owned(), value.to_owned());
            Ok(())
        }

        fn delete(&self, key: &str) -> Result<()> {
            let mut calls = self.delete_calls.lock().unwrap();
            *calls += 1;
            if *self.fail_on_delete_nth.lock().unwrap() == Some(*calls) {
                bail!("simulated OS vault error during delete");
            }
            self.data.lock().unwrap().remove(key);
            Ok(())
        }
    }

    #[test]
    fn chunked_update_failure_mid_write_preserves_complete_old_value() {
        let store = Arc::new(MemoryStore::new());
        let vault = Vault::with_store(store.clone());
        let reference = format!("oauth:{}", uuid::Uuid::new_v4());
        let old_value = "A".repeat(3000);
        let new_value = "B".repeat(3000);

        vault.store(&reference, &old_value).unwrap();
        assert_eq!(vault.resolve(&reference).unwrap().as_str(), old_value);
        let keys_before = store.key_count();

        // Fail on the 2nd chunk write of the new value (simulating a crash mid-update).
        store.fail_after(2);
        assert!(vault.store(&reference, &new_value).is_err());

        // The old value must still resolve intact and partial new chunks must be cleaned up.
        assert_eq!(vault.resolve(&reference).unwrap().as_str(), old_value);
        assert_eq!(store.key_count(), keys_before);

        // Fail on the manifest write itself (after all 3 chunks succeed).
        store.fail_after(4);
        assert!(vault.store(&reference, &new_value).is_err());
        assert_eq!(vault.resolve(&reference).unwrap().as_str(), old_value);
        assert_eq!(store.key_count(), keys_before);

        // Once writes succeed, the new value is published and the old generation is removed.
        store.clear_failure();
        vault.store(&reference, &new_value).unwrap();
        assert_eq!(vault.resolve(&reference).unwrap().as_str(), new_value);
        assert_eq!(store.key_count(), keys_before);
    }

    #[test]
    fn legacy_v1_chunked_entries_resolve_and_upgrade_cleanly() {
        let store = Arc::new(MemoryStore::new());
        let vault = Vault::with_store(store.clone());
        let reference = format!("oauth:{}", uuid::Uuid::new_v4());

        store
            .set(&chunk_key_v1(&reference, 1), &"X".repeat(1200))
            .unwrap();
        store
            .set(&chunk_key_v1(&reference, 2), &"Y".repeat(500))
            .unwrap();
        store.set(&reference, &format!("{CHUNKED}2")).unwrap();

        let resolved = vault.resolve(&reference).unwrap();
        assert_eq!(
            resolved.as_str(),
            format!("{}{}", "X".repeat(1200), "Y".repeat(500))
        );

        let updated = "Z".repeat(2600);
        vault.store(&reference, &updated).unwrap();
        assert_eq!(vault.resolve(&reference).unwrap().as_str(), updated);
        assert!(store.get(&chunk_key_v1(&reference, 1)).unwrap().is_none());
        assert!(store.get(&chunk_key_v1(&reference, 2)).unwrap().is_none());
    }

    #[test]
    fn validates_reference_prefixes_including_huggingface() {
        let store = Arc::new(MemoryStore::new());
        let vault = Vault::with_store(store);
        let hf_ref = format!("huggingface:{}", uuid::Uuid::new_v4());
        vault.store(&hf_ref, "hf_secret_token").unwrap();
        assert_eq!(vault.resolve(&hf_ref).unwrap().as_str(), "hf_secret_token");

        let bad_ref = format!("arbitrary:{}", uuid::Uuid::new_v4());
        assert!(vault.store(&bad_ref, "secret").is_err());
    }

    #[test]
    fn chunk_delete_failure_retains_manifest_and_retry_clears_all_entries() {
        let store = Arc::new(MemoryStore::new());
        let vault = Vault::with_store(store.clone());
        let reference = format!("oauth:{}", uuid::Uuid::new_v4());
        let secret = "S".repeat(3000);

        vault.store(&reference, &secret).unwrap();
        assert!(
            store.key_count() > 2,
            "expected manifest plus multiple chunks"
        );

        // Inject a failure on the 2nd chunk delete call.
        store.fail_delete_after(2);
        let err = vault.delete(&reference).unwrap_err();
        assert!(err.to_string().contains("simulated OS vault error"));

        // Manifest must still be present so a retry can locate remaining chunks.
        assert!(
            store.get(&reference).unwrap().is_some(),
            "manifest was removed despite failed chunk deletion"
        );
        assert!(store.key_count() >= 2);

        // Once the transient error clears, retrying delete removes all remaining chunks and manifest.
        store.clear_delete_failure();
        vault.delete(&reference).unwrap();
        assert_eq!(store.key_count(), 0);
        assert!(store.get(&reference).unwrap().is_none());
    }

    #[test]
    fn legacy_v1_chunk_delete_failure_retains_manifest_and_retry_clears_all_entries() {
        let store = Arc::new(MemoryStore::new());
        let vault = Vault::with_store(store.clone());
        let reference = format!("oauth:{}", uuid::Uuid::new_v4());

        store
            .set(&chunk_key_v1(&reference, 1), &"X".repeat(1200))
            .unwrap();
        store
            .set(&chunk_key_v1(&reference, 2), &"Y".repeat(500))
            .unwrap();
        store.set(&reference, &format!("{CHUNKED}2")).unwrap();

        store.fail_delete_after(2);
        assert!(vault.delete(&reference).is_err());
        assert!(store.get(&reference).unwrap().is_some());
        assert!(store.get(&chunk_key_v1(&reference, 2)).unwrap().is_some());

        store.clear_delete_failure();
        vault.delete(&reference).unwrap();
        assert_eq!(store.key_count(), 0);
    }
}
