//! Capture epochs, bounded DSP queues, native media and explicit boundary acknowledgements.
use anyhow::{bail, ensure, Result};
use audio_core::{CaptureBackend, CaptureStream, ClockMap, Resampler, Ring, SourceKind};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::{
    collections::HashMap,
    future::Future,
    path::PathBuf,
    pin::Pin,
    sync::{
        atomic::{AtomicBool, Ordering},
        mpsc, Arc,
    },
    thread::{self, JoinHandle},
    time::{Duration, Instant},
};
use tokio::io::AsyncWriteExt;
type EchoReferences = Arc<std::sync::Mutex<std::collections::VecDeque<(u64, [f32; 480])>>>;
const STARTUP_READY_TIMEOUT: Duration = Duration::from_secs(15);
const HANDOFF_BARRIER_TIMEOUT: Duration = Duration::from_secs(10);

pub(crate) trait EngineEndpoint: Send + Sync {
    fn post(
        &self,
        operation: &str,
        payload: Value,
    ) -> Pin<Box<dyn Future<Output = Result<Value>> + Send + '_>>;
}

impl EngineEndpoint for crate::supervisor::Engine {
    fn post(
        &self,
        operation: &str,
        payload: Value,
    ) -> Pin<Box<dyn Future<Output = Result<Value>> + Send + '_>> {
        let operation = operation.to_owned();
        Box::pin(async move { self.internal(&operation, &payload).await })
    }
}

#[derive(Debug, Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Source {
    pub source_index: u32,
    pub source_id: String,
    pub device_key: String,
    pub kind: SourceKind,
}
#[derive(Clone, Deserialize)]
pub struct Start {
    pub meeting_id: String,
    pub capture_epoch: u64,
    pub sources: Vec<Source>,
    #[serde(default)]
    pub recording: bool,
    #[serde(default = "default_cap")]
    pub media_cap_bytes: u64,
    #[serde(default)]
    pub vad: dsp::VadConfig,
    #[serde(default)]
    pub denoise: bool,
    #[serde(default)]
    pub aec: bool,
    pub calibration: Option<dsp::Calibration>,
}
fn default_cap() -> u64 {
    10 * 1024 * 1024 * 1024
}
#[derive(Debug, Clone, Serialize)]
pub struct Boundary {
    pub source_index: u32,
    pub sequence: u64,
    pub capture_epoch: u64,
    pub committed_media: Vec<native_media::Commit>,
}
#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) enum CaptureState {
    Starting,
    Running,
    Paused,
    Failed { error: String },
    Stopping,
    Stopped,
}

impl CaptureState {
    fn name(&self) -> &'static str {
        match self {
            Self::Starting => "Starting",
            Self::Running => "Running",
            Self::Paused => "Paused",
            Self::Failed { .. } => "Failed",
            Self::Stopping => "Stopping",
            Self::Stopped => "Stopped",
        }
    }
}

impl std::fmt::Display for CaptureState {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::Failed { error } => write!(f, "Failed({error})"),
            other => f.write_str(other.name()),
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) enum TransitionEvent {
    Start,
    Started,
    Pause,
    Resume,
    Fail(String),
    Stop,
    Stopped,
}

impl std::fmt::Display for TransitionEvent {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::Start => f.write_str("Start"),
            Self::Started => f.write_str("Started"),
            Self::Pause => f.write_str("Pause"),
            Self::Resume => f.write_str("Resume"),
            Self::Fail(error) => write!(f, "Fail({error})"),
            Self::Stop => f.write_str("Stop"),
            Self::Stopped => f.write_str("Stopped"),
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct InvalidStateTransition {
    pub scope: &'static str,
    pub from: CaptureState,
    pub event: TransitionEvent,
}

impl std::fmt::Display for InvalidStateTransition {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(
            f,
            "illegal {} state transition from {} on {}",
            self.scope, self.from, self.event
        )
    }
}

impl std::error::Error for InvalidStateTransition {}

pub(crate) fn transition_state(
    scope: &'static str,
    current: &CaptureState,
    event: TransitionEvent,
) -> std::result::Result<CaptureState, InvalidStateTransition> {
    use CaptureState as S;
    use TransitionEvent as E;
    match (current, event) {
        (S::Stopped, E::Start) => Ok(S::Starting),
        (S::Starting, E::Started) => Ok(S::Running),
        (S::Starting, E::Fail(error))
        | (S::Running, E::Fail(error))
        | (S::Paused, E::Fail(error))
        | (S::Stopping, E::Fail(error)) => Ok(S::Failed { error }),
        (S::Starting, E::Stop)
        | (S::Running, E::Stop)
        | (S::Paused, E::Stop)
        | (S::Failed { .. }, E::Stop) => Ok(S::Stopping),
        (S::Running, E::Pause) | (S::Paused, E::Pause) | (S::Failed { .. }, E::Pause) => {
            Ok(S::Paused)
        }
        (S::Running, E::Resume) | (S::Paused, E::Resume) | (S::Failed { .. }, E::Resume) => {
            Ok(S::Running)
        }
        (S::Stopping, E::Stopped) => Ok(S::Stopped),
        (from, event) => Err(InvalidStateTransition {
            scope,
            from: from.clone(),
            event,
        }),
    }
}

enum SourceLifecycle {
    Starting,
    Running {
        stream: Box<dyn CaptureStream>,
    },
    Paused,
    Failed {
        error: String,
    },
    Stopping {
        stream: Option<Box<dyn CaptureStream>>,
    },
    Stopped,
}

impl SourceLifecycle {
    fn state(&self) -> CaptureState {
        match self {
            Self::Starting => CaptureState::Starting,
            Self::Running { .. } => CaptureState::Running,
            Self::Paused => CaptureState::Paused,
            Self::Failed { error } => CaptureState::Failed {
                error: error.clone(),
            },
            Self::Stopping { .. } => CaptureState::Stopping,
            Self::Stopped => CaptureState::Stopped,
        }
    }

    fn is_idle(&self) -> bool {
        !matches!(self, Self::Running { .. })
    }

    fn stop_active_stream(&mut self) {
        match self {
            Self::Running { stream } => {
                let _ = stream.stop();
            }
            Self::Stopping { stream } => {
                if let Some(mut s) = stream.take() {
                    let _ = s.stop();
                }
            }
            _ => {}
        }
    }

    fn mark_started(
        &mut self,
        stream: Box<dyn CaptureStream>,
    ) -> std::result::Result<(), InvalidStateTransition> {
        let _ = transition_state("source", &self.state(), TransitionEvent::Started)?;
        *self = Self::Running { stream };
        Ok(())
    }

    fn mark_paused(&mut self) -> std::result::Result<(), InvalidStateTransition> {
        let _ = transition_state("source", &self.state(), TransitionEvent::Pause)?;
        self.stop_active_stream();
        *self = Self::Paused;
        Ok(())
    }

    fn mark_resumed(
        &mut self,
        stream: Box<dyn CaptureStream>,
    ) -> std::result::Result<(), InvalidStateTransition> {
        let _ = transition_state("source", &self.state(), TransitionEvent::Resume)?;
        self.stop_active_stream();
        *self = Self::Running { stream };
        Ok(())
    }

    fn mark_failed(&mut self, error: String) -> std::result::Result<(), InvalidStateTransition> {
        let _ = transition_state(
            "source",
            &self.state(),
            TransitionEvent::Fail(error.clone()),
        )?;
        self.stop_active_stream();
        *self = Self::Failed { error };
        Ok(())
    }

    fn begin_stopping(&mut self) -> std::result::Result<(), InvalidStateTransition> {
        let _ = transition_state("source", &self.state(), TransitionEvent::Stop)?;
        let prev = std::mem::replace(self, Self::Stopping { stream: None });
        let mut stream = match prev {
            Self::Running { stream } => Some(stream),
            Self::Stopping { stream } => stream,
            _ => None,
        };
        if let Some(mut s) = stream.take() {
            let _ = s.stop();
        }
        *self = Self::Stopping { stream: None };
        Ok(())
    }

    fn mark_stopped(&mut self) -> std::result::Result<(), InvalidStateTransition> {
        let _ = transition_state("source", &self.state(), TransitionEvent::Stopped)?;
        self.stop_active_stream();
        *self = Self::Stopped;
        Ok(())
    }
}

