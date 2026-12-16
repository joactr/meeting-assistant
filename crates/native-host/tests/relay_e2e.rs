//! End-to-end integration test exercising the real Rust WS relay (`native_host::relay`)
//! against the real Python engine process over HTTP + WebSocket across a backup/restore.
//!
//! Skipped cleanly unless `MA_RELAY_E2E_PYTHON` is set to the Python executable path.
use anyhow::{bail, ensure, Context, Result};
use futures_util::StreamExt;
use native_host::{
    broker::Broker,
    capture::Capture,
    relay::{events_ws_uri, process_relay_frame, RelayAction, RelayState},
    supervisor::{Engine, Launch},
    vault::Vault,
};
use serde_json::{json, Value};
use std::{collections::HashSet, path::PathBuf, sync::Arc, time::Duration};
use tokio::sync::mpsc;
use tokio_tungstenite::tungstenite::{client::IntoClientRequest, http::HeaderValue, Message};

async fn spawn_relay_loop(
    http_port: u16,
    token: String,
    tx: mpsc::UnboundedSender<(Value, RelayState, bool)>,
    stop: Arc<std::sync::atomic::AtomicBool>,
) -> tokio::task::JoinHandle<()> {
    tokio::spawn(async move {
        let mut state = RelayState::default();
        while !stop.load(std::sync::atomic::Ordering::Acquire) {
            let uri = events_ws_uri(http_port, &state);
            let Ok(mut request) = uri.into_client_request() else {
                break;
            };
            let Ok(auth) = HeaderValue::from_str(&format!("Bearer {token}")) else {
                break;
            };
            request.headers_mut().insert("Authorization", auth);
            if let Ok((mut socket, _)) = tokio_tungstenite::connect_async(request).await {
                while !stop.load(std::sync::atomic::Ordering::Acquire) {
                    let next_msg =
                        tokio::time::timeout(Duration::from_millis(200), socket.next()).await;
                    let Ok(Some(Ok(message))) = next_msg else {
                        if next_msg.is_err() {
                            continue;
                        }
                        break;
                    };
                    if let Message::Text(text) = message {
                        match process_relay_frame(&text, &state) {
                            RelayAction::Emit { next } => {
                                state = next;
                                if let Ok(event) = serde_json::from_str::<Value>(&text) {
                                    let _ = tx.send((event, state.clone(), false));
                                }
                            }
                            RelayAction::Resync { next } => {
                                state = next;
                                if let Ok(event) = serde_json::from_str::<Value>(&text) {
                                    let _ = tx.send((event, state.clone(), true));
                                }
                                break;
                            }
                            RelayAction::Disconnect => break,
                        }
                    }
                }
            }
            tokio::time::sleep(Duration::from_millis(100)).await;
        }
    })
}

async fn recv_until<F>(
    rx: &mut mpsc::UnboundedReceiver<(Value, RelayState, bool)>,
    timeout: Duration,
    mut predicate: F,
) -> Result<Vec<(Value, RelayState, bool)>>
where
    F: FnMut(&[(Value, RelayState, bool)]) -> bool,
{
    let mut collected = Vec::new();
    let deadline = tokio::time::Instant::now() + timeout;
    while tokio::time::Instant::now() < deadline {
        if predicate(&collected) {
            return Ok(collected);
        }
        let remaining = deadline.saturating_duration_since(tokio::time::Instant::now());
        match tokio::time::timeout(remaining.min(Duration::from_millis(500)), rx.recv()).await {
            Ok(Some(item)) => {
                collected.push(item);
                if predicate(&collected) {
                    return Ok(collected);
                }
            }
            Ok(None) => bail!("relay channel closed unexpectedly"),
            Err(_) => continue,
        }
    }
    bail!(
        "timed out waiting for expected relay events; received {} frames: {:?}",
        collected.len(),
        collected
            .iter()
            .map(|(v, s, r)| (
                v["type"].as_str().unwrap_or("?"),
                v["seq"].as_u64(),
                &s.workspace_epoch,
                *r
            ))
            .collect::<Vec<_>>()
    )
}

fn main() -> Result<()> {
    // Engine::launch re-executes the host on Unix. Dispatch before starting Tokio.
    #[cfg(unix)]
    if std::env::args().nth(1).as_deref() == Some("--engine-supervisor") {
        return native_host::supervisor::unix_watchdog();
    }
    relay_e2e_cursor_reset_and_epoch_change_across_restore()
}

