//! Shared desktop host state.
use native_host::{broker::Broker, preferences::Store};
use serde_json::Value;
use std::{
    sync::atomic::{AtomicBool, AtomicU64},
    time::Instant,
};
use tokio::sync::Mutex;

pub struct Host {
    pub broker: Broker,
    pub prefs: Mutex<Store>,
    pub pending_update: Mutex<Option<tauri_plugin_updater::Update>>,
    pub reservation: Mutex<Option<Value>>,
    pub safe_exit: AtomicBool,
    pub last_update: Mutex<Option<Instant>>,
    pub geometry_revision: AtomicU64,
}