enum Control {
    Pause(mpsc::Sender<Result<Boundary>>),
    Resume(u64, mpsc::Sender<Result<Boundary>>),
    Stop(mpsc::Sender<Result<Boundary>>),
}
struct Runner {
    source: Source,
    state: CaptureState,
    tx: mpsc::Sender<Control>,
    cancel: Arc<AtomicBool>,
    join: Option<JoinHandle<Result<Boundary>>>,
    preserved_commits: Arc<std::sync::Mutex<Vec<native_media::Commit>>>,
}
struct ActiveSession {
    config: Start,
    origin: Instant,
    packets: tokio::sync::mpsc::Sender<Vec<u8>>,
    engine: Arc<dyn EngineEndpoint>,
    references: EchoReferences,
}
pub struct Capture {
    backend: Arc<dyn CaptureBackend>,
    media_root: PathBuf,
    resource_root: PathBuf,
    events: crate::Events,
    runners: HashMap<u32, Runner>,
    session: Option<ActiveSession>,
    state: CaptureState,
    pub meeting_id: Option<String>,
    test: Option<Test>,
    network: Option<tokio::task::JoinHandle<Result<()>>>,
    pub active: bool,
    calibration: Option<crate::calibration::Session>,
    startup_timeout: Duration,
}
struct Test {
    stream: Box<dyn CaptureStream>,
    cancel: Arc<AtomicBool>,
    join: Option<JoinHandle<()>>,
}
impl Capture {
    pub fn new(
        backend: Arc<dyn CaptureBackend>,
        media_root: PathBuf,
        resource_root: PathBuf,
        events: crate::Events,
    ) -> Self {
        Self {
            backend,
            media_root,
            resource_root,
            events,
            runners: HashMap::new(),
            session: None,
            state: CaptureState::Stopped,
            meeting_id: None,
            test: None,
            network: None,
            active: false,
            calibration: None,
            startup_timeout: STARTUP_READY_TIMEOUT,
        }
    }
    fn transition_session(&mut self, event: TransitionEvent) -> Result<()> {
        let next = transition_state("session", &self.state, event)?;
        self.active = matches!(next, CaptureState::Running | CaptureState::Paused);
        self.state = next;
        Ok(())
    }
    pub fn devices(&self) -> Result<Vec<audio_core::Device>> {
        self.backend.devices()
    }
    pub fn test_start(&mut self, key: &str) -> Result<Value> {
        ensure!(
            !self.active,
            "audio test unavailable during meeting capture"
        );
        self.test_stop()?;
        let device = self
            .backend
            .devices()?
            .into_iter()
            .find(|d| d.key == key)
            .ok_or_else(|| {
                anyhow::anyhow!("selected audio test endpoint is missing; reselect explicitly")
            })?;
        let ring = Ring::new();
        let stream = self.backend.start(key, device.kind, ring.clone())?;
        let cancel = Arc::new(AtomicBool::new(false));
        let stop = cancel.clone();
        let events = self.events.clone();
        let id = uuid::Uuid::new_v4().to_string();
        let lease = id.clone();
        let join = thread::spawn(move || {
            let mut count = 0;
            while !stop.load(Ordering::Acquire) {
                while let Some(block) = ring.queue.pop() {
                    count += 1;
                    if count % 5 == 0 {
                        let s = &block.samples[..block.frames];
                        (events)(
                            "native.audio.level",
                            json!({"lease_id":lease,"rms":dsp::rms(s),"peak":s.iter().fold(0f32,|a,x|a.max(x.abs()))}),
                        );
                    }
                }
                thread::sleep(Duration::from_millis(5));
            }
        });
        self.test = Some(Test {
            stream,
            cancel,
            join: Some(join),
        });
        Ok(json!({"lease_id":id,"state":"active"}))
    }
    pub fn test_stop(&mut self) -> Result<Value> {
        if let Some(mut test) = self.test.take() {
            let stop_result = test.stream.stop();
            test.cancel.store(true, Ordering::Release);
            if let Some(join) = test.join.take() {
                let _ = join.join();
            }
            stop_result?;
        }
        Ok(json!({"state":"stopped"}))
    }
    pub async fn calibrate(
        &mut self,
        mic_key: String,
        system_key: String,
        seconds: u64,
    ) -> Result<Value> {
        ensure!(
            !self.active,
            "calibration unavailable during meeting capture"
        );
        self.test_stop()?;
        let backend = self.backend.clone();
        let session = tokio::task::spawn_blocking(move || {
            crate::calibration::measure(backend, mic_key, system_key, seconds)
        })
        .await??;
        let result = serde_json::to_value(&session.value)?;
        (self.events)("native.audio.calibration", result.clone());
        self.calibration = Some(session);
        Ok(result)
    }
    pub async fn start(
        &mut self,
        mut config: Start,
        engine: Arc<crate::supervisor::Engine>,
    ) -> Result<Value> {
        ensure!(
            !self.active && self.runners.is_empty(),
            "capture already active"
        );
        self.test_stop()?;
        ensure!(
            config.capture_epoch > 0 && !config.sources.is_empty() && config.sources.len() <= 2,
            "invalid capture source plan"
        );
        if config.aec {
            let measured = self.calibration.as_ref().ok_or_else(|| {
                anyhow::anyhow!("AEC requires a real endpoint calibration in this session")
            })?;
            ensure!(
                measured.value.passed
                    && measured.measured_at.elapsed() < Duration::from_secs(86400)
                    && config
                        .sources
                        .iter()
                        .any(|s| s.kind == SourceKind::Mic && s.device_key == measured.mic_key)
                    && config.sources.iter().any(
                        |s| s.kind == SourceKind::System && s.device_key == measured.system_key
                    ),
                "AEC calibration failed, expired or belongs to a different endpoint pair"
            );
            config.calibration = Some(measured.value.clone());
        } else {
            config.calibration = None;
        }
        ensure!(
            !config.aec || config.sources.iter().any(|s| s.kind == SourceKind::System),
            "AEC requires an actively synchronized system reference"
        );
        self.transition_session(TransitionEvent::Start)?;
        let references = Arc::new(std::sync::Mutex::new(std::collections::VecDeque::<(
            u64,
            [f32; 480],
        )>::with_capacity(200)));
        // Never feed native replay back into capture. The caller pauses playback first.
        let mut socket =
            match tokio::net::TcpStream::connect(("127.0.0.1", engine.ready.audio_port)).await {
                Ok(socket) => socket,
                Err(error) => {
                    let _ = self.stop();
                    return Err(error.into());
                }
            };
        if let Err(error) = socket.set_nodelay(true) {
            let _ = self.stop();
            return Err(error.into());
        }
        let token_bytes = match hex::decode(engine.token()) {
            Ok(bytes) => bytes,
            Err(error) => {
                let _ = self.stop();
                return Err(error.into());
            }
        };
        if let Err(error) = socket.write_all(&token_bytes).await {
            let _ = self.stop();
            return Err(error.into());
        }
        let (tx, mut rx) = tokio::sync::mpsc::channel::<Vec<u8>>(1500 * config.sources.len());
        let (events, meeting_id) = (self.events.clone(), config.meeting_id.clone());
        self.network = Some(tokio::spawn(async move {
            while let Some(frame) = rx.recv().await {
                // The engine watchdog kills a loop stalled for 10 s; shorter stalls only queue audio.
                match tokio::time::timeout(Duration::from_secs(10), socket.write_all(&frame)).await
                {
                    Ok(Ok(())) => {}
                    Ok(Err(error)) => return Err(error.into()),
                    Err(error) => {
                        (events)(
                            "native.capture.error",
                            json!({"meeting_id":meeting_id,"code":"audio_transport_timeout","message":"Audio transport stalled; capture stopped with a visible gap"}),
                        );
                        return Err(error.into());
                    }
                }
            }
            socket.shutdown().await?;
            Ok(())
        }));
        let origin = Instant::now();
        let endpoint: Arc<dyn EngineEndpoint> = engine;
        self.session = Some(ActiveSession {
            config: config.clone(),
            origin,
            packets: tx.clone(),
            engine: endpoint.clone(),
            references: references.clone(),
        });
        for source in &config.sources {
            let result = self.spawn_source(
                source.clone(),
                config.clone(),
                origin,
                tx.clone(),
                endpoint.clone(),
                references.clone(),
            );
            match result {
                Ok(runner) => {
                    self.runners.insert(source.source_index, runner);
                }
                Err(error) => {
                    let _ = self.stop();
                    return Err(error);
                }
            }
        }
        drop(tx);
        self.transition_session(TransitionEvent::Started)?;
        self.meeting_id = Some(config.meeting_id.clone());
        Ok(json!({"state":"active","capture_epoch":config.capture_epoch,"sources":config.sources}))
    }
    fn spawn_source(
        &self,
        source: Source,
        config: Start,
        origin: Instant,
        packets: tokio::sync::mpsc::Sender<Vec<u8>>,
        engine: Arc<dyn EngineEndpoint>,
        references: EchoReferences,
    ) -> Result<Runner> {
        let backend = self.backend.clone();
        let media_root = self.media_root.clone();
        let resources = self.resource_root.clone();
        let events = self.events.clone();
        let (tx, rx) = mpsc::channel();
        let (ready_tx, ready_rx) = mpsc::sync_channel(1);
        let cancel = Arc::new(AtomicBool::new(false));
        let runner_cancel = cancel.clone();
        let preserved_commits = Arc::new(std::sync::Mutex::new(Vec::<native_media::Commit>::new()));
        let runner_commits = preserved_commits.clone();
        let runtime = tokio::runtime::Handle::current();
        let monotonic_origin =
            audio_core::monotonic_ns().saturating_sub(origin.elapsed().as_nanos() as u64);
        let library = resources.join("dsp").join(if cfg!(windows) {
            "speexdsp.dll"
        } else if cfg!(target_os = "macos") {
            "libspeexdsp.dylib"
        } else {
            "libspeexdsp.so.1"
        });
        let mut speex = if source.kind == SourceKind::Mic && (config.denoise || config.aec) {
            Some(dsp::speex::Speex::new(
                &library,
                config.denoise,
                if config.aec {
                    config.calibration.clone()
                } else {
                    None
                },
            )?)
        } else {
            None
        };
        let (failed, failed_meeting, source_index) = (
            events.clone(),
            config.meeting_id.clone(),
            source.source_index,
        );
        let source_meta = source.clone();
        let join = thread::Builder::new()
            .name(format!("audio-dsp-{}", source.source_index))
            .spawn(move || {
                let result = (move || -> Result<Boundary> {
                    let model = resources.join("dsp/silero_vad.onnx");
                    let detector: Box<dyn dsp::Probability> = match dsp::silero::Silero::load(&model)
                    {
                        Ok(s) => Box::new(s),
                        Err(e) => {
                            (events)(
                                "native.dsp.mode",
                                json!({"source_index":source.source_index,"mode":"energy_fallback_rms_0.01","reason":e.to_string()}),
                            );
                            Box::new(dsp::EnergyGate)
                        }
                    };
                    let mut vad = dsp::Segmenter::new(config.vad.clone(), detector)?;
                    let mut downsample = Resampler::new(48000, 16000)?;
                    let mut speech = Vec::with_capacity(512);
                    let mut clock = ClockMap::new(48000);
                    let mut epoch = config.capture_epoch;
                    let mut sequence = 0u64;
                    let mut packet = Vec::<f32>::with_capacity(960);
                    let mut packet_ns = 0u64;
                    let mut commits = Vec::<native_media::Commit>::new();
                    let mut writer = if config.recording {
                        let mut w = native_media::SegmentWriter::new(
                            media_root,
                            config.meeting_id.clone(),
                            source.source_id.clone(),
                            0,
                            config.media_cap_bytes,
                        )?;
                        w.source_kind = Some(
                            if source.kind == SourceKind::Mic {
                                "mic"
                            } else {
                                "system"
                            }
                            .into(),
                        );
                        Some(w)
                    } else {
                        None
                    };
                    let mut meter_count = 0u64;
                    let mut lifecycle = SourceLifecycle::Starting;
                    let mut pending_control: Option<Control> = None;
                    let mut need_vad_origin = true;
                    let mut vad_clock = VadClock::default();
                    let mut media_cap_notified = false;
                    let mut last_partial = Instant::now();
                    let ring = Ring::new();
                    if runner_cancel.load(Ordering::Acquire) {
                        let _ = lifecycle.mark_failed("capture startup cancelled".into());
                        let _ = ready_tx.send(Err("capture startup cancelled".into()));
                        bail!("capture startup cancelled");
                    }
                    match backend.start(
                        &source.device_key,
                        source.kind.clone(),
                        ring.clone(),
                    ) {
                        Ok(mut s) => {
                            if runner_cancel.load(Ordering::Acquire) {
                                let _ = s.stop();
                                let _ = lifecycle.mark_failed("capture startup cancelled".into());
                                let _ = ready_tx.send(Err("capture startup cancelled".into()));
                                bail!("capture startup cancelled");
                            }
                            lifecycle.mark_started(s)?;
                            let _ = ready_tx.send(Ok(()));
                        }
                        Err(e) => {
                            let _ = lifecycle.mark_failed(e.to_string());
                            let _ = ready_tx.send(Err(e.to_string()));
                            return Err(e);
                        }
                    }
                    let mut in_flight_utterances: Vec<mpsc::Receiver<()>> = Vec::new();
                    let record_commit = |commit: native_media::Commit,
                                         commits: &mut Vec<native_media::Commit>| {
                        if let Ok(mut shared) = runner_commits.lock() {
                            shared.push(commit.clone());
                        }
                        commits.push(commit);
                    };
                    let flush_media_segment =
                        |writer: &mut Option<native_media::SegmentWriter>,
                         commits: &mut Vec<native_media::Commit>,
                         notify_engine: bool|
                         -> Result<()> {
                            if let Some(w) = writer.as_mut() {
                                if let Some(commit) = w.flush()? {
                                    if notify_engine {
                                        let metadata = serde_json::to_value(&commit)?;
                                        let e = engine.clone();
                                        let notify = events.clone();
                                        runtime.spawn(async move {
                                            if let Err(error) =
                                                e.post("media.commit", metadata).await
                                            {
                                                notify(
                                                    "native.media.catalog_error",
                                                    json!({"message":error.to_string(),"recoverable_sidecar":true}),
                                                );
                                            }
                                        });
                                    }
                                    record_commit(commit, commits);
                                }
                            }
                            Ok(())
                        };
                    // Common preservation path used by transport/error exits so retained audio
                    // is always drained and flushed to disk regardless of transport health.
                    let preserve_on_exit = |lifecycle: &mut SourceLifecycle,
                                            clock: &mut ClockMap,
                                            writer: &mut Option<native_media::SegmentWriter>,
                                            commits: &mut Vec<native_media::Commit>| {
                        lifecycle.stop_active_stream();
                        while let Some(block) = ring.queue.pop() {
                            let observed = block.monotonic_ns.saturating_sub(monotonic_origin);
                            let (start, reset) =
                                clock.observe(block.hardware_position, observed);
                            if reset {
                                let _ = flush_media_segment(writer, commits, true);
                            }
                            if let Some(w) = writer.as_mut() {
                                w.position(start);
                                if let Ok(flushed) = w.push(&block.samples[..block.frames]) {
                                    for commit in flushed {
                                        let metadata =
                                            serde_json::to_value(&commit).unwrap_or(Value::Null);
                                        let e = engine.clone();
                                        runtime.spawn(async move {
                                            let _ = e.post("media.commit", metadata).await;
                                        });
                                        record_commit(commit, commits);
                                    }
                                }
                            }
                        }
                        let _ = flush_media_segment(writer, commits, true);
                    };
                    #[allow(clippy::too_many_arguments)]
                    let process_block = |block: audio_core::AudioBlock,
                                             epoch: u64,
                                             lifecycle: &mut SourceLifecycle,
                                             clock: &mut ClockMap,
                                             writer: &mut Option<native_media::SegmentWriter>,
                                             commits: &mut Vec<native_media::Commit>,
                                             need_vad_origin: &mut bool,
                                             packet: &mut Vec<f32>,
                                             packet_ns: &mut u64,
                                             sequence: &mut u64,
                                             vad: &mut dsp::Segmenter,
                                             vad_clock: &mut VadClock,
                                             in_flight_utterances: &mut Vec<mpsc::Receiver<()>>,
                                             media_cap_notified: &mut bool,
                                             speex: &mut Option<dsp::speex::Speex>,
                                             speech: &mut Vec<f32>,
                                             downsample: &mut Resampler,
                                             last_partial: &mut Instant,
                                             meter_count: &mut u64|
                     -> Result<()> {
                        let observed = block.monotonic_ns.saturating_sub(monotonic_origin);
                        let (start, reset) = clock.observe(block.hardware_position, observed);
                        // A clock reset splices unrelated audio: finish the open utterance and
                        // flush the open media segment on the old clock before re-anchoring.
                        if reset {
                            *need_vad_origin = true;
                            if !packet.is_empty() {
                                *sequence += 1;
                                if let Err(err) = send_packet(
                                    &packets, &source, epoch, *sequence, *packet_ns, packet,
                                ) {
                                    preserve_on_exit(lifecycle, clock, writer, commits);
                                    return Err(err);
                                }
                                packet.clear();
                            }
                            for utterance in vad.flush() {
                                in_flight_utterances.push(submit_utterance(
                                    &runtime,
                                    &engine,
                                    &events,
                                    &config.meeting_id,
                                    source.source_index,
                                    epoch,
                                    vad_clock.map(utterance.start_sample),
                                    &utterance,
                                    "clock_reset",
                                ));
                            }
                            flush_media_segment(writer, commits, true)?;
                        }
                        if *need_vad_origin {
                            vad.reset(start.saturating_mul(16_000) / 1_000_000_000);
                            *need_vad_origin = false;
                        }
                        vad_clock.observe(start, vad.cursor());
                        if reset || block.discontinuity {
                            (events)(
                                "native.capture.discontinuity",
                                json!({"meeting_id":config.meeting_id,"source_index":source.source_index,"start_ns":start.to_string(),"reason":"clock_reset"}),
                            );
                        }
                        if source.kind == SourceKind::System && block.frames == 480 {
                            let mut reference = references
                                .lock()
                                .map_err(|_| anyhow::anyhow!("reference queue poisoned"))?;
                            if reference.len() == 200 {
                                reference.pop_front();
                            }
                            reference.push_back((start, block.samples));
                        }
                        let raw = &block.samples[..block.frames];
                        if let Some(w) = writer.as_mut() {
                            w.position(start);
                            for commit in w.push(raw)? {
                                let metadata = serde_json::to_value(&commit)?;
                                let e = engine.clone();
                                let notify = events.clone();
                                runtime.spawn(async move {
                                    if let Err(error) = e.post("media.commit", metadata).await {
                                        notify(
                                            "native.media.catalog_error",
                                            json!({"message":error.to_string(),"recoverable_sidecar":true}),
                                        );
                                    }
                                });
                                record_commit(commit, commits);
                            }
                            if w.capped && !*media_cap_notified {
                                *media_cap_notified = true;
                                (events)(
                                    "native.media.cap",
                                    json!({"meeting_id":config.meeting_id,"source_index":source.source_index,"message":"Media cap reached; new audio no longer retained"}),
                                );
                            }
                        }
                        let mut processed = block.samples;
                        // Raw media above is independent from optional processed branch.
                        if let Some(processor) = speex.as_mut() {
                            if block.frames == 480 {
                                let calibrated_delay = config
                                    .calibration
                                    .as_ref()
                                    .map(|c| c.delay_samples as u64 * 1_000_000_000 / 48000)
                                    .unwrap_or(0);
                                let target = start.saturating_sub(calibrated_delay);
                                let reference = if config.aec {
                                    let reference = references.lock().map_err(|_| {
                                        anyhow::anyhow!("reference queue poisoned")
                                    })?;
                                    reference
                                        .iter()
                                        .min_by_key(|(time, _)| time.abs_diff(target))
                                        .filter(|(time, _)| time.abs_diff(target) < 15_000_000)
                                        .map(|(_, samples)| *samples)
                                } else {
                                    None
                                };
                                if let Err(error) = processor.process(
                                    &mut processed,
                                    reference.as_ref(),
                                    ((clock.ratio - 1.) * 1_000_000.) as f32,
                                ) {
                                    let message = error.to_string();
                                    processor.calibration = None;
                                    (events)(
                                        "native.dsp.warning",
                                        json!({
                                            "meeting_id": config.meeting_id,
                                            "source_id": source.source_id,
                                            "source_index": source.source_index,
                                            "aec_enabled": false,
                                            "message": message,
                                            "reason": error.to_string(),
                                        }),
                                    );
                                    processor.process(&mut processed, None, 0.)?;
                                }
                            }
                        }
                        let samples = &processed[..block.frames];
                        // Packets first: the engine slices utterances out of packets it has already received.
                        for (i, &sample) in samples.iter().enumerate() {
                            if packet.is_empty() {
                                *packet_ns = start + i as u64 * 1_000_000_000 / 48000;
                            }
                            packet.push(sample);
                            if packet.len() == 960 {
                                *sequence += 1;
                                if let Err(err) = send_packet(
                                    &packets, &source, epoch, *sequence, *packet_ns, packet,
                                ) {
                                    preserve_on_exit(lifecycle, clock, writer, commits);
                                    return Err(err);
                                }
                                packet.clear();
                            }
                        }
                        speech.clear();
                        downsample.process(samples, speech);
                        for utterance in vad.push(speech) {
                            in_flight_utterances.push(submit_utterance(
                                &runtime,
                                &engine,
                                &events,
                                &config.meeting_id,
                                source.source_index,
                                epoch,
                                vad_clock.map(utterance.start_sample),
                                &utterance,
                                "vad",
                            ));
                        }
                        // Live caption of the speech still open: once it is a second long, then every second.
                        if let Some((open_start, open_len)) = vad.open() {
                            if open_len >= 16000 && last_partial.elapsed() >= Duration::from_secs(1)
                            {
                                *last_partial = Instant::now();
                                submit_partial(
                                    &runtime,
                                    &engine,
                                    source.source_index,
                                    epoch,
                                    vad_clock.map(open_start),
                                    open_len,
                                );
                            }
                        }
                        *meter_count += 1;
                        if (*meter_count).is_multiple_of(5) {
                            (events)(
                                "native.audio.level",
                                json!({"meeting_id":config.meeting_id,"source_index":source.source_index,"source_kind":source.kind,"rms":dsp::rms(raw),"peak":raw.iter().fold(0f32,|a,x|a.max(x.abs()))}),
                            );
                        }
                        Ok(())
                    };

                    loop {
                        in_flight_utterances
                            .retain(|done_rx| matches!(done_rx.try_recv(), Err(mpsc::TryRecvError::Empty)));
                        if runner_cancel.load(Ordering::Acquire) {
                            let _ = lifecycle.begin_stopping();
                            preserve_on_exit(&mut lifecycle, &mut clock, &mut writer, &mut commits);
                            let _ = lifecycle.mark_stopped();
                            return Ok(Boundary {
                                source_index: source.source_index,
                                sequence,
                                capture_epoch: epoch,
                                committed_media: commits,
                            });
                        }
                        // A stream that already failed reports it again on stop; the buffered audio must still be flushed.
                        if pending_control.is_none() {
                            match rx.try_recv() {
                                Ok(ctrl) => {
                                    match &ctrl {
                                        Control::Pause(_) => {
                                            lifecycle.stop_active_stream();
                                        }
                                        Control::Stop(_) => {
                                            let _ = lifecycle.begin_stopping();
                                        }
                                        Control::Resume(_, _) => {}
                                    }
                                    pending_control = Some(ctrl);
                                }
                                Err(mpsc::TryRecvError::Empty) => {}
                                Err(mpsc::TryRecvError::Disconnected) => {
                                    let _ = lifecycle.begin_stopping();
                                    preserve_on_exit(&mut lifecycle, &mut clock, &mut writer, &mut commits);
                                    let _ = lifecycle.mark_stopped();
                                    return Ok(Boundary {
                                        source_index: source.source_index,
                                        sequence,
                                        capture_epoch: epoch,
                                        committed_media: commits,
                                    });
                                }
                            }
                        }
                        if matches!(pending_control, Some(Control::Resume(_, _))) {
                            if let Some(Control::Resume(new_epoch, ack)) = pending_control.take() {
                                let was_running = matches!(lifecycle, SourceLifecycle::Running { .. });
                                let reply = if was_running && new_epoch == epoch {
                                    Ok(())
                                } else if new_epoch <= epoch {
                                    Err(anyhow::anyhow!("resume requires a new epoch"))
                                } else {
                                    // Validate that resuming from the current state is legal before
                                    // draining or touching the backend.
                                    match transition_state(
                                        "source",
                                        &lifecycle.state(),
                                        TransitionEvent::Resume,
                                    ) {
                                        Err(err) => Err(err.into()),
                                        Ok(_) => {
                                            // If already running on an older epoch (e.g. partial resume
                                            // retry), drain/re-anchor to the newly requested epoch.
                                            if was_running {
                                                lifecycle.stop_active_stream();
                                                while let Some(block) = ring.queue.pop() {
                                                    process_block(
                                                        block,
                                                        epoch,
                                                        &mut lifecycle,
                                                        &mut clock,
                                                        &mut writer,
                                                        &mut commits,
                                                        &mut need_vad_origin,
                                                        &mut packet,
                                                        &mut packet_ns,
                                                        &mut sequence,
                                                        &mut vad,
                                                        &mut vad_clock,
                                                        &mut in_flight_utterances,
                                                        &mut media_cap_notified,
                                                        &mut speex,
                                                        &mut speech,
                                                        &mut downsample,
                                                        &mut last_partial,
                                                        &mut meter_count,
                                                    )?;
                                                }
                                                if !packet.is_empty() {
                                                    sequence += 1;
                                                    if let Err(err) = send_packet(
                                                        &packets, &source, epoch, sequence, packet_ns,
                                                        &packet,
                                                    ) {
                                                        let _ = lifecycle.mark_failed(err.to_string());
                                                        preserve_on_exit(
                                                            &mut lifecycle,
                                                            &mut clock,
                                                            &mut writer,
                                                            &mut commits,
                                                        );
                                                        return Err(err);
                                                    }
                                                    packet.clear();
                                                }
                                                speech.clear();
                                                downsample.finish(&mut speech);
                                                for utterance in
                                                    vad.push(&speech).into_iter().chain(vad.flush())
                                                {
                                                    in_flight_utterances.push(submit_utterance(
                                                        &runtime,
                                                        &engine,
                                                        &events,
                                                        &config.meeting_id,
                                                        source.source_index,
                                                        epoch,
                                                        vad_clock.map(utterance.start_sample),
                                                        &utterance,
                                                        "epoch_advance",
                                                    ));
                                                }
                                                flush_media_segment(&mut writer, &mut commits, true)?;
                                                await_utterance_barrier(
                                                    &mut in_flight_utterances,
                                                    HANDOFF_BARRIER_TIMEOUT,
                                                    &events,
                                                    &config.meeting_id,
                                                    source.source_index,
                                                );
                                                lifecycle.mark_paused()?;
                                            }
                                            match backend.start(
                                                &source.device_key,
                                                source.kind.clone(),
                                                ring.clone(),
                                            ) {
                                                Ok(s) => {
                                                    epoch = new_epoch;
                                                    need_vad_origin = true;
                                                    downsample = Resampler::new(48000, 16000)?;
                                                    clock = ClockMap::new(48000);
                                                    lifecycle.mark_resumed(s)?;
                                                    Ok(())
                                                }
                                                Err(e) => {
                                                    let _ = lifecycle.mark_failed(e.to_string());
                                                    Err(e)
                                                }
                                            }
                                        }
                                    }
                                };
                                let _ = ack.send(reply.map(|()| Boundary {
                                    source_index: source.source_index,
                                    sequence,
                                    capture_epoch: epoch,
                                    committed_media: vec![],
                                }));
                            }
                        }
                        while let Some(block) = ring.queue.pop() {
                            process_block(
                                block,
                                epoch,
                                &mut lifecycle,
                                &mut clock,
                                &mut writer,
                                &mut commits,
                                &mut need_vad_origin,
                                &mut packet,
                                &mut packet_ns,
                                &mut sequence,
                                &mut vad,
                                &mut vad_clock,
                                &mut in_flight_utterances,
                                &mut media_cap_notified,
                                &mut speex,
                                &mut speech,
                                &mut downsample,
                                &mut last_partial,
                                &mut meter_count,
                            )?;
                        }
                        if ring.overflow.swap(false, Ordering::AcqRel) {
                            let _ = lifecycle
                                .mark_failed("endpoint_changed_or_bounded_ring_overflow".into());
                            let lost = json!({"meeting_id":config.meeting_id,"source_index":source.source_index,"state":"lost","start_ms":packet_ns/1_000_000,"reason":"source_lost"});
                            (events)(
                                "native.capture.source_lost",
                                json!({"meeting_id":config.meeting_id,"source_index":source.source_index,"state":"lost","reason":"endpoint_changed_or_bounded_ring_overflow","dropped_frames":ring.dropped_frames.load(Ordering::Relaxed).to_string()}),
                            );
                            let e = engine.clone();
                            runtime.spawn(async move {
                                let _ = e.post("capture.source_event", lost).await;
                            });
                        }
                        if let Some(control) = pending_control.take() {
                            let (stop, ack) = match control {
                                Control::Pause(ack) => (false, ack),
                                Control::Stop(ack) => (true, ack),
                                Control::Resume(_, _) => unreachable!(),
                            };
                            if !packet.is_empty() {
                                sequence += 1;
                                if let Err(err) = send_packet(
                                    &packets, &source, epoch, sequence, packet_ns, &packet,
                                ) {
                                    let _ = lifecycle.mark_failed(err.to_string());
                                    preserve_on_exit(&mut lifecycle, &mut clock, &mut writer, &mut commits);
                                    return Err(err);
                                }
                                packet.clear();
                            }
                            speech.clear();
                            downsample.finish(&mut speech);
                            for utterance in vad.push(&speech).into_iter().chain(vad.flush()) {
                                in_flight_utterances.push(submit_utterance(
                                    &runtime,
                                    &engine,
                                    &events,
                                    &config.meeting_id,
                                    source.source_index,
                                    epoch,
                                    vad_clock.map(utterance.start_sample),
                                    &utterance,
                                    if stop { "stop" } else { "pause" },
                                ));
                            }
                            flush_media_segment(&mut writer, &mut commits, true)?;
                            // Contract 2 barrier: wait for every pending capture.utterance HTTP
                            // handoff to receive an engine response before acknowledging Pause/Stop.
                            await_utterance_barrier(
                                &mut in_flight_utterances,
                                HANDOFF_BARRIER_TIMEOUT,
                                &events,
                                &config.meeting_id,
                                source.source_index,
                            );
                            let boundary = Boundary {
                                source_index: source.source_index,
                                sequence,
                                capture_epoch: epoch,
                                committed_media: commits.clone(),
                            };
                            if stop {
                                let _ = lifecycle.mark_stopped();
                                let _ = ack.send(Ok(boundary.clone()));
                                return Ok(boundary);
                            }
                            lifecycle.mark_paused()?;
                            let _ = ack.send(Ok(boundary));
                        }
                        if packets.is_closed() {
                            let _ = lifecycle.mark_failed("engine audio transport closed".into());
                            preserve_on_exit(&mut lifecycle, &mut clock, &mut writer, &mut commits);
                            bail!("engine audio transport closed; source stopped with visible interruption");
                        }
                        thread::sleep(Duration::from_millis(if lifecycle.is_idle() { 10 } else { 2 }));
                    }
                })();
                if let Err(error) = &result {
                    failed(
                        "native.capture.error",
                        json!({"meeting_id":failed_meeting,"source_index":source_index,"code":"source_stopped","message":error.to_string()}),
                    );
                }
                result
            })?;
        match ready_rx.recv_timeout(self.startup_timeout) {
            Ok(Ok(())) => Ok(Runner {
                source: source_meta,
                state: CaptureState::Running,
                tx,
                cancel,
                join: Some(join),
                preserved_commits,
            }),
            Ok(Err(e)) => {
                cancel.store(true, Ordering::Release);
                drop(tx);
                let _ = join.join();
                Err(anyhow::anyhow!(e))
            }
            Err(e) => {
                cancel.store(true, Ordering::Release);
                drop(tx);
                // Detach-join with a background reaper if backend.start is blocked beyond
                // timeout, or join immediately if it already saw cancellation.
                thread::spawn(move || {
                    let _ = join.join();
                });
                Err(e.into())
            }
        }
    }
    pub fn pause(&mut self) -> Result<Value> {
        let next_state = transition_state("session", &self.state, TransitionEvent::Pause)?;
        let response = self.control(false, None)?;
        self.state = next_state;
        self.active = matches!(self.state, CaptureState::Running | CaptureState::Paused);
        Ok(response)
    }
    pub fn resume(&mut self, epoch: u64) -> Result<Value> {
        let next_state = transition_state("session", &self.state, TransitionEvent::Resume)?;
        let response = self.control(false, Some(epoch))?;
        self.state = next_state;
        self.active = matches!(self.state, CaptureState::Running | CaptureState::Paused);
        Ok(response)
    }
    fn control(&mut self, stop: bool, epoch: Option<u64>) -> Result<Value> {
        let mut boundaries = vec![];
        let mut failed_sources = vec![];
        let indices: Vec<u32> = self.runners.keys().copied().collect();
        for index in indices {
            let (tx, rx) = mpsc::channel();
            let control = if stop {
                Control::Stop(tx)
            } else if let Some(epoch) = epoch {
                Control::Resume(epoch, tx)
            } else {
                Control::Pause(tx)
            };
            let reply = {
                let runner = self.runners.get(&index).unwrap();
                match runner.tx.send(control) {
                    Ok(()) => rx.recv_timeout(Duration::from_secs(15)),
                    Err(_) => Err(mpsc::RecvTimeoutError::Disconnected),
                }
            };
            match reply {
                Ok(Ok(boundary)) => {
                    if let Some(runner) = self.runners.get_mut(&index) {
                        let event = if stop {
                            TransitionEvent::Stop
                        } else if epoch.is_some() {
                            TransitionEvent::Resume
                        } else {
                            TransitionEvent::Pause
                        };
                        if let Ok(next) = transition_state("source", &runner.state, event) {
                            runner.state = next;
                        }
                        if stop {
                            if let Ok(stopped) =
                                transition_state("source", &runner.state, TransitionEvent::Stopped)
                            {
                                runner.state = stopped;
                            }
                        }
                    }
                    boundaries.push(boundary);
                }
                Ok(Err(err)) => {
                    if let Some(runner) = self.runners.get_mut(&index) {
                        if let Ok(failed) = transition_state(
                            "source",
                            &runner.state,
                            TransitionEvent::Fail(err.to_string()),
                        ) {
                            runner.state = failed;
                        }
                    }
                    if epoch.is_some() {
                        let source = &self.runners.get(&index).unwrap().source;
                        failed_sources.push(json!({
                            "source_index": source.source_index,
                            "source_id": source.source_id,
                            "error": err.to_string(),
                        }));
                    } else {
                        return Err(err);
                    }
                }
                Err(mpsc::RecvTimeoutError::Disconnected) => {
                    if let Some(runner) = self.runners.get_mut(&index) {
                        if let Ok(failed) = transition_state(
                            "source",
                            &runner.state,
                            TransitionEvent::Fail("source runner disconnected".into()),
                        ) {
                            runner.state = failed;
                        }
                    }
                    if let Some(new_epoch) = epoch {
                        // Contract 3: recreate disconnected/terminated runners from retained
                        // source specs on resume retry, or report explicit per-source failure.
                        let source = self.runners.get(&index).unwrap().source.clone();
                        if let Some(mut old) = self.runners.remove(&index) {
                            old.cancel.store(true, Ordering::Release);
                            if let Some(join) = old.join.take() {
                                let _ = join.join();
                            }
                        }
                        let recreated = if let Some(session) = self.session.as_ref() {
                            let mut cfg = session.config.clone();
                            cfg.capture_epoch = new_epoch;
                            self.spawn_source(
                                source.clone(),
                                cfg,
                                session.origin,
                                session.packets.clone(),
                                session.engine.clone(),
                                session.references.clone(),
                            )
                        } else {
                            Err(anyhow::anyhow!("capture session metadata unavailable"))
                        };
                        match recreated {
                            Ok(runner) => {
                                self.runners.insert(index, runner);
                                boundaries.push(Boundary {
                                    source_index: source.source_index,
                                    sequence: 0,
                                    capture_epoch: new_epoch,
                                    committed_media: vec![],
                                });
                            }
                            Err(err) => {
                                failed_sources.push(json!({
                                    "source_index": source.source_index,
                                    "source_id": source.source_id,
                                    "error": err.to_string(),
                                }));
                            }
                        }
                    } else {
                        // A runner that exited early (e.g. transport error) still preserved its
                        // flushed media commits in `preserved_commits`; surface them on Pause/Stop.
                        if let Some(runner) = self.runners.get(&index) {
                            let committed = runner
                                .preserved_commits
                                .lock()
                                .map(|c| c.clone())
                                .unwrap_or_default();
                            if !committed.is_empty() {
                                boundaries.push(Boundary {
                                    source_index: runner.source.source_index,
                                    sequence: 0,
                                    capture_epoch: self
                                        .session
                                        .as_ref()
                                        .map(|s| s.config.capture_epoch)
                                        .unwrap_or(0),
                                    committed_media: committed,
                                });
                            }
                        }
                    }
                }
                Err(error) => return Err(error.into()),
            }
        }
        anyhow::ensure!(
            epoch.is_none() || !boundaries.is_empty() || self.runners.is_empty(),
            "no capture source could be resumed"
        );
        if let (Some(new_epoch), Some(session)) = (epoch, self.session.as_mut()) {
            session.config.capture_epoch = new_epoch;
        }
        let mut response = json!({
            "state": if stop { "stopped" } else if epoch.is_some() { "active" } else { "paused" },
            "boundaries": boundaries,
            "boundary_sequences": boundaries
                .iter()
                .map(|b| (b.source_index.to_string(), json!(b.sequence)))
                .collect::<serde_json::Map<String, Value>>(),
        });
        if epoch.is_some() {
            response["failed_sources"] = json!(failed_sources);
        }
        Ok(response)
    }
    pub fn stop(&mut self) -> Result<Value> {
        if self.state == CaptureState::Stopped && self.runners.is_empty() {
            self.active = false;
            self.session = None;
            return Ok(json!({"state":"stopped","boundaries":[],"boundary_sequences":{}}));
        }
        if self.state != CaptureState::Stopped {
            let _ = self.transition_session(TransitionEvent::Stop);
        }
        if self.runners.is_empty() {
            if self.state == CaptureState::Stopping {
                let _ = self.transition_session(TransitionEvent::Stopped);
            } else {
                self.state = CaptureState::Stopped;
                self.active = false;
            }
            self.session = None;
            self.meeting_id = None;
            return Ok(json!({"state":"stopped","boundaries":[],"boundary_sequences":{}}));
        }
        let result = self.control(true, None);
        for (_, mut runner) in self.runners.drain() {
            runner.cancel.store(true, Ordering::Release);
            if let Some(join) = runner.join.take() {
                let _ = join.join();
            }
        }
        self.session = None;
        if self.state == CaptureState::Stopping {
            let _ = self.transition_session(TransitionEvent::Stopped);
        } else {
            self.state = CaptureState::Stopped;
            self.active = false;
        }
        self.meeting_id = None;
        result
    }
}
/// The VAD counts resampled 16 kHz samples while packets carry the frame clock; the two can differ
/// by resampler rounding and are re-anchored at a reset. The engine slices utterances by packet
/// time, so map VAD positions onto the packet clock at every block.
#[derive(Default)]
struct VadClock {
    drift: i64,
}
impl VadClock {
    /// `start_ns`: packet clock time of the block about to be pushed; `cursor`: the VAD's next sample.
    fn observe(&mut self, start_ns: u64, cursor: u64) {
        self.drift = (start_ns.saturating_mul(16_000) / 1_000_000_000) as i64 - cursor as i64;
    }
    fn map(&self, vad_sample: u64) -> u64 {
        vad_sample.saturating_add_signed(self.drift)
    }
}
/// Hands one utterance to the engine. If the request fails (timeout, engine busy or rejecting),
/// the speech is reported as a timeline gap so the hole is visible in the transcript.
/// Returns a completion receiver that fires once the HTTP handoff has settled.
#[allow(clippy::too_many_arguments)]
fn submit_utterance(
    runtime: &tokio::runtime::Handle,
    engine: &Arc<dyn EngineEndpoint>,
    events: &crate::Events,
    meeting_id: &str,
    source_index: u32,
    epoch: u64,
    start_sample: u64,
    utterance: &dsp::Utterance,
    flush_reason: &str,
) -> mpsc::Receiver<()> {
    let (start_ms, end_ms) = (
        start_sample / 16,
        (start_sample + utterance.samples.len() as u64) / 16,
    );
    let metadata = json!({"meeting_id":meeting_id,"source_index":source_index,"capture_epoch":epoch,"start_sample":start_sample,"start_ms":start_ms,"end_ms":end_ms,"true_speech_samples":utterance.true_speech_samples,"flush_reason":flush_reason});
    let gap = json!({"meeting_id":meeting_id,"source_index":source_index,"start_ms":start_ms,"end_ms":end_ms});
    let (engine, events) = (engine.clone(), events.clone());
    let meeting_id = meeting_id.to_owned();
    let (done_tx, done_rx) = mpsc::sync_channel(1);
    runtime.spawn(async move {
        if let Err(error) = engine.post("capture.utterance", metadata).await {
            let _ = engine.post("capture.gap", gap).await;
            events(
                "native.capture.error",
                json!({"meeting_id":meeting_id,"source_index":source_index,"code":"utterance_rejected","message":error.to_string(),"retryable":true}),
            );
        }
        let _ = done_tx.send(());
    });
    done_rx
}