#[tokio::main(flavor = "current_thread")]
async fn relay_e2e_cursor_reset_and_epoch_change_across_restore() -> Result<()> {
    let Ok(python_raw) = std::env::var("MA_RELAY_E2E_PYTHON") else {
        eprintln!("SKIP: set MA_RELAY_E2E_PYTHON to run real-engine relay E2E test");
        return Ok(());
    };
    let python = PathBuf::from(python_raw);
    ensure!(
        python.is_absolute() && python.is_file(),
        "MA_RELAY_E2E_PYTHON must be an absolute path to a Python executable: {}",
        python.display()
    );

    let temp_root = std::env::temp_dir().join(format!("ma-relay-e2e-{}", uuid::Uuid::new_v4()));
    let workspace_dir = temp_root.join("workspace");
    let media_dir = workspace_dir.join("media");
    let backup_file = temp_root.join("relay-e2e.backup.zip");
    native_host::private_directory(&workspace_dir)?;
    native_host::private_directory(&media_dir)?;

    let events: native_host::Events = Arc::new(|_, _| {});
    let token = Engine::fresh_token();
    let broker = Broker::new(
        Capture::new(
            native_host::backend(&temp_root),
            media_dir.clone(),
            temp_root.clone(),
            events.clone(),
        ),
        Vault::new("com.meeting-assistant.relay-e2e".into()),
        media_dir,
        token.clone(),
        events,
    )?;
    let host_port = broker.listen().await?;

    let engine = Engine::launch(
        &Launch {
            executable: python,
            arguments: vec!["-m".into(), "meeting_assistant".into()],
            workspace: workspace_dir.clone(),
            build_id: "1.0.0-e2e".into(),
            host_port,
        },
        token.clone(),
    )
    .await
    .context("launching real Python engine for relay E2E")?;

    let stop = Arc::new(std::sync::atomic::AtomicBool::new(false));
    let (tx, mut rx) = mpsc::unbounded_channel();
    let relay_handle = spawn_relay_loop(
        engine.ready.http_port,
        engine.token().to_owned(),
        tx,
        stop.clone(),
    )
    .await;

    let test_result: Result<()> = async {
        // 1. Create a meeting and verify the relay receives durable events with an initial epoch.
        let m1 = engine
            .internal(
                "meetings.create",
                &json!({"title": "Before backup", "source": "text"}),
            )
            .await?;
        let m1_id = m1["item"]["id"]
            .as_str()
            .context("m1 id missing")?
            .to_owned();

        let initial_frames = recv_until(&mut rx, Duration::from_secs(15), |frames| {
            frames
                .iter()
                .any(|(ev, _, _)| ev["type"] == "meetings.created" && ev["entity_id"] == m1_id)
        })
        .await?;

        let mut seen_ids_epoch1: HashSet<String> = HashSet::new();
        let mut last_seq_epoch1 = 0u64;
        let mut epoch1: Option<String> = None;
        for (ev, state, is_resync) in &initial_frames {
            ensure!(!is_resync, "unexpected resync during initial phase");
            let ev_id = ev["event_id"].as_str().context("event_id missing")?;
            ensure!(
                seen_ids_epoch1.insert(ev_id.to_owned()),
                "duplicate event_id in epoch1: {ev_id}"
            );
            let seq = ev["seq"].as_u64().unwrap_or(0);
            ensure!(seq > last_seq_epoch1, "non-monotonic seq in epoch1");
            last_seq_epoch1 = seq;
            let ep = ev["workspace_epoch"]
                .as_str()
                .context("workspace_epoch missing on event")?;
            if let Some(prev) = &epoch1 {
                ensure!(prev == ep, "epoch changed unexpectedly before restore");
            } else {
                epoch1 = Some(ep.to_owned());
            }
            ensure!(state.workspace_epoch.as_deref() == Some(ep));
        }
        let epoch1 = epoch1.context("epoch1 never observed")?;

        // 2. Take a plaintext backup via native file grant.
        let save_grant = broker
            .grants
            .lock()
            .await
            .add(backup_file.clone(), "backup")?;
        let save_grant_id = save_grant["grant_id"]
            .as_str()
            .context("backup grant_id missing")?;
        let backup_res = engine
            .internal(
                "backup.create",
                &json!({"file_grant": save_grant_id, "plain_warning_accepted": true}),
            )
            .await?;
        ensure!(
            backup_res["saved"] == true && backup_file.is_file(),
            "backup.create did not write backup file: {backup_res}"
        );

        // 3. Emit additional events after the backup so the live cursor advances well past the
        //    backup's outbox watermark.
        for i in 0..5 {
            engine
                .internal(
                    "meetings.create",
                    &json!({"title": format!("Post-backup {i}"), "source": "text"}),
                )
                .await?;
        }
        let extra_frames = recv_until(&mut rx, Duration::from_secs(15), |frames| {
            frames
                .iter()
                .filter(|(ev, _, _)| ev["type"] == "meetings.created")
                .count()
                >= 5
        })
        .await?;
        for (ev, state, is_resync) in &extra_frames {
            ensure!(!is_resync, "unexpected resync before restore");
            let ev_id = ev["event_id"].as_str().context("event_id missing")?;
            ensure!(
                seen_ids_epoch1.insert(ev_id.to_owned()),
                "duplicate event_id before restore: {ev_id}"
            );
            let seq = ev["seq"].as_u64().unwrap_or(0);
            ensure!(seq > last_seq_epoch1, "non-monotonic seq before restore");
            last_seq_epoch1 = seq;
            ensure!(state.workspace_epoch.as_deref() == Some(epoch1.as_str()));
        }

        // 4. Restore the earlier backup via native restore grant.
        let restore_grant = broker
            .grants
            .lock()
            .await
            .add(backup_file.clone(), "restore")?;
        let restore_grant_id = restore_grant["grant_id"]
            .as_str()
            .context("restore grant_id missing")?;
        let restore_res = engine
            .internal(
                "backup.restore",
                &json!({"file_grant": restore_grant_id, "confirm": true}),
            )
            .await?;
        ensure!(
            restore_res["activated"] == true,
            "backup.restore did not activate: {restore_res}"
        );

        // 5. The active WS relay must receive resync_required(workspace_replaced) with a new epoch
        //    and lower watermark, reconnect with the new epoch/cursor, and deliver post-restore events.
        let resync_frames = recv_until(&mut rx, Duration::from_secs(15), |frames| {
            frames.iter().any(|(_, _, is_resync)| *is_resync)
        })
        .await?;
        let (resync_ev, resync_state, _) = resync_frames
            .iter()
            .find(|(_, _, is_resync)| *is_resync)
            .context("resync frame missing")?;
        ensure!(
            resync_ev["type"] == "resync_required",
            "expected resync_required, got {resync_ev}"
        );
        ensure!(
            resync_ev["reason"] == "workspace_replaced",
            "expected workspace_replaced reason, got {resync_ev}"
        );
        let epoch2 = resync_ev["workspace_epoch"]
            .as_str()
            .context("resync missing workspace_epoch")?
            .to_owned();
        ensure!(
            epoch2 != epoch1,
            "workspace_epoch did not rotate on restore: {epoch2}"
        );
        let restored_watermark = resync_ev["watermark"]
            .as_u64()
            .context("resync missing watermark")?;
        ensure!(
            restored_watermark < last_seq_epoch1,
            "expected restored watermark ({restored_watermark}) < pre-restore cursor ({last_seq_epoch1})"
        );
        ensure!(resync_state.after == restored_watermark);
        ensure!(resync_state.workspace_epoch.as_deref() == Some(epoch2.as_str()));

        // 6. Create post-restore events and verify they arrive with epoch2, monotonic seq > watermark,
        //    and no duplicates or losses.
        let mut expected_post_ids = Vec::new();
        for i in 0..3 {
            let created = engine
                .internal(
                    "meetings.create",
                    &json!({"title": format!("After restore {i}"), "source": "text"}),
                )
                .await?;
            expected_post_ids.push(
                created["item"]["id"]
                    .as_str()
                    .context("post-restore meeting id missing")?
                    .to_owned(),
            );
        }
        let post_frames = recv_until(&mut rx, Duration::from_secs(15), |frames| {
            expected_post_ids.iter().all(|id| {
                frames.iter().any(|(ev, _, is_resync)| {
                    !is_resync && ev["type"] == "meetings.created" && ev["entity_id"] == *id
                })
            })
        })
        .await?;

        let mut seen_ids_epoch2: HashSet<String> = HashSet::new();
        let mut last_seq_epoch2 = restored_watermark;
        for (ev, state, is_resync) in &post_frames {
            ensure!(!is_resync, "unexpected second resync after reconnect: {ev}");
            let ev_id = ev["event_id"].as_str().context("post event_id missing")?;
            ensure!(
                seen_ids_epoch2.insert(ev_id.to_owned()),
                "duplicate event_id in epoch2: {ev_id}"
            );
            let seq = ev["seq"].as_u64().unwrap_or(0);
            ensure!(
                seq > last_seq_epoch2,
                "post-restore seq {seq} did not advance past {last_seq_epoch2}"
            );
            last_seq_epoch2 = seq;
            ensure!(
                ev["workspace_epoch"].as_str() == Some(epoch2.as_str()),
                "post-restore event had wrong epoch: {ev}"
            );
            ensure!(state.workspace_epoch.as_deref() == Some(epoch2.as_str()));
            ensure!(state.after == seq);
        }
        Ok(())
    }
    .await;

    stop.store(true, std::sync::atomic::Ordering::Release);
    let _ = engine.terminate().await;
    relay_handle.abort();
    let _ = std::fs::remove_dir_all(&temp_root);
    test_result
}
