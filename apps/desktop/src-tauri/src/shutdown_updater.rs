//! Coordinated preservation shutdown and signed Tauri updater flow.
use crate::host::Host;
use anyhow::{Context, Result};
use native_host::NativeError;
use serde_json::{json, Value};
use std::{
    sync::atomic::Ordering,
    time::{Duration, Instant},
};
use tauri::{Emitter, Manager};
use tauri_plugin_updater::UpdaterExt;

macro_rules! ensure {
    ($condition:expr, $($message:tt)*) => {
        if !$condition {
            return Err(anyhow::anyhow!($($message)*).into());
        }
    };
}

async fn reserve(host: &Host) -> Result<Value> {
    let engine = host.broker.engine().await?;
    let result = engine
        .internal(
            "shutdown.prepare",
            &json!({"idempotency_key":uuid::Uuid::new_v4().to_string()}),
        )
        .await?;
    *host.reservation.lock().await = Some(result.clone());
    Ok(result)
}

async fn commit_shutdown(host: &Host) -> Result<Value> {
    let reservation = host
        .reservation
        .lock()
        .await
        .clone()
        .context("shutdown reservation required")?;
    ensure!(
        reservation["blockers"]
            .as_array()
            .map(|a| a.is_empty())
            .unwrap_or(false),
        "shutdown blocked: stop-and-preserve active capture before continuing"
    );
    host.broker.capture.lock().await.test_stop()?;
    host.broker.capture.lock().await.stop()?;
    if let Some(player) = host.broker.playback.lock().await.as_ref() {
        player.close()?;
    }
    let engine = host.broker.engine().await?;
    let result = engine
        .internal(
            "shutdown.commit",
            &json!({
                "reservation_id": reservation["reservation_id"],
                "idempotency_key": uuid::Uuid::new_v4().to_string()
            }),
        )
        .await?;
    ensure!(
        result["safe_to_exit"].as_bool() == Some(true),
        "engine preservation acknowledgement missing"
    );
    engine.verify_exit().await?;
    host.safe_exit.store(true, Ordering::Release);
    Ok(result)
}

/// Drops the host and engine shutdown reservation so a blocked quit or update doesn't block capture.
async fn release_reservation(host: &Host) {
    if let Some(reservation) = host.reservation.lock().await.take() {
        if let Ok(engine) = host.broker.engine().await {
            let _ = engine
                .internal(
                    "shutdown.cancel",
                    &json!({"reservation_id":reservation["reservation_id"]}),
                )
                .await;
        }
    }
}

/// Window close / quit entry point. The UI owns the sequence (flush drafts, reserve preservation,
/// exit or show blockers via `prepare_exit` / `force_exit`), so the native side only requests it.
/// A hidden window is shown first so the request is never invisible.
pub async fn request_quit(app: tauri::AppHandle) {
    if let Some(window) = app.get_webview_window("main") {
        let _ = window.show();
        let _ = window.unminimize();
        let _ = window.set_focus();
    }
    let _ = app.emit(
        "engine-event",
        json!({"protocol_version":1,"type":"native.shutdown.requested","data":{}}),
    );
}

#[tauri::command]
pub async fn prepare_exit(
    app: tauri::AppHandle,
    host: tauri::State<'_, Host>,
    cancel: bool,
) -> Result<Value, NativeError> {
    if cancel {
        if let Some(reservation) = host.reservation.lock().await.take() {
            return host
                .broker
                .engine()
                .await?
                .internal(
                    "shutdown.cancel",
                    &json!({"reservation_id":reservation["reservation_id"]}),
                )
                .await
                .map_err(Into::into);
        }
        return Ok(json!({"cancelled":true}));
    }
    let value = reserve(&host).await?;
    if value["blockers"]
        .as_array()
        .map(|a| a.is_empty())
        .unwrap_or(false)
    {
        let result = commit_shutdown(&host).await?;
        app.exit(0);
        return Ok(result);
    }
    Ok(value)
}

/// Explicit user override when the engine cannot confirm preservation (for example it is no longer running).
/// Capture and playback are still stopped first; unsaved capture audio may be lost.
#[tauri::command]
pub async fn force_exit(
    app: tauri::AppHandle,
    host: tauri::State<'_, Host>,
) -> Result<Value, NativeError> {
    if let Some(reservation) = host.reservation.lock().await.take() {
        if let Ok(engine) = host.broker.engine().await {
            let _ = engine
                .internal(
                    "shutdown.cancel",
                    &json!({"reservation_id":reservation["reservation_id"]}),
                )
                .await;
        }
    }
    let _ = host.broker.capture.lock().await.test_stop();
    let _ = host.broker.capture.lock().await.stop();
    host.safe_exit.store(true, Ordering::Release);
    app.exit(0);
    Ok(json!({"exiting":true}))
}

fn update_endpoint() -> Result<url::Url> {
    let owner = env!("MA_GITHUB_OWNER");
    let repo = env!("MA_GITHUB_REPO");
    ensure!(
        !owner.is_empty() && !repo.is_empty() && !env!("MA_UPDATER_KEY").is_empty(),
        "Updates disabled: configure a real public GitHub repository and updater public-key contents in release.toml"
    );
    ensure!(
        owner.chars().all(|c| c.is_ascii_alphanumeric() || c == '-')
            && repo
                .chars()
                .all(|c| c.is_ascii_alphanumeric() || "-_.".contains(c)),
        "invalid publisher repository"
    );
    // GitHub's "latest" release (pre-releases excluded) carries the signed latest.json.
    Ok(url::Url::parse(&format!(
        "https://github.com/{owner}/{repo}/releases/latest/download/latest.json"
    ))?)
}