/// Waits for every in-flight `capture.utterance` HTTP handoff to settle, bounded by `timeout`.
/// Emits a warning event if the barrier times out so any lost final speech is observable.
fn await_utterance_barrier(
    pending: &mut Vec<mpsc::Receiver<()>>,
    timeout: Duration,
    events: &crate::Events,
    meeting_id: &str,
    source_index: u32,
) {
    if pending.is_empty() {
        return;
    }
    let deadline = Instant::now() + timeout;
    let mut timed_out = 0usize;
    for rx in pending.drain(..) {
        let remaining = deadline.saturating_duration_since(Instant::now());
        if remaining.is_zero() {
            if rx.try_recv().is_err() {
                timed_out += 1;
            }
            continue;
        }
        if matches!(
            rx.recv_timeout(remaining),
            Err(mpsc::RecvTimeoutError::Timeout)
        ) {
            timed_out += 1;
        }
    }
    if timed_out > 0 {
        events(
            "native.capture.error",
            json!({
                "meeting_id": meeting_id,
                "source_index": source_index,
                "code": "utterance_handoff_timeout",
                "message": format!("Timed out waiting for {timed_out} final utterance handoff(s) before boundary acknowledgement"),
                "retryable": true,
            }),
        );
    }
}
fn submit_partial(
    runtime: &tokio::runtime::Handle,
    engine: &Arc<dyn EngineEndpoint>,
    source_index: u32,
    epoch: u64,
    start_sample: u64,
    samples: usize,
) {
    let metadata = json!({"source_index":source_index,"capture_epoch":epoch,"start_sample":start_sample,"start_ms":start_sample/16,"end_ms":(start_sample+samples as u64)/16});
    let engine = engine.clone();
    runtime.spawn(async move {
        let _ = engine.post("capture.partial", metadata).await;
    });
}
fn send_packet(
    tx: &tokio::sync::mpsc::Sender<Vec<u8>>,
    source: &Source,
    epoch: u64,
    sequence: u64,
    start: u64,
    samples: &[f32],
) -> Result<()> {
    let header = worker_protocol::PcmHeader {
        sequence,
        capture_epoch: epoch,
        source_index: source.source_index,
        sample_rate: 48000,
        channels: 1,
        frame_count: samples.len() as u32,
        start_monotonic_ns: start,
    };
    let mut out = Vec::with_capacity(48 + samples.len() * 4);
    header.encode(samples, &mut out)?;
    tx.try_send(out).map_err(|_| {
        anyhow::anyhow!(
            "bounded 30-second audio backlog full: source paused; explicit timeline gap required"
        )
    })?;
    Ok(())
}
#[cfg(test)]
mod tests {
    use super::*;

