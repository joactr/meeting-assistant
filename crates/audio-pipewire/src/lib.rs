//! Experimental, untested PipeWire/WirePlumber native node capture.
use anyhow::Result;
use audio_core::*;
use std::{path::PathBuf, sync::Arc};
pub struct PipeWireBackend {
    helper: PathBuf,
}
impl PipeWireBackend {
    pub fn new(helper: PathBuf) -> Self {
        Self { helper }
    }
}
impl CaptureBackend for PipeWireBackend {
    fn devices(&self) -> Result<Vec<Device>> {
        audio_core::helper::devices(
            &self.helper,
            "PipeWire unavailable: start PipeWire and WirePlumber; select a microphone or sink monitor explicitly",
        )
    }
    fn start(
        &self,
        key: &str,
        kind: SourceKind,
        ring: Arc<Ring>,
    ) -> Result<Box<dyn CaptureStream>> {
        audio_core::helper::start(&self.helper, key, kind, ring)
    }
}
