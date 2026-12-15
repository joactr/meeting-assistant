//! Tauri IPC command handlers for engine routing, audio, preferences, files, vault, OAuth, links, and clipboard.
use crate::{host::Host, window_tray::apply_preferences};
use anyhow::{Context, Result};
use native_host::{preferences::Preferences, ApplicationCommand, NativeError};
use serde_json::{json, Value};
use tauri::Manager;
use tauri_plugin_clipboard_manager::ClipboardExt;

macro_rules! ensure {
    ($condition:expr, $($message:tt)*) => {
        if !$condition {
            return Err(anyhow::anyhow!($($message)*).into());
        }
    };
}

#[tauri::command]
pub async fn engine_request(
    host: tauri::State<'_, Host>,
    command: ApplicationCommand,
) -> Result<Value, NativeError> {
    host.broker
        .engine()
        .await?
        .request(&command)
        .await
        .map_err(Into::into)
}

#[tauri::command]
pub async fn audio_devices(host: tauri::State<'_, Host>) -> Result<Value, NativeError> {
    Ok(json!({"items":host.broker.capture.lock().await.devices()?}))
}

#[tauri::command]
pub async fn audio_test_start(
    host: tauri::State<'_, Host>,
    device_key: String,
) -> Result<Value, NativeError> {
    host.broker
        .capture
        .lock()
        .await
        .test_start(&device_key)
        .map_err(Into::into)
}

#[tauri::command]
pub async fn audio_calibrate(
    host: tauri::State<'_, Host>,
    request: Value,
) -> Result<Value, NativeError> {
    let mic = request["mic_key"]
        .as_str()
        .context("explicit mic_key required")?
        .to_owned();
    let system = request["system_key"]
        .as_str()
        .context("explicit system_key required")?
        .to_owned();
    host.broker
        .capture
        .lock()
        .await
        .calibrate(mic, system, request["seconds"].as_u64().unwrap_or(5))
        .await
        .map_err(Into::into)
}

#[tauri::command]
pub async fn audio_test_stop(host: tauri::State<'_, Host>) -> Result<Value, NativeError> {
    host.broker
        .capture
        .lock()
        .await
        .test_stop()
        .map_err(Into::into)
}

#[tauri::command]
pub async fn native_preferences_get(host: tauri::State<'_, Host>) -> Result<Value, NativeError> {
    Ok(serde_json::to_value(&host.prefs.lock().await.value).map_err(anyhow::Error::from)?)
}

#[tauri::command]
pub async fn native_preferences_set(
    app: tauri::AppHandle,
    host: tauri::State<'_, Host>,
    preferences: Preferences,
) -> Result<Value, NativeError> {
    let mut store = host.prefs.lock().await;
    let old = store.value.clone();
    // Window geometry is native-owned (persist_geometry); the UI's copy may be stale.
    let mut preferences = preferences;
    preferences.window = old.window.clone();
    if let Err(error) = apply_preferences(&app, &preferences, false)
        .and_then(|_| store.persist(preferences.clone()))
    {
        let _ = apply_preferences(&app, &old, false);
        return Err(error.into());
    }
    Ok(serde_json::to_value(preferences).map_err(anyhow::Error::from)?)
}

#[tauri::command]
pub async fn media_playback(
    host: tauri::State<'_, Host>,
    request: Value,
) -> Result<Value, NativeError> {
    host.broker
        .media_playback(request)
        .await
        .map_err(Into::into)
}