    /// A 500 ppm fast device with ~1 ms timestamp jitter plus a device position restart: every
    /// utterance must start where the packets carrying that audio say it does, otherwise the
    /// engine rejects it (`audio_range_missing`) or slices the wrong audio.
    #[test]
    fn utterances_stay_on_the_packet_clock_under_drift_jitter_and_clock_reset() {
        let mut clock = ClockMap::new(48000);
        let mut vad =
            dsp::Segmenter::new(dsp::VadConfig::default(), Box::new(dsp::EnergyGate)).unwrap();
        let mut downsample = Resampler::new(48000, 16000).unwrap();
        let mut vad_clock = VadClock::default();
        let mut need_origin = true;
        let (mut frame, mut utterances) = (0u64, 0);
        let mut speech = Vec::new();
        // (VAD cursor, packet clock ns) at the start of every block since the last reset.
        let mut blocks: Vec<(u64, u64)> = Vec::new();
        for block in 0..12_000u64 {
            if block == 6_000 {
                frame = 0; // device restarted its position counter
            }
            let jitter = (block * 7919 % 2001) * 1_000; // 0–2 ms, deterministic
            let ns = 10_000_000 + block * 480 * 1_000_000_000 / 48_024 + jitter; // 500 ppm fast
            let (start, reset) = clock.observe(frame, ns);
            if reset {
                need_origin = true;
            }
            if need_origin {
                vad.reset(start * 16_000 / 1_000_000_000);
                blocks.clear();
                need_origin = false;
            }
            vad_clock.observe(start, vad.cursor());
            blocks.push((vad.cursor(), start));
            let tone = (block / 100) % 5 == 0; // 1 s of speech every 5 s
            let samples: Vec<f32> = (0..480)
                .map(|i| {
                    if tone {
                        0.5 * ((i as f32) * 0.3).sin()
                    } else {
                        0.
                    }
                })
                .collect();
            speech.clear();
            downsample.process(&samples, &mut speech);
            for utterance in vad.push(&speech) {
                let &(cursor, packet_ns) = blocks
                    .iter()
                    .rev()
                    .find(|(cursor, _)| *cursor <= utterance.start_sample)
                    .unwrap();
                let carried_ns =
                    packet_ns + (utterance.start_sample - cursor) * 1_000_000_000 / 16_000;
                let mapped_ns = vad_clock.map(utterance.start_sample) * 1_000_000_000 / 16_000;
                assert!(
                    mapped_ns.abs_diff(carried_ns) <= 100_000,
                    "block {block}: utterance starts {mapped_ns} but its audio was sent at {carried_ns}"
                );
                utterances += 1;
            }
            frame += 480;
        }
        assert!(utterances >= 20);
    }

