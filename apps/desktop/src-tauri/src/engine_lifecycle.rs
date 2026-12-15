//! Engine process lifecycle, developer launch configuration, heartbeat supervision, and WebSocket event relay.
use crate::{
    host::Host,
    shutdown_updater::spawn_update_checks,
    window_tray::{apply_preferences, install_tray},
};
use anyhow::{bail, ensure, Result};
use native_host::{
    broker::Broker,
    preferences::Store,
    supervisor::{Engine, Launch},
};
use serde_json::{json, Value};
use std::{
    path::PathBuf,
    sync::{
        atomic::{AtomicBool, AtomicU64, Ordering},
        Arc,
    },
    time::{Duration, Instant},
};
use tauri::{Emitter, Manager};
use tauri_plugin_notification::NotificationExt;
use tokio::sync::Mutex;

pub use native_host::relay::{events_ws_uri, process_relay_frame, RelayAction, RelayState};

pub fn configure(app: &mut tauri::App) -> Result<()> {
    let data =
        developer_path("MEETING_ASSISTANT_WORKSPACE")?.unwrap_or(app.path().app_local_data_dir()?);
    native_host::private_directory(&data)?;
    let media = data.join("media");
    native_host::private_directory(&media)?;
    let resources = resolve_resources_dir(app)?;
    ensure!(resources.is_dir(), "native resources directory is missing");
    let prefs = Store::open(data.join("native-preferences.json"))?;
    let apphandle = app.handle().clone();
    let ephemeral = Arc::new(AtomicU64::new(0));
    let events: native_host::Events = Arc::new(move |kind, data| {
        let seq = ephemeral.fetch_add(1, Ordering::Relaxed) + 1;
        if kind == "native.notification" {
            let _ = apphandle
                .notification()
                .builder()
                .title(data["title"].as_str().unwrap_or("Meeting Assistant"))
                .body(data["body"].as_str().unwrap_or(""))
                .show();
        }
        if let Some(tray) = apphandle.tray_by_id("status") {
            if kind.starts_with("native.capture") {
                let _ = tray.set_tooltip(Some(format!("Meeting Assistant — {kind}")));
            }
        }
        let _ = apphandle.emit(
            "engine-event",
            json!({
                "protocol_version": 1,
                "seq": 0,
                "stream_seq": seq,
                "ephemeral": true,
                "event_id": uuid::Uuid::new_v4().to_string(),
                "type": kind,
                "meeting_id": data["meeting_id"],
                "entity_id": null,
                "revision": 0,
                "occurred_at_ms": std::time::SystemTime::now()
                    .duration_since(std::time::UNIX_EPOCH)
                    .unwrap_or_default()
                    .as_millis() as u64,
                "data": data
            }),
        );
    });
    let token = Engine::fresh_token();
    let broker = Broker::new(
        native_host::capture::Capture::new(
            native_host::backend(&resources),
            media.clone(),
            resources.clone(),
            events.clone(),
        ),
        native_host::vault::Vault::new(app.config().identifier.clone()),
        media,
        zeroize::Zeroizing::new(token.to_string()),
        events.clone(),
    )?;
    app.manage(Host {
        broker: broker.clone(),
        prefs: Mutex::new(prefs),
        pending_update: Mutex::new(None),
        reservation: Mutex::new(None),
        safe_exit: AtomicBool::new(false),
        last_update: Mutex::new(None),
        geometry_revision: AtomicU64::new(0),
    });
    install_tray(app)?;
    let initial = tauri::async_runtime::block_on(async {
        app.state::<Host>().prefs.lock().await.value.clone()
    });
    apply_preferences(app.handle(), &initial, true)?;
    spawn_update_checks(app.handle().clone());
    let apphandle = app.handle().clone();
    tauri::async_runtime::spawn(async move {
        let result = async {
            let host_port = broker.listen().await?;
            let (executable, arguments) = engine_executable(&resources)?;
            let launch = Launch {
                executable,
                arguments,
                workspace: data.join("workspace.sqlite3"),
                build_id: env!("MA_BUILD_ID").into(),
                host_port,
            };
            let engine =
                Engine::launch(&launch, zeroize::Zeroizing::new(token.to_string())).await?;
            *broker.engine.write().await = Some(engine);
            (events)("native.engine.ready", json!({"build_id": launch.build_id}));
            relay_events(broker.clone(), apphandle.clone());
            let mut last = Instant::now();
            let mut restarted = false;
            loop {
                tokio::time::sleep(Duration::from_secs(2)).await;
                if apphandle.state::<Host>().safe_exit.load(Ordering::Acquire) {
                    break;
                }
                let engine = broker.engine().await?;
                if engine.heartbeat().await {
                    last = Instant::now();
                    continue;
                }
                if last.elapsed() < Duration::from_secs(10) {
                    continue;
                }
                let _ = broker.capture.lock().await.stop();
                (events)(
                    "native.engine.interrupted",
                    json!({
                        "message": "Engine heartbeat lost: capture stopped; preserved data can be recovered",
                        "automatic_restart_used": restarted
                    }),
                );
                let _ = engine.terminate().await;
                // Requests now fail as "not ready" (retried by the UI) instead of hitting a dead engine.
                *broker.engine.write().await = None;
                if restarted {
                    break;
                }
                restarted = true;
                let replacement =
                    Engine::launch(&launch, zeroize::Zeroizing::new(token.to_string())).await?;
                *broker.engine.write().await = Some(replacement);
                (events)("native.engine.ready", json!({"build_id": launch.build_id}));
                last = Instant::now();
            }
            Ok::<_, anyhow::Error>(())
        }
        .await;
        if let Err(error) = result {
            (events)(
                "native.engine.error",
                json!({"message":error.to_string(),"retryable":true}),
            );
        }
    });
    Ok(())
}

