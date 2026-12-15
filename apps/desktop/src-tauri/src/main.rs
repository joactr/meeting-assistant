#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod commands;
mod engine_lifecycle;
mod host;
mod secure_prompt;
mod shutdown_updater;
mod window_tray;

use host::Host;
use std::sync::atomic::Ordering;
use tauri::Manager;

fn main() {
    let args: Vec<String> = std::env::args().collect();
    #[cfg(unix)]
    if args.get(1).map(String::as_str) == Some("--engine-supervisor") {
        if let Err(error) = native_host::supervisor::unix_watchdog() {
            eprintln!("{error}");
            std::process::exit(1)
        }
        return;
    }
    if args.get(1).map(String::as_str) == Some("--native-acceptance") {
        let result = native_host::acceptance::run(&args[2..]);
        match result {
            Ok(value) => {
                println!("{value}");
                return;
            }
            Err(e) => {
                eprintln!("{e}");
                std::process::exit(1)
            }
        }
    }
    let app = tauri::Builder::default()
        .plugin(tauri_plugin_single_instance::init(|app, _, _| {
            if let Some(window) = app.get_webview_window("main") {
                let _ = window.show();
                let _ = window.set_focus();
            }
        }))
        .plugin(tauri_plugin_updater::Builder::new().build())
        .plugin(tauri_plugin_notification::init())
        .plugin(tauri_plugin_clipboard_manager::init())
        .invoke_handler(tauri::generate_handler![
            commands::engine_request,
            commands::audio_devices,
            commands::audio_test_start,
            commands::audio_test_stop,
            commands::audio_calibrate,
            commands::native_preferences_get,
            commands::native_preferences_set,
            commands::media_playback,
            commands::file_grant,
            commands::oauth_begin,
            commands::oauth_cancel,
            commands::vault_prompt,
            commands::vault_delete,
            commands::vault_status,
            commands::external_open,
            commands::clipboard_share,
            shutdown_updater::prepare_exit,
            shutdown_updater::force_exit,
            shutdown_updater::update_check,
            shutdown_updater::update_install
        ])
        .setup(|app| engine_lifecycle::configure(app).map_err(Into::into))
        .on_window_event(|window, event| {
            let app = window.app_handle();
            if matches!(
                event,
                tauri::WindowEvent::Moved(_)
                    | tauri::WindowEvent::Resized(_)
                    | tauri::WindowEvent::ScaleFactorChanged { .. }
            ) {
                window_tray::persist_geometry(app.clone());
            }
            if matches!(event, tauri::WindowEvent::Focused(true)) {
                let app = app.clone();
                tauri::async_runtime::spawn(async move {
                    shutdown_updater::automatic_update_check(app, true).await;
                });
            }
            if let tauri::WindowEvent::CloseRequested { api, .. } = event {
                api.prevent_close();
                let app = app.clone();
                tauri::async_runtime::spawn(async move {
                    let tray = app.state::<Host>().prefs.lock().await.value.tray_enabled;
                    if tray {
                        if let Some(window) = app.get_webview_window("main") {
                            let _ = window.hide();
                        }
                    } else {
                        shutdown_updater::request_quit(app).await;
                    }
                });
            }
        })
        .build(tauri::generate_context!())
        .expect("native application setup failed");
    app.run(|app, event| {
        if let tauri::RunEvent::ExitRequested { api, .. } = event {
            if !app.state::<Host>().safe_exit.load(Ordering::Acquire) {
                api.prevent_exit();
                let app = app.clone();
                tauri::async_runtime::spawn(shutdown_updater::request_quit(app));
            }
        }
    });
}
