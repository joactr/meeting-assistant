//! Window geometry, theme/preferences application, and system tray integration.
use crate::{host::Host, shutdown_updater::request_quit};
use anyhow::{Context, Result};
use native_host::preferences::Preferences;
use serde_json::json;
use std::{sync::atomic::Ordering, time::Duration};
use tauri::{Emitter, Manager};

/// `geometry` restores the saved window size and position; only startup does that. Later
/// preference writes (tab choice, theme) must not snap a maximized or resized window back.
pub fn apply_preferences(
    app: &tauri::AppHandle,
    prefs: &Preferences,
    geometry: bool,
) -> Result<()> {
    let window = app
        .get_webview_window("main")
        .context("main window missing")?;
    window.set_always_on_top(prefs.always_on_top)?;
    if geometry {
        restore_geometry(&window, prefs)?;
    }
    window.set_theme(match prefs.theme.as_str() {
        "light" => Some(tauri::Theme::Light),
        "dark" => Some(tauri::Theme::Dark),
        _ => None,
    })?;
    if let Some(tray) = app.tray_by_id("status") {
        tray.set_visible(prefs.tray_enabled)?;
    }
    Ok(())
}

fn restore_geometry(window: &tauri::WebviewWindow, prefs: &Preferences) -> Result<()> {
    window.set_size(tauri::LogicalSize::new(
        prefs.window.width,
        prefs.window.height,
    ))?;
    // Position is stored in physical desktop pixels: logical coordinates are per-monitor on
    // mixed-DPI setups and land off-screen when the window starts on a different monitor.
    if let (Some(x), Some(y)) = (prefs.window.x, prefs.window.y) {
        let (x, y) = (x as i32, y as i32);
        // Title bar must be on a connected monitor, else keep the default centred placement.
        let visible = window.available_monitors()?.iter().any(|monitor| {
            let (origin, size) = (monitor.position(), monitor.size());
            let (grab_x, grab_y) = (x + 100, y + 16);
            grab_x >= origin.x
                && grab_y >= origin.y
                && grab_x < origin.x + size.width as i32
                && grab_y < origin.y + size.height as i32
        });
        if visible {
            window.set_position(tauri::PhysicalPosition::new(x, y))?;
        }
    }
    Ok(())
}

fn tray_icon() -> tauri::image::Image<'static> {
    let mut pixels = vec![0u8; 32 * 32 * 4];
    for x in 3..29 {
        let height = 3 + ((x * 7) % 11);
        for y in 16 - height..16 + height {
            let offset = (y * 32 + x) * 4;
            pixels[offset..offset + 4].copy_from_slice(&[52, 140, 220, 255]);
        }
    }
    tauri::image::Image::new_owned(pixels, 32, 32)
}

pub fn install_tray(app: &tauri::App) -> Result<()> {
    use tauri::menu::{Menu, MenuItem};
    let show = MenuItem::with_id(app, "show", "Show Meeting Assistant", true, None::<&str>)?;
    let quit = MenuItem::with_id(app, "quit", "Quit — preserve meeting", true, None::<&str>)?;
    let menu = Menu::with_items(app, &[&show, &quit])?;
    tauri::tray::TrayIconBuilder::with_id("status")
        .icon(tray_icon())
        .tooltip("Meeting Assistant — not recording")
        .menu(&menu)
        .on_menu_event(|app, event| {
            if event.id.as_ref() == "show" {
                if let Some(window) = app.get_webview_window("main") {
                    let _ = window.show();
                    let _ = window.set_focus();
                }
            } else if event.id.as_ref() == "quit" {
                // Same path as closing the window: the UI flushes drafts, shows blockers and cancels.
                tauri::async_runtime::spawn(request_quit(app.clone()));
            }
        })
        .build(app)?;
    Ok(())
}

pub fn persist_geometry(app: tauri::AppHandle) {
    let revision = app
        .state::<Host>()
        .geometry_revision
        .fetch_add(1, Ordering::AcqRel)
        + 1;
    tauri::async_runtime::spawn(async move {
        tokio::time::sleep(Duration::from_millis(250)).await;
        let host = app.state::<Host>();
        if host.geometry_revision.load(Ordering::Acquire) != revision
            || host.safe_exit.load(Ordering::Acquire)
        {
            return;
        }
        let Some(window) = app.get_webview_window("main") else {
            return;
        };
        if window.is_minimized().unwrap_or(true) || window.is_maximized().unwrap_or(true) {
            return;
        }
        let Ok(scale) = window.scale_factor() else {
            return;
        };
        let (Ok(size), Ok(position)) = (window.inner_size(), window.outer_position()) else {
            return;
        };
        let size = size.to_logical::<f64>(scale);
        // Physical on purpose; see apply_preferences.
        let position = position.cast::<f64>();
        if size.width < 640. || size.height < 400. {
            return;
        }
        let mut store = host.prefs.lock().await;
        let mut value = store.value.clone();
        value.window = native_host::preferences::Window {
            width: size.width,
            height: size.height,
            x: Some(position.x),
            y: Some(position.y),
        };
        if let Err(error) = store.persist(value) {
            let _ = app.emit(
                "engine-event",
                json!({
                    "protocol_version": 1,
                    "type": "native.preferences.error",
                    "data": {"message": error.to_string()}
                }),
            );
        }
    });
}