fn developer_path(name: &str) -> Result<Option<PathBuf>> {
    let Some(raw) = std::env::var_os(name) else {
        return Ok(None);
    };
    ensure!(
        cfg!(debug_assertions) || env!("MA_GITHUB_OWNER").is_empty(),
        "developer path overrides are disabled in publisher-configured release builds"
    );
    let path = PathBuf::from(raw);
    ensure!(
        path.is_absolute(),
        "{name} must be an absolute developer path"
    );
    Ok(Some(path))
}

fn resolve_resources_dir(app: &tauri::App) -> Result<PathBuf> {
    if cfg!(debug_assertions) {
        if let Some(path) = developer_path("MA_DEV_RESOURCES")? {
            return Ok(path);
        }
    }
    if let Some(path) = developer_path("MEETING_ASSISTANT_RESOURCES")? {
        return Ok(path);
    }
    Ok(app.path().resource_dir()?)
}

fn parse_dev_engine_command(raw: &str) -> Result<(PathBuf, Vec<String>)> {
    let argv: Vec<String> = serde_json::from_str(raw)
        .map_err(|e| anyhow::anyhow!("MA_DEV_ENGINE_COMMAND must be a JSON string array: {e}"))?;
    let Some((first, rest)) = argv.split_first() else {
        bail!("MA_DEV_ENGINE_COMMAND must not be empty");
    };
    let executable = PathBuf::from(first);
    ensure!(
        executable.is_absolute(),
        "MA_DEV_ENGINE_COMMAND[0] must be an absolute executable path"
    );
    Ok((executable, rest.to_vec()))
}

fn engine_executable(resources: &std::path::Path) -> Result<(PathBuf, Vec<String>)> {
    if cfg!(debug_assertions) {
        if let Ok(raw) = std::env::var("MA_DEV_ENGINE_COMMAND") {
            return parse_dev_engine_command(&raw);
        }
    }
    if let Some(path) = developer_path("MEETING_ASSISTANT_ENGINE")? {
        return Ok((
            path,
            if std::env::var_os("MEETING_ASSISTANT_ENGINE_PYTHON").is_some() {
                vec!["-m".into(), "meeting_assistant".into()]
            } else {
                vec![]
            },
        ));
    }
    Ok((
        resources.join("engine").join(if cfg!(windows) {
            "meeting-assistant-engine.exe"
        } else {
            "meeting-assistant-engine"
        }),
        vec![],
    ))
}

