//! Experimental, untested macOS 15+ CoreAudio/ScreenCaptureKit helper backend.
use anyhow::Result;
use audio_core::*;
use std::{path::PathBuf, sync::Arc};
pub struct MacBackend {
    helper: PathBuf,
}
impl MacBackend {
    pub fn new(helper: PathBuf) -> Self {
        Self { helper }
    }
}
impl CaptureBackend for MacBackend {
    fn devices(&self) -> Result<Vec<Device>> {
        audio_core::helper::devices(&self.helper, "CoreAudio enumeration/permission failed")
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