#[tauri::command]
pub async fn file_grant(
    app: tauri::AppHandle,
    host: tauri::State<'_, Host>,
    purpose: String,
    file_name: Option<String>,
) -> Result<Value, NativeError> {
    let mut dialog =
        rfd::AsyncFileDialog::new().set_title("Meeting Assistant — explicit file access");
    // Modal to the app window so it can't open behind it.
    if let Some(window) = app.get_webview_window("main") {
        dialog = dialog.set_parent(&window);
    }
    if let Some(name) = file_name {
        // Suggested name only; the user still picks (or edits) the destination.
        let name: String = name
            .chars()
            .map(|c| {
                if r#"<>:"/\|?*"#.contains(c) || c.is_control() {
                    '_'
                } else {
                    c
                }
            })
            .collect();
        dialog = dialog.set_file_name(name.trim());
    }
    let file = match purpose.as_str() {
        "import_audio" => {
            dialog
                .add_filter(
                    "Audio",
                    &["wav", "flac", "mp3", "m4a", "ogg", "opus", "aac", "aiff"],
                )
                .pick_file()
                .await
        }
        "import_model" => {
            dialog
                .add_filter("Model archive", &["zip", "tar", "gz", "tgz", "xz"])
                .pick_file()
                .await
        }
        "restore" | "legacy_import" => dialog.pick_file().await,
        "backup" | "export" => dialog.save_file().await,
        _ => return Err(anyhow::anyhow!("Invalid file purpose").into()),
    };
    let Some(file) = file else {
        return Ok(json!({"cancelled":true}));
    };
    host.broker
        .grants
        .lock()
        .await
        .add(file.path().to_path_buf(), &purpose)
        .map_err(Into::into)
}

#[tauri::command]
pub async fn oauth_begin(
    host: tauri::State<'_, Host>,
    request: Value,
) -> Result<Value, NativeError> {
    if host.prefs.lock().await.value.updates.privacy_mode {
        return Err(anyhow::anyhow!("Privacy mode blocks OAuth network access").into());
    }
    host.broker
        .request("oauth.begin", request)
        .await
        .map_err(Into::into)
}

#[tauri::command]
pub async fn oauth_cancel(host: tauri::State<'_, Host>) -> Result<Value, NativeError> {
    host.broker.oauth.cancel(None).await.map_err(Into::into)
}

#[tauri::command]
pub async fn vault_prompt(
    app: tauri::AppHandle,
    host: tauri::State<'_, Host>,
    secret_ref: String,
    label: String,
) -> Result<Value, NativeError> {
    // Window handle as an integer so it can cross into the blocking thread; 0 means no parent.
    #[cfg(windows)]
    let parent = app
        .get_webview_window("main")
        .and_then(|window| window.hwnd().ok())
        .map_or(0, |hwnd| hwnd.0 as isize);
    #[cfg(not(windows))]
    let parent = {
        let _ = app;
        0
    };
    let value =
        tauri::async_runtime::spawn_blocking(move || crate::secure_prompt::prompt(&label, parent))
            .await
            .map_err(anyhow::Error::from)??;
    if let Some(value) = value {
        host.broker.vault.store(&secret_ref, value.as_str())?;
        Ok(json!({"secret_ref":secret_ref,"stored":true}))
    } else {
        Ok(json!({"cancelled":true}))
    }
}

#[tauri::command]
pub async fn vault_delete(
    host: tauri::State<'_, Host>,
    secret_ref: String,
) -> Result<Value, NativeError> {
    host.broker.vault.delete(&secret_ref)?;
    Ok(json!({"deleted":true}))
}

#[tauri::command]
pub async fn vault_status(
    host: tauri::State<'_, Host>,
    secret_ref: String,
) -> Result<Value, NativeError> {
    match host.broker.vault.resolve(&secret_ref) {
        Ok(_) => Ok(json!({"configured":true})),
        Err(_) => Ok(json!({"configured":false})),
    }
}

fn is_numeric_ipv4_label(label: &str) -> bool {
    if label.is_empty() {
        return false;
    }
    if let Some(hex) = label
        .strip_prefix("0x")
        .or_else(|| label.strip_prefix("0X"))
    {
        !hex.is_empty() && hex.chars().all(|c| c.is_ascii_hexdigit())
    } else {
        label.chars().all(|c| c.is_ascii_digit())
    }
}

/// Validates an external HTTPS URL for `external_open`.
/// Rejects localhost, single-label hosts, and all IP literals (IPv4, IPv6, and numeric/hex/octal
/// dotted-quad or integer forms).
pub fn validate_openable_external_url(raw: &str) -> Result<url::Url> {
    let parsed = native_host::validate_external_https(raw)?;
    let host = parsed.host().context("URL host missing")?;
    let domain = match host {
        url::Host::Domain(domain) => domain,
        url::Host::Ipv4(_) | url::Host::Ipv6(_) => {
            anyhow::bail!("IP literal browser link rejected");
        }
    };
    let trimmed = domain.trim_end_matches('.');
    if trimmed.eq_ignore_ascii_case("localhost")
        || trimmed.to_ascii_lowercase().ends_with(".localhost")
        || !trimmed.contains('.')
    {
        anyhow::bail!("local/private browser link rejected");
    }
    // Defense in depth: reject numeric/hex/octal IPv4-like hostnames even if a parser treats
    // them as domains, and reject anything parsing as an IpAddr.
    if trimmed.parse::<std::net::IpAddr>().is_ok() || trimmed.split('.').all(is_numeric_ipv4_label)
    {
        anyhow::bail!("IP literal browser link rejected");
    }
    Ok(parsed)
}