fn relay_events(broker: Broker, app: tauri::AppHandle) {
    use futures_util::StreamExt;
    use tokio_tungstenite::tungstenite::{client::IntoClientRequest, http::HeaderValue, Message};
    tauri::async_runtime::spawn(async move {
        let mut state = RelayState::default();
        loop {
            if app.state::<Host>().safe_exit.load(Ordering::Acquire) {
                break;
            }
            let Ok(engine) = broker.engine().await else {
                tokio::time::sleep(Duration::from_secs(1)).await;
                continue;
            };
            let uri = events_ws_uri(engine.ready.http_port, &state);
            let Ok(mut request) = uri.into_client_request() else {
                break;
            };
            let Ok(auth) = HeaderValue::from_str(&format!("Bearer {}", engine.token())) else {
                break;
            };
            request.headers_mut().insert("Authorization", auth);
            if let Ok((mut socket, _)) = tokio_tungstenite::connect_async(request).await {
                while let Some(Ok(message)) = socket.next().await {
                    if let Message::Text(text) = message {
                        match process_relay_frame(&text, &state) {
                            RelayAction::Emit { next } => {
                                state = next;
                                if let Ok(event) = serde_json::from_str::<Value>(&text) {
                                    let _ = app.emit("engine-event", event);
                                }
                            }
                            RelayAction::Resync { next } => {
                                state = next;
                                if let Ok(event) = serde_json::from_str::<Value>(&text) {
                                    let _ = app.emit("engine-event", event);
                                }
                                break;
                            }
                            RelayAction::Disconnect => break,
                        }
                    }
                }
            }
            tokio::time::sleep(Duration::from_secs(1)).await;
        }
    });
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn relay_advances_cursor_on_normal_events() {
        let state = RelayState {
            after: 10,
            workspace_epoch: None,
        };
        let frame = r#"{"protocol_version":1,"type":"meetings.updated","seq":42}"#;
        let next = RelayState {
            after: 42,
            workspace_epoch: None,
        };
        assert_eq!(
            process_relay_frame(frame, &state),
            RelayAction::Emit { next: next.clone() }
        );
        // Ephemeral or seq=0 events leave cursor untouched.
        let ephemeral = r#"{"protocol_version":1,"type":"transcript.interim","seq":0}"#;
        assert_eq!(
            process_relay_frame(ephemeral, &next),
            RelayAction::Emit { next }
        );
    }

    #[test]
    fn relay_resets_cursor_on_resync_required_even_when_watermark_is_lower() {
        // After a backup restore, watermark can be lower than the previous cursor.
        let frame = r#"{"protocol_version":1,"type":"resync_required","watermark":7,"reason":"workspace_replaced","workspace_epoch":"ep-2"}"#;
        assert_eq!(
            process_relay_frame(
                frame,
                &RelayState {
                    after: 150,
                    workspace_epoch: Some("ep-1".into()),
                }
            ),
            RelayAction::Resync {
                next: RelayState {
                    after: 7,
                    workspace_epoch: Some("ep-2".into()),
                }
            }
        );

        // Retention gap where watermark is higher than current cursor (no epoch field).
        let gap = r#"{"protocol_version":1,"type":"resync_required","watermark":500,"reason":"retention_gap"}"#;
        assert_eq!(
            process_relay_frame(
                gap,
                &RelayState {
                    after: 12,
                    workspace_epoch: None,
                }
            ),
            RelayAction::Resync {
                next: RelayState {
                    after: 500,
                    workspace_epoch: None,
                }
            }
        );
    }

    #[test]
    fn relay_disconnects_on_invalid_or_missing_watermark_resync() {
        let state = RelayState {
            after: 10,
            workspace_epoch: None,
        };
        assert_eq!(
            process_relay_frame(
                r#"{"protocol_version":2,"type":"resync_required","watermark":5}"#,
                &state
            ),
            RelayAction::Disconnect
        );
        assert_eq!(
            process_relay_frame(r#"{"protocol_version":1,"type":"resync_required"}"#, &state),
            RelayAction::Disconnect
        );
        assert_eq!(
            process_relay_frame("not json", &state),
            RelayAction::Disconnect
        );
    }

    #[test]
    fn parses_dev_engine_command_json_argv() {
        let exe = std::env::current_exe().unwrap();
        let raw = serde_json::to_string(&vec![
            exe.to_string_lossy().into_owned(),
            "-m".into(),
            "meeting_assistant".into(),
        ])
        .unwrap();
        let (parsed_exe, args) = parse_dev_engine_command(&raw).unwrap();
        assert_eq!(parsed_exe, exe);
        assert_eq!(args, vec!["-m", "meeting_assistant"]);

        assert!(parse_dev_engine_command("[]").is_err());
        assert!(
            parse_dev_engine_command(r#"["relative/python","-m","meeting_assistant"]"#).is_err()
        );
    }
}