    use std::sync::atomic::AtomicUsize;
    use std::sync::Mutex;

    struct MockStream {
        stopped: Arc<AtomicBool>,
        fail_stop: bool,
        ring: Arc<Ring>,
        on_stop_blocks: Vec<audio_core::AudioBlock>,
    }
    impl CaptureStream for MockStream {
        fn stop(&mut self) -> Result<()> {
            for block in self.on_stop_blocks.drain(..) {
                self.ring.push(block);
            }
            self.stopped.store(true, Ordering::Release);
            if self.fail_stop {
                bail!("mock device unplugged");
            }
            Ok(())
        }
    }

    #[derive(Default)]
    struct MockBackendState {
        fail_keys: Vec<String>,
        delay_start_ms: u64,
        rings: Vec<Arc<Ring>>,
        stops: Vec<Arc<AtomicBool>>,
        fail_stop: bool,
        on_stop_blocks: Vec<audio_core::AudioBlock>,
    }

    struct MockBackend {
        state: Arc<Mutex<MockBackendState>>,
    }
    impl MockBackend {
        fn new() -> (Arc<Self>, Arc<Mutex<MockBackendState>>) {
            let state = Arc::new(Mutex::new(MockBackendState::default()));
            (
                Arc::new(Self {
                    state: state.clone(),
                }),
                state,
            )
        }
    }
    impl CaptureBackend for MockBackend {
        fn devices(&self) -> Result<Vec<audio_core::Device>> {
            Ok(vec![
                audio_core::Device {
                    key: "mock:mic".into(),
                    name: "Mock Mic".into(),
                    kind: SourceKind::Mic,
                    is_default: true,
                    available: true,
                    experimental: false,
                },
                audio_core::Device {
                    key: "mock:sys".into(),
                    name: "Mock Sys".into(),
                    kind: SourceKind::System,
                    is_default: true,
                    available: true,
                    experimental: false,
                },
            ])
        }
        fn start(
            &self,
            key: &str,
            _kind: SourceKind,
            ring: Arc<Ring>,
        ) -> Result<Box<dyn CaptureStream>> {
            let (delay, fail_key, fail_stop, on_stop_blocks) = {
                let mut guard = self.state.lock().unwrap();
                (
                    guard.delay_start_ms,
                    guard.fail_keys.iter().any(|k| k == key),
                    guard.fail_stop,
                    std::mem::take(&mut guard.on_stop_blocks),
                )
            };
            if delay > 0 {
                thread::sleep(Duration::from_millis(delay));
            }
            if fail_key {
                bail!("mock start failed for {key}");
            }
            let stopped = Arc::new(AtomicBool::new(false));
            {
                let mut guard = self.state.lock().unwrap();
                guard.rings.push(ring.clone());
                guard.stops.push(stopped.clone());
            }
            Ok(Box::new(MockStream {
                stopped,
                fail_stop,
                ring,
                on_stop_blocks,
            }))
        }
    }

