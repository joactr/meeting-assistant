//! WebSocket event relay state machine and URI builder shared by the desktop host and E2E tests.
use serde_json::Value;

#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct RelayState {
    pub after: u64,
    pub workspace_epoch: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum RelayAction {
    /// Emit the event to the UI and continue reading with the updated state.
    Emit { next: RelayState },
    /// Emit the resync frame to the UI, reset the replay cursor/epoch, and reconnect.
    Resync { next: RelayState },
    /// Malformed or unsupported frame: drop connection and reconnect with the current state.
    Disconnect,
}

/// Build the `/api/v1/events` WebSocket URI for the given port and relay state.
pub fn events_ws_uri(http_port: u16, state: &RelayState) -> String {
    let mut url = url::Url::parse(&format!("ws://127.0.0.1:{http_port}/api/v1/events"))
        .expect("static localhost events URL");
    {
        let mut pairs = url.query_pairs_mut();
        pairs.append_pair("after_seq", &state.after.to_string());
        if let Some(epoch) = state.workspace_epoch.as_deref() {
            if !epoch.is_empty() {
                pairs.append_pair("workspace_epoch", epoch);
            }
        }
    }
    url.into()
}

/// Pure event-frame transition for the engine WebSocket relay.
pub fn process_relay_frame(text: &str, state: &RelayState) -> RelayAction {
    if text.len() > 1_048_576 {
        return RelayAction::Disconnect;
    }
    let Ok(event) = serde_json::from_str::<Value>(text) else {
        return RelayAction::Disconnect;
    };
    if event["protocol_version"] != 1 || !event["type"].is_string() {
        return RelayAction::Disconnect;
    }
    let frame_epoch = event["workspace_epoch"]
        .as_str()
        .filter(|s| !s.is_empty())
        .map(str::to_owned);
    if event["type"].as_str() == Some("resync_required") {
        let Some(watermark) = event["watermark"].as_u64() else {
            return RelayAction::Disconnect;
        };
        let next_epoch = frame_epoch.or_else(|| state.workspace_epoch.clone());
        return RelayAction::Resync {
            next: RelayState {
                after: watermark,
                workspace_epoch: next_epoch,
            },
        };
    }
    let epoch_changed = match (&state.workspace_epoch, &frame_epoch) {
        (Some(prev), Some(curr)) => prev != curr,
        _ => false,
    };
    let next_epoch = frame_epoch.or_else(|| state.workspace_epoch.clone());
    let next_after = if epoch_changed {
        // Epoch changed mid-stream: reset cursor to this frame's seq (or 0 for ephemeral).
        event["seq"].as_u64().unwrap_or(0)
    } else {
        match event["seq"].as_u64() {
            Some(seq) if seq > 0 => state.after.max(seq),
            _ => state.after,
        }
    };
    RelayAction::Emit {
        next: RelayState {
            after: next_after,
            workspace_epoch: next_epoch,
        },
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn relay_advances_cursor_and_tracks_epoch_on_normal_events() {
        let state = RelayState {
            after: 10,
            workspace_epoch: None,
        };
        let frame =
            r#"{"protocol_version":1,"type":"meetings.updated","seq":42,"workspace_epoch":"ep-1"}"#;
        let expected = RelayState {
            after: 42,
            workspace_epoch: Some("ep-1".into()),
        };
        assert_eq!(
            process_relay_frame(frame, &state),
            RelayAction::Emit {
                next: expected.clone()
            }
        );
        // Ephemeral or seq=0 events leave cursor and epoch untouched.
        let ephemeral = r#"{"protocol_version":1,"type":"transcript.interim","seq":0}"#;
        assert_eq!(
            process_relay_frame(ephemeral, &expected),
            RelayAction::Emit { next: expected }
        );
    }

    #[test]
    fn relay_resets_cursor_on_epoch_change_even_without_resync_frame() {
        let state = RelayState {
            after: 150,
            workspace_epoch: Some("ep-1".into()),
        };
        let frame = r#"{"protocol_version":1,"type":"workspace.restored","seq":3,"workspace_epoch":"ep-2"}"#;
        assert_eq!(
            process_relay_frame(frame, &state),
            RelayAction::Emit {
                next: RelayState {
                    after: 3,
                    workspace_epoch: Some("ep-2".into()),
                }
            }
        );
    }

    #[test]
    fn relay_resets_cursor_and_updates_epoch_on_resync_required() {
        let state = RelayState {
            after: 150,
            workspace_epoch: Some("ep-1".into()),
        };
        let replaced = r#"{"protocol_version":1,"type":"resync_required","watermark":7,"reason":"workspace_replaced","workspace_epoch":"ep-2"}"#;
        assert_eq!(
            process_relay_frame(replaced, &state),
            RelayAction::Resync {
                next: RelayState {
                    after: 7,
                    workspace_epoch: Some("ep-2".into()),
                }
            }
        );

        // Legacy frame without workspace_epoch keeps existing behavior.
        let legacy = r#"{"protocol_version":1,"type":"resync_required","watermark":500,"reason":"retention_gap"}"#;
        assert_eq!(
            process_relay_frame(
                legacy,
                &RelayState {
                    after: 12,
                    workspace_epoch: None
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
    fn events_ws_uri_encodes_after_and_optional_epoch() {
        assert_eq!(
            events_ws_uri(
                8123,
                &RelayState {
                    after: 42,
                    workspace_epoch: None,
                }
            ),
            "ws://127.0.0.1:8123/api/v1/events?after_seq=42"
        );
        assert_eq!(
            events_ws_uri(
                8123,
                &RelayState {
                    after: 7,
                    workspace_epoch: Some("ep-2".into()),
                }
            ),
            "ws://127.0.0.1:8123/api/v1/events?after_seq=7&workspace_epoch=ep-2"
        );
    }
}