#[tauri::command]
pub fn external_open(url: String) -> Result<Value, NativeError> {
    let parsed = validate_openable_external_url(&url)?;
    webbrowser::open(parsed.as_str()).map_err(anyhow::Error::from)?;
    Ok(json!({"opened":true}))
}

#[tauri::command]
pub fn clipboard_share(app: tauri::AppHandle, request: Value) -> Result<Value, NativeError> {
    let text = request["text"].as_str().context("share text required")?;
    ensure!(
        text.len() <= 4 * 1024 * 1024,
        "clipboard text exceeds bound"
    );
    app.clipboard()
        .write_text(text)
        .map_err(anyhow::Error::from)?;
    if request["operation"] == "mailto" {
        let recipients = request["recipients"]
            .as_array()
            .map(|a| a.iter().filter_map(Value::as_str).collect::<Vec<_>>())
            .unwrap_or_default();
        ensure!(
            recipients
                .iter()
                .all(|r| !r.contains(['\r', '\n', '?', '#', ':', '/']) && r.contains('@')),
            "invalid mail recipients"
        );
        let subject = request["subject"].as_str().unwrap_or("Meeting minutes");
        ensure!(!subject.contains(['\r', '\n']), "invalid mail subject");
        let mut body = text.to_owned();
        let mut draft;
        loop {
            let query = url::form_urlencoded::Serializer::new(String::new())
                .append_pair("subject", subject)
                .append_pair("body", &body)
                .finish();
            draft = format!("mailto:{}?{}", recipients.join(","), query);
            if draft.len() <= 1800 || body.is_empty() {
                break;
            }
            body.pop();
        }
        ensure!(
            draft.len() <= 1800,
            "recipient/subject URL exceeds conservative mail limit"
        );
        webbrowser::open(&draft).map_err(anyhow::Error::from)?;
        Ok(json!({
            "copied": true,
            "opened": true,
            "shortened": body != text,
            "warning": "Full minutes are on the clipboard; mail clients have different draft limits."
        }))
    } else {
        ensure!(
            request["operation"] == "copy",
            "invalid clipboard operation"
        );
        Ok(json!({"copied":true}))
    }
}

#[cfg(test)]
mod tests {
    use super::validate_openable_external_url;

    #[test]
    fn allows_public_https_domains() {
        assert!(validate_openable_external_url("https://github.com/org/repo").is_ok());
        assert!(validate_openable_external_url("https://docs.example.org/path?a=1").is_ok());
    }

    #[test]
    fn rejects_ip_literals_in_all_forms() {
        let rejected = [
            "https://127.0.0.1/",
            "https://127.0.0.1:8443/path",
            "https://192.168.1.1/",
            "https://10.0.0.1/",
            "https://169.254.169.254/latest/meta-data/",
            "https://0.0.0.0/",
            "https://8.8.8.8/",
            "https://[::1]/",
            "https://[fe80::1]/",
            "https://[::ffff:127.0.0.1]/",
            "https://2130706433/",       // decimal IPv4 for 127.0.0.1
            "https://0x7f000001/",       // hex IPv4 for 127.0.0.1
            "https://0x7f.0x0.0x0.0x1/", // dotted hex IPv4
            "https://0177.0.0.1/",       // octal IPv4
            "https://017700000001/",     // single octal IPv4
            "https://127.1/",            // short-form IPv4
            "https://localhost/",
            "https://sub.localhost/",
            "https://intranet/",
            "http://github.com/",
            "https://user:pass@github.com/",
        ];
        for url in rejected {
            assert!(
                validate_openable_external_url(url).is_err(),
                "expected URL to be rejected: {url}"
            );
        }
    }
}