    struct MockEngine {
        utterance_delay: Duration,
        utterances_settled: Arc<AtomicUsize>,
        calls: Arc<Mutex<Vec<(String, Value)>>>,
    }
    impl MockEngine {
        fn new(utterance_delay: Duration) -> Arc<Self> {
            Arc::new(Self {
                utterance_delay,
                utterances_settled: Arc::new(AtomicUsize::new(0)),
                calls: Arc::new(Mutex::new(Vec::new())),
            })
        }
    }
    impl EngineEndpoint for MockEngine {
        fn post(
            &self,
            operation: &str,
            payload: Value,
        ) -> Pin<Box<dyn Future<Output = Result<Value>> + Send + '_>> {
            let op = operation.to_owned();
            let delay = self.utterance_delay;
            let settled = self.utterances_settled.clone();
            let calls = self.calls.clone();
            Box::pin(async move {
                if op == "capture.utterance" && !delay.is_zero() {
                    tokio::time::sleep(delay).await;
                }
                calls.lock().unwrap().push((op.clone(), payload));
                if op == "capture.utterance" {
                    settled.fetch_add(1, Ordering::AcqRel);
                }
                Ok(json!({"ok": true}))
            })
        }
    }

    fn temp_dir(label: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!("ma-capture-{label}-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(&dir).unwrap();
        dir
    }

    fn noop_events() -> crate::Events {
        Arc::new(|_, _| {})
    }

    fn test_start_config(meeting_id: &str, sources: Vec<Source>, recording: bool) -> Start {
        Start {
            meeting_id: meeting_id.into(),
            capture_epoch: 1,
            sources,
            recording,
            media_cap_bytes: 50 * 1024 * 1024,
            vad: dsp::VadConfig::default(),
            denoise: false,
            aec: false,
            calibration: None,
        }
    }

    fn make_capture_with_session(
        backend: Arc<dyn CaptureBackend>,
        media_root: PathBuf,
        resource_root: PathBuf,
        config: Start,
        engine: Arc<dyn EngineEndpoint>,
        startup_timeout: Duration,
    ) -> (Capture, tokio::sync::mpsc::Receiver<Vec<u8>>) {
        let mut capture = Capture::new(backend, media_root, resource_root, noop_events());
        capture.startup_timeout = startup_timeout;
        let (tx, rx) = tokio::sync::mpsc::channel(1500);
        let references = Arc::new(Mutex::new(std::collections::VecDeque::with_capacity(200)));
        let origin = Instant::now();
        capture.transition_session(TransitionEvent::Start).unwrap();
        capture.session = Some(ActiveSession {
            config: config.clone(),
            origin,
            packets: tx.clone(),
            engine: engine.clone(),
            references: references.clone(),
        });
        for source in &config.sources {
            if let Ok(runner) = capture.spawn_source(
                source.clone(),
                config.clone(),
                origin,
                tx.clone(),
                engine.clone(),
                references.clone(),
            ) {
                capture.runners.insert(source.source_index, runner);
            }
        }
        capture
            .transition_session(TransitionEvent::Started)
            .unwrap();
        capture.meeting_id = Some(config.meeting_id.clone());
        (capture, rx)
    }

    #[test]
    fn test_stop_cancels_consumer_even_when_backend_stop_fails() {
        let (backend, state) = MockBackend::new();
        state.lock().unwrap().fail_stop = true;
        let root = temp_dir("test-stop-fail");
        let mut capture = Capture::new(backend, root.clone(), root.clone(), noop_events());
        capture.test_start("mock:mic").unwrap();
        let err = capture.test_stop().unwrap_err();
        assert!(err.to_string().contains("mock device unplugged"));
        // Consumer was joined and self.test cleared; a second test_stop succeeds cleanly.
        capture.test_stop().unwrap();
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn resume_advances_running_source_to_newer_epoch_and_recreates_terminated_runner() {
        let rt = tokio::runtime::Builder::new_multi_thread()
            .worker_threads(2)
            .enable_all()
            .build()
            .unwrap();
        let _guard = rt.enter();

        let (backend, state) = MockBackend::new();
        let root = temp_dir("resume-epoch");
        let meeting = uuid::Uuid::new_v4().to_string();
        let sources = vec![
            Source {
                source_index: 0,
                source_id: uuid::Uuid::new_v4().to_string(),
                device_key: "mock:mic".into(),
                kind: SourceKind::Mic,
            },
            Source {
                source_index: 1,
                source_id: uuid::Uuid::new_v4().to_string(),
                device_key: "mock:sys".into(),
                kind: SourceKind::System,
            },
        ];
        let engine = MockEngine::new(Duration::ZERO);
        let config = test_start_config(&meeting, sources, false);
        let (mut capture, _rx) = make_capture_with_session(
            backend,
            root.clone(),
            root.clone(),
            config,
            engine,
            Duration::from_secs(5),
        );

        // Pause both, then fail mock:sys on epoch 2 resume so mock:mic advances to epoch 2
        // while mock:sys stays paused.
        capture.pause().unwrap();
        state.lock().unwrap().fail_keys.push("mock:sys".into());
        let partial = capture.resume(2).unwrap();
        assert_eq!(partial["failed_sources"].as_array().unwrap().len(), 1);
        assert_eq!(partial["failed_sources"][0]["source_index"], 1);

        // Now allow mock:sys again and retry resume at epoch 3.
        // Running mock:mic MUST advance from epoch 2 to epoch 3 (not stay on epoch 2).
        state.lock().unwrap().fail_keys.clear();
        let resumed = capture.resume(3).unwrap();
        assert!(resumed["failed_sources"].as_array().unwrap().is_empty());
        let boundaries = resumed["boundaries"].as_array().unwrap();
        assert_eq!(boundaries.len(), 2);
        for b in boundaries {
            assert_eq!(b["capture_epoch"], 3);
        }

        // Simulate runner 1 dying (cancel + join) and verify resume(4) recreates it.
        if let Some(runner) = capture.runners.get_mut(&1) {
            runner.cancel.store(true, Ordering::Release);
            if let Some(join) = runner.join.take() {
                let _ = join.join();
            }
        }
        let recreated = capture.resume(4).unwrap();
        assert!(recreated["failed_sources"].as_array().unwrap().is_empty());
        let boundaries = recreated["boundaries"].as_array().unwrap();
        assert_eq!(boundaries.len(), 2);
        for b in boundaries {
            assert_eq!(b["capture_epoch"], 4);
        }

        capture.stop().unwrap();
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn startup_timeout_cancels_late_backend_stream() {
        let rt = tokio::runtime::Builder::new_multi_thread()
            .worker_threads(2)
            .enable_all()
            .build()
            .unwrap();
        let _guard = rt.enter();

        let (backend, state) = MockBackend::new();
        state.lock().unwrap().delay_start_ms = 200;
        let root = temp_dir("startup-timeout");
        let meeting = uuid::Uuid::new_v4().to_string();
        let source = Source {
            source_index: 0,
            source_id: uuid::Uuid::new_v4().to_string(),
            device_key: "mock:mic".into(),
            kind: SourceKind::Mic,
        };
        let engine = MockEngine::new(Duration::ZERO);
        let config = test_start_config(&meeting, vec![source.clone()], false);
        let mut capture = Capture::new(backend, root.clone(), root.clone(), noop_events());
        capture.startup_timeout = Duration::from_millis(50);
        let (tx, _rx) = tokio::sync::mpsc::channel(16);
        let references = Arc::new(Mutex::new(std::collections::VecDeque::new()));

        let err = capture
            .spawn_source(source, config, Instant::now(), tx, engine, references)
            .err()
            .expect("expected startup timeout");
        assert!(err.to_string().contains("timed out"));

        // Wait past backend.start delay and confirm the stream was immediately stopped.
        thread::sleep(Duration::from_millis(300));
        let stops = state.lock().unwrap().stops.clone();
        assert_eq!(stops.len(), 1);
        assert!(stops[0].load(Ordering::Acquire));

        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn transport_error_exit_flushes_retained_media_and_surfaces_commits_on_stop() {
        let rt = tokio::runtime::Builder::new_multi_thread()
            .worker_threads(2)
            .enable_all()
            .build()
            .unwrap();
        let _guard = rt.enter();

        let (backend, state) = MockBackend::new();
        let root = temp_dir("transport-flush");
        let meeting = uuid::Uuid::new_v4().to_string();
        let source = Source {
            source_index: 0,
            source_id: uuid::Uuid::new_v4().to_string(),
            device_key: "mock:mic".into(),
            kind: SourceKind::Mic,
        };
        let engine = MockEngine::new(Duration::ZERO);
        let config = test_start_config(&meeting, vec![source], true);
        let (mut capture, rx) = make_capture_with_session(
            backend,
            root.clone(),
            root.clone(),
            config,
            engine,
            Duration::from_secs(5),
        );

        // Push a couple of blocks into the mock ring so SegmentWriter has buffered audio.
        let ring = state.lock().unwrap().rings[0].clone();
        let base_ns = audio_core::monotonic_ns();
        for i in 0..4u64 {
            ring.push(audio_core::AudioBlock {
                samples: [0.2; audio_core::BLOCK],
                frames: audio_core::BLOCK,
                hardware_position: i * 480,
                monotonic_ns: base_ns + i * 10_000_000,
                discontinuity: false,
            });
        }
        thread::sleep(Duration::from_millis(50));

        // Close the audio packet receiver to trigger a transport-error exit.
        drop(rx);
        thread::sleep(Duration::from_millis(100));

        // Stop must surface the flushed commit even though the runner exited on transport error.
        let ack = capture.stop().unwrap();
        let boundaries = ack["boundaries"].as_array().unwrap();
        assert_eq!(boundaries.len(), 1);
        let committed = boundaries[0]["committed_media"].as_array().unwrap();
        assert_eq!(committed.len(), 1);
        assert_eq!(native_media::reconcile(&root).unwrap().items.len(), 1);

        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn stop_waits_for_final_utterance_handoff_before_acknowledging() {
        let rt = tokio::runtime::Builder::new_multi_thread()
            .worker_threads(2)
            .enable_all()
            .build()
            .unwrap();
        let _guard = rt.enter();

        let (backend, state) = MockBackend::new();
        let root = temp_dir("stop-barrier");
        let meeting = uuid::Uuid::new_v4().to_string();
        let source = Source {
            source_index: 0,
            source_id: uuid::Uuid::new_v4().to_string(),
            device_key: "mock:mic".into(),
            kind: SourceKind::Mic,
        };
        let engine = MockEngine::new(Duration::from_millis(150));
        let config = test_start_config(&meeting, vec![source], false);
        let (mut capture, _rx) = make_capture_with_session(
            backend,
            root.clone(),
            root.clone(),
            config,
            engine.clone(),
            Duration::from_secs(5),
        );

        // Push 500 ms of speech (50 blocks of 10 ms) so VAD has an open utterance that flushes on Stop.
        let ring = state.lock().unwrap().rings[0].clone();
        let base_ns = audio_core::monotonic_ns();
        let mut tone = [0f32; audio_core::BLOCK];
        for (i, s) in tone.iter_mut().enumerate() {
            *s = 0.5 * ((i as f32) * 0.25).sin();
        }
        for i in 0..50u64 {
            ring.push(audio_core::AudioBlock {
                samples: tone,
                frames: audio_core::BLOCK,
                hardware_position: i * 480,
                monotonic_ns: base_ns + i * 10_000_000,
                discontinuity: false,
            });
        }
        thread::sleep(Duration::from_millis(80));

        let t0 = Instant::now();
        capture.stop().unwrap();
        assert!(
            engine.utterances_settled.load(Ordering::Acquire) >= 1,
            "Stop acknowledged before final capture.utterance HTTP handoff settled"
        );
        assert!(t0.elapsed() >= Duration::from_millis(120));

        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn running_source_epoch_advance_routes_drained_blocks_through_packet_and_vad_pipeline() {
        let rt = tokio::runtime::Builder::new_multi_thread()
            .worker_threads(2)
            .enable_all()
            .build()
            .unwrap();
        let _guard = rt.enter();

        let (backend, state) = MockBackend::new();
        // Enqueue 500 ms of speech inside `stream.stop()` so those blocks are guaranteed to be
        // queued in the ring strictly during the running-source epoch-advance drain (never
        // consumed by the normal loop beforehand).
        let base_ns = audio_core::monotonic_ns();
        let mut tone = [0f32; audio_core::BLOCK];
        for (i, s) in tone.iter_mut().enumerate() {
            *s = 0.5 * ((i as f32) * 0.25).sin();
        }
        let queued_blocks: Vec<audio_core::AudioBlock> = (0..50u64)
            .map(|i| audio_core::AudioBlock {
                samples: tone,
                frames: audio_core::BLOCK,
                hardware_position: i * 480,
                monotonic_ns: base_ns + i * 10_000_000,
                discontinuity: false,
            })
            .collect();
        state.lock().unwrap().on_stop_blocks = queued_blocks;

        let root = temp_dir("epoch-advance-drain");
        let meeting = uuid::Uuid::new_v4().to_string();
        let source = Source {
            source_index: 0,
            source_id: uuid::Uuid::new_v4().to_string(),
            device_key: "mock:mic".into(),
            kind: SourceKind::Mic,
        };
        let engine = MockEngine::new(Duration::ZERO);
        // Recording disabled: previously the epoch-advance drain silently discarded these blocks.
        let config = test_start_config(&meeting, vec![source], false);
        let (mut capture, mut rx) = make_capture_with_session(
            backend,
            root.clone(),
            root.clone(),
            config,
            engine.clone(),
            Duration::from_secs(5),
        );

        // Advance the running source directly from epoch 1 to epoch 2.
        let resumed = capture.resume(2).unwrap();
        assert!(resumed["failed_sources"].as_array().unwrap().is_empty());
        let boundaries = resumed["boundaries"].as_array().unwrap();
        assert_eq!(boundaries.len(), 1);
        assert_eq!(boundaries[0]["capture_epoch"], 2);

        // Every drained block (50 * 480 = 24,000 frames) must have been packetized and sent
        // under the OLD epoch (1).
        let mut old_epoch_frames = 0u64;
        let mut packet_count = 0usize;
        while let Ok(raw) = rx.try_recv() {
            let (header, _) = worker_protocol::PcmHeader::decode(&raw).unwrap();
            assert_eq!(header.capture_epoch, 1);
            assert_eq!(header.source_index, 0);
            old_epoch_frames += header.frame_count as u64;
            packet_count += 1;
        }
        assert!(
            packet_count > 0,
            "expected PCM packets from blocks drained during epoch advance"
        );
        assert_eq!(old_epoch_frames, 50 * audio_core::BLOCK as u64);

        // The drained speech must also have reached the VAD/utterance handoff under epoch 1.
        let calls = engine.calls.lock().unwrap();
        let utterances: Vec<&Value> = calls
            .iter()
            .filter(|(op, _)| op == "capture.utterance")
            .map(|(_, payload)| payload)
            .collect();
        assert!(
            !utterances.is_empty(),
            "expected VAD utterance from speech drained during epoch advance"
        );
        for utt in utterances {
            assert_eq!(utt["capture_epoch"], 1);
        }
        drop(calls);

        capture.stop().unwrap();
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn state_machine_rejects_illegal_transitions_with_typed_error() {
        let err = transition_state("session", &CaptureState::Stopped, TransitionEvent::Resume)
            .unwrap_err();
        assert_eq!(err.scope, "session");
        assert_eq!(err.from, CaptureState::Stopped);
        assert_eq!(err.event, TransitionEvent::Resume);

        let err = transition_state("session", &CaptureState::Starting, TransitionEvent::Pause)
            .unwrap_err();
        assert_eq!(err.from, CaptureState::Starting);
        assert_eq!(err.event, TransitionEvent::Pause);

        let err =
            transition_state("source", &CaptureState::Stopped, TransitionEvent::Pause).unwrap_err();
        assert_eq!(err.scope, "source");
        assert_eq!(err.from, CaptureState::Stopped);
        assert_eq!(err.event, TransitionEvent::Pause);

        let err = transition_state("source", &CaptureState::Stopping, TransitionEvent::Resume)
            .unwrap_err();
        assert_eq!(err.from, CaptureState::Stopping);
        assert_eq!(err.event, TransitionEvent::Resume);

        let err = transition_state("session", &CaptureState::Running, TransitionEvent::Start)
            .unwrap_err();
        assert_eq!(err.from, CaptureState::Running);
        assert_eq!(err.event, TransitionEvent::Start);

        // Failed -> Running on Resume is explicitly allowed.
        let next = transition_state(
            "source",
            &CaptureState::Failed {
                error: "device lost".into(),
            },
            TransitionEvent::Resume,
        )
        .unwrap();
        assert_eq!(next, CaptureState::Running);
    }

    #[test]
    fn session_rejects_resume_after_stop_and_pause_while_starting() {
        let rt = tokio::runtime::Builder::new_multi_thread()
            .worker_threads(2)
            .enable_all()
            .build()
            .unwrap();
        let _guard = rt.enter();

        let (backend, _state) = MockBackend::new();
        let root = temp_dir("illegal-session-transitions");
        let meeting = uuid::Uuid::new_v4().to_string();
        let source = Source {
            source_index: 0,
            source_id: uuid::Uuid::new_v4().to_string(),
            device_key: "mock:mic".into(),
            kind: SourceKind::Mic,
        };
        let engine = MockEngine::new(Duration::ZERO);
        let config = test_start_config(&meeting, vec![source], false);
        let (mut capture, _rx) = make_capture_with_session(
            backend.clone(),
            root.clone(),
            root.clone(),
            config,
            engine,
            Duration::from_secs(5),
        );

        // Stop the session, then attempt resume -> rejected with InvalidStateTransition.
        capture.stop().unwrap();
        assert_eq!(capture.state, CaptureState::Stopped);
        let err = capture.resume(2).unwrap_err();
        let typed = err
            .downcast_ref::<InvalidStateTransition>()
            .expect("expected typed InvalidStateTransition error");
        assert_eq!(typed.scope, "session");
        assert_eq!(typed.from, CaptureState::Stopped);
        assert_eq!(typed.event, TransitionEvent::Resume);

        // Move session into Starting and attempt pause -> rejected with InvalidStateTransition.
        capture.transition_session(TransitionEvent::Start).unwrap();
        assert_eq!(capture.state, CaptureState::Starting);
        let err = capture.pause().unwrap_err();
        let typed = err
            .downcast_ref::<InvalidStateTransition>()
            .expect("expected typed InvalidStateTransition error");
        assert_eq!(typed.scope, "session");
        assert_eq!(typed.from, CaptureState::Starting);
        assert_eq!(typed.event, TransitionEvent::Pause);

        capture.stop().unwrap();
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn failed_source_transitions_to_running_on_resume() {
        let rt = tokio::runtime::Builder::new_multi_thread()
            .worker_threads(2)
            .enable_all()
            .build()
            .unwrap();
        let _guard = rt.enter();

        let (backend, state) = MockBackend::new();
        let root = temp_dir("failed-to-running");
        let meeting = uuid::Uuid::new_v4().to_string();
        let sources = vec![
            Source {
                source_index: 0,
                source_id: uuid::Uuid::new_v4().to_string(),
                device_key: "mock:mic".into(),
                kind: SourceKind::Mic,
            },
            Source {
                source_index: 1,
                source_id: uuid::Uuid::new_v4().to_string(),
                device_key: "mock:sys".into(),
                kind: SourceKind::System,
            },
        ];
        let engine = MockEngine::new(Duration::ZERO);
        let config = test_start_config(&meeting, sources, false);
        let (mut capture, _rx) = make_capture_with_session(
            backend,
            root.clone(),
            root.clone(),
            config,
            engine,
            Duration::from_secs(5),
        );

        // Pause both sources, then fail mock:sys on resume(2) so source 1 enters Failed{error}.
        capture.pause().unwrap();
        assert_eq!(capture.state, CaptureState::Paused);
        state.lock().unwrap().fail_keys.push("mock:sys".into());
        let partial = capture.resume(2).unwrap();
        assert_eq!(partial["failed_sources"].as_array().unwrap().len(), 1);
        assert_eq!(
            capture.runners.get(&0).unwrap().state,
            CaptureState::Running
        );
        assert!(matches!(
            capture.runners.get(&1).unwrap().state,
            CaptureState::Failed { ref error } if error.contains("mock:sys")
        ));

        // Clear backend failure and resume at epoch 3: source 1 transitions Failed -> Running.
        state.lock().unwrap().fail_keys.clear();
        let recovered = capture.resume(3).unwrap();
        assert!(recovered["failed_sources"].as_array().unwrap().is_empty());
        assert_eq!(capture.state, CaptureState::Running);
        assert_eq!(
            capture.runners.get(&0).unwrap().state,
            CaptureState::Running
        );
        assert_eq!(
            capture.runners.get(&1).unwrap().state,
            CaptureState::Running
        );
        for b in recovered["boundaries"].as_array().unwrap() {
            assert_eq!(b["capture_epoch"], 3);
        }

        // Also verify overflow-triggered Failed -> Running recovery inside the live runner.
        let ring_count = state.lock().unwrap().rings.len();
        let latest_ring = state.lock().unwrap().rings[ring_count - 1].clone();
        latest_ring.overflow.store(true, Ordering::Release);
        thread::sleep(Duration::from_millis(30));
        let after_overflow = capture.resume(4).unwrap();
        assert!(after_overflow["failed_sources"]
            .as_array()
            .unwrap()
            .is_empty());
        assert_eq!(
            capture.runners.get(&1).unwrap().state,
            CaptureState::Running
        );

        capture.stop().unwrap();
        let _ = std::fs::remove_dir_all(&root);
    }
}