#[tauri::command]
pub async fn update_check(
    app: tauri::AppHandle,
    host: tauri::State<'_, Host>,
) -> Result<Value, NativeError> {
    let prefs = host.prefs.lock().await.value.clone();
    ensure!(
        !prefs.updates.privacy_mode,
        "Privacy mode blocks update checks"
    );
    ensure!(
        prefs.updates.consent,
        "Update checks require separate onboarding consent"
    );
    let endpoint = update_endpoint()?;
    let updater = app
        .updater_builder()
        .pubkey(env!("MA_UPDATER_KEY"))
        .endpoints(vec![endpoint])
        .map_err(anyhow::Error::from)?
        .build()
        .map_err(anyhow::Error::from)?;
    let update = updater.check().await.map_err(anyhow::Error::from)?;
    *host.last_update.lock().await = Some(Instant::now());
    let value = if let Some(update) = &update {
        ensure!(
            update.download_url.scheme() == "https"
                && update.download_url.host_str() == Some("github.com")
                && update.download_url.path().starts_with(&format!(
                    "/{}/{}/releases/download/",
                    env!("MA_GITHUB_OWNER"),
                    env!("MA_GITHUB_REPO")
                )),
            "updater artifact is outside public configured GitHub releases"
        );
        json!({
            "state": "available",
            "version": update.version,
            "current_version": update.current_version,
            "notes": update.body
        })
    } else {
        json!({"state":"current"})
    };
    *host.pending_update.lock().await = update;
    app.emit(
        "engine-event",
        json!({"protocol_version":1,"type":"native.update","data":value}),
    )
    .map_err(anyhow::Error::from)?;
    Ok(value)
}

#[tauri::command]
pub async fn update_install(
    app: tauri::AppHandle,
    host: tauri::State<'_, Host>,
) -> Result<Value, NativeError> {
    ensure!(
        !host.prefs.lock().await.value.updates.privacy_mode,
        "Privacy mode blocks update downloads"
    );
    let update = host
        .pending_update
        .lock()
        .await
        .clone()
        .context("Check and review an update before installing")?;
    let blocked = |reservation: &Value| {
        !reservation["blockers"]
            .as_array()
            .map(|a| a.is_empty())
            .unwrap_or(false)
    };
    // Check blockers before downloading, without holding a reservation that blocks new capture.
    let reservation = reserve(&host).await?;
    release_reservation(&host).await;
    if blocked(&reservation) {
        return Ok(json!({"state":"blocked","reservation":reservation}));
    }
    let emit = app.clone();
    let bytes = update
        .download(
            move |chunk, total| {
                let _ = emit.emit(
                    "engine-event",
                    json!({
                        "protocol_version": 1,
                        "type": "native.update.progress",
                        "data": {"chunk_bytes": chunk, "total_bytes": total}
                    }),
                );
            },
            || {},
        )
        .await
        .map_err(anyhow::Error::from)?;
    let reservation = reserve(&host).await?;
    if blocked(&reservation) {
        release_reservation(&host).await;
        return Ok(json!({"state":"blocked","reservation":reservation}));
    }
    if let Err(error) = commit_shutdown(&host).await {
        release_reservation(&host).await;
        return Err(error.into());
    }
    if update.install(bytes).is_err() {
        // The engine has already shut down; start over rather than run without it.
        app.restart();
    }
    // On Windows, `update.install` launches the installer and exits the process itself.
    // On macOS/Linux, the updater requires an explicit relaunch to run the installed version.
    #[cfg(unix)]
    app.restart();
    #[cfg(not(unix))]
    Ok(json!({"state":"installing"}))
}

pub async fn automatic_update_check(app: tauri::AppHandle, focus: bool) {
    if env!("MA_UPDATER_KEY").is_empty() || env!("MA_GITHUB_OWNER").is_empty() {
        return;
    }
    let host = app.state::<Host>();
    let allowed = {
        let prefs = host.prefs.lock().await;
        prefs.value.updates.consent && !prefs.value.updates.privacy_mode
    };
    if !allowed || host.safe_exit.load(Ordering::Acquire) {
        return;
    }
    let due = {
        let mut last = host.last_update.lock().await;
        let interval = if focus {
            Duration::from_secs(3600)
        } else {
            Duration::from_secs(86400)
        };
        if last
            .map(|value| value.elapsed() < interval)
            .unwrap_or(false)
        {
            false
        } else {
            *last = Some(Instant::now());
            true
        }
    };
    if due {
        if let Err(error) = update_check(app.clone(), app.state::<Host>()).await {
            let _ = app.emit(
                "engine-event",
                json!({"protocol_version":1,"type":"native.update.error","data":error}),
            );
        }
    }
}

pub fn spawn_update_checks(app: tauri::AppHandle) {
    tauri::async_runtime::spawn(async move {
        // Give the webview time to subscribe before the first check emits its prompt event.
        tokio::time::sleep(Duration::from_secs(10)).await;
        loop {
            if app.state::<Host>().safe_exit.load(Ordering::Acquire) {
                break;
            }
            automatic_update_check(app.clone(), false).await;
            tokio::time::sleep(Duration::from_secs(60)).await;
        }
    });
}
