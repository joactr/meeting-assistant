//! Sole writer of durable audio bytes. Engine catalogs only committed metadata.
use anyhow::{ensure, Result};
use audiopus::{
    coder::{Decoder, Encoder},
    Application, Bitrate, Channels, SampleRate,
};
use ogg::{
    reading::PacketReader,
    writing::{PacketWriteEndInfo, PacketWriter},
};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::{
    fs::{self, File, OpenOptions},
    io::{Read, Write},
    path::{Path, PathBuf},
};
pub mod playback;
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Commit {
    pub media_id: String,
    pub meeting_id: String,
    pub source_id: String,
    #[serde(default)]
    pub source_kind: Option<String>,
    pub relative_path: String,
    pub sha256: String,
    pub bytes: u64,
    pub start_ns: u64,
    pub frame_count: u64,
    pub sample_rate: u32,
    pub pre_skip: u16,
    pub codec: String,
}

#[derive(Debug, Serialize)]
pub struct CorruptEntry {
    pub path: String,
    pub media_id: Option<String>,
    pub meeting_id: Option<String>,
    pub reason: String,
}

#[derive(Debug, Default, Serialize)]
pub struct ReconcileReport {
    pub items: Vec<Commit>,
    pub corrupt: Vec<CorruptEntry>,
}
pub struct SegmentWriter {
    root: PathBuf,
    meeting: String,
    source: String,
    pub source_kind: Option<String>,
    start_ns: u64,
    samples: Vec<f32>,
    pub cap_bytes: u64,
    pub retained_bytes: u64,
    pub capped: bool,
}
impl SegmentWriter {
    pub fn new(
        root: PathBuf,
        meeting: String,
        source: String,
        start_ns: u64,
        cap_bytes: u64,
    ) -> Result<Self> {
        uuid::Uuid::parse_str(&meeting)?;
        uuid::Uuid::parse_str(&source)?;
        fs::create_dir_all(&root)?;
        let retained_bytes = fs::read_dir(&root)?
            .filter_map(|e| e.ok())
            .filter_map(|e| e.metadata().ok())
            .filter(|m| m.is_file())
            .map(|m| m.len())
            .sum();
        Ok(Self {
            root,
            meeting,
            source,
            source_kind: None,
            start_ns,
            samples: Vec::with_capacity(48000 * 30),
            cap_bytes,
            retained_bytes,
            capped: false,
        })
    }
    pub fn push(&mut self, input: &[f32]) -> Result<Vec<Commit>> {
        let mut commits = vec![];
        if self.capped {
            return Ok(commits);
        }
        for chunk in input.chunks(480) {
            self.samples.extend_from_slice(chunk);
            if self.samples.len() >= 48000 * 30 {
                if let Some(c) = self.flush()? {
                    commits.push(c)
                }
            }
        }
        Ok(commits)
    }
    pub fn position(&mut self, start_ns: u64) {
        if self.samples.is_empty() {
            self.start_ns = start_ns;
        }
    }
    pub fn flush(&mut self) -> Result<Option<Commit>> {
        if self.samples.is_empty() || self.capped {
            return Ok(None);
        }
        static TRANSACTION: std::sync::Mutex<()> = std::sync::Mutex::new(());
        let _transaction = TRANSACTION
            .lock()
            .map_err(|_| anyhow::anyhow!("media transaction state unavailable"))?;
        self.retained_bytes =
            fs::read_dir(&self.root)?.try_fold(0u64, |bytes, entry| -> Result<u64> {
                let metadata = entry?.metadata()?;
                Ok(bytes
                    + if metadata.is_file() {
                        metadata.len()
                    } else {
                        0
                    })
            })?;
        // Reserve worst-case 64 kbit/s including container overhead, before writing.
        if self
            .retained_bytes
            .saturating_add((self.samples.len() as u64 / 48000 + 1) * 8192)
            > self.cap_bytes
        {
            self.capped = true;
            self.samples.clear();
            return Ok(None);
        }
        let id = uuid::Uuid::new_v4().to_string();
        let part = self.root.join(format!("{id}.opus.part"));
        let final_path = self.root.join(format!("{id}.opus"));
        let file = OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(&part)?;
        let mut writer = PacketWriter::new(file);
        let mut encoder = Encoder::new(SampleRate::Hz48000, Channels::Mono, Application::Audio)?;
        encoder.set_bitrate(Bitrate::BitsPerSecond(32000))?;
        let skip = encoder.lookahead()? as u16;
        let mut head = b"OpusHead".to_vec();
        head.extend_from_slice(&[1, 1]);
        head.extend_from_slice(&skip.to_le_bytes());
        head.extend_from_slice(&48000u32.to_le_bytes());
        head.extend_from_slice(&0i16.to_le_bytes());
        head.push(0);
        writer.write_packet(head, 1, PacketWriteEndInfo::EndPage, 0)?;
        let vendor = b"Meeting Assistant native-media";
        let mut tags = b"OpusTags".to_vec();
        tags.extend_from_slice(&(vendor.len() as u32).to_le_bytes());
        tags.extend_from_slice(vendor);
        tags.extend_from_slice(&0u32.to_le_bytes());
        writer.write_packet(tags, 1, PacketWriteEndInfo::EndPage, 0)?;
        let frames = self.samples.len();
        let padded = (frames + skip as usize).div_ceil(960) * 960;
        let mut pcm = [0f32; 960];
        let mut packet = [0u8; 4000];
        for offset in (0..padded).step_by(960) {
            pcm.fill(0.);
            let available = frames.saturating_sub(offset).min(960);
            if available > 0 {
                pcm[..available].copy_from_slice(&self.samples[offset..offset + available]);
            }
            let n = encoder.encode_float(&pcm, &mut packet)?;
            let last = offset + 960 == padded;
            let granule = if last {
                frames as u64 + skip as u64
            } else {
                (offset + 960) as u64
            };
            writer.write_packet(
                packet[..n].to_vec(),
                1,
                if last {
                    PacketWriteEndInfo::EndStream
                } else {
                    PacketWriteEndInfo::NormalPacket
                },
                granule,
            )?;
        }
        let file = writer.into_inner();
        file.sync_all()?;
        drop(file);
        let (hash, bytes) = hash_file(&part)?;
        durable_rename(&part, &final_path)?;
        let c = Commit {
            media_id: id.clone(),
            meeting_id: self.meeting.clone(),
            source_id: self.source.clone(),
            source_kind: self.source_kind.clone(),
            relative_path: format!("{id}.opus"),
            sha256: hash,
            bytes,
            start_ns: self.start_ns,
            frame_count: frames as u64,
            sample_rate: 48000,
            pre_skip: skip,
            codec: "ogg_opus".into(),
        };
        // Sidecar is native recovery metadata; never an SQL/business catalog.
        let sidepart = self.root.join(format!("{id}.commit.part"));
        let mut f = OpenOptions::new()
            .create_new(true)
            .write(true)
            .open(&sidepart)?;
        f.write_all(&serde_json::to_vec(&c)?)?;
        f.sync_all()?;
        drop(f);
        durable_rename(&sidepart, &self.root.join(format!("{id}.commit")))?;
        self.start_ns += frames as u64 * 1_000_000_000 / 48000;
        self.retained_bytes += bytes;
        self.samples.clear();
        Ok(Some(c))
    }
}
pub fn durable_rename(source: &Path, destination: &Path) -> Result<()> {
    #[cfg(windows)]
    {
        use std::os::windows::ffi::OsStrExt;
        #[link(name = "kernel32")]
        unsafe extern "system" {
            fn MoveFileExW(source: *const u16, destination: *const u16, flags: u32) -> i32;
        }
        let source: Vec<_> = source.as_os_str().encode_wide().chain(Some(0)).collect();
        let destination: Vec<_> = destination
            .as_os_str()
            .encode_wide()
            .chain(Some(0))
            .collect();
        if unsafe { MoveFileExW(source.as_ptr(), destination.as_ptr(), 0x9) } == 0 {
            return Err(std::io::Error::last_os_error().into());
        }
    }
    #[cfg(unix)]
    {
        fs::rename(source, destination)?;
        if let Some(parent) = destination.parent() {
            sync_directory(parent)?;
        }
    }
    Ok(())
}
pub fn hash_file(path: &Path) -> Result<(String, u64)> {
    let mut f = File::open(path)?;
    let mut hash = Sha256::new();
    let mut buffer = [0u8; 65536];
    let mut len = 0;
    loop {
        let n = f.read(&mut buffer)?;
        if n == 0 {
            break;
        }
        hash.update(&buffer[..n]);
        len += n as u64;
    }
    Ok((hex::encode(hash.finalize()), len))
}
pub fn sync_directory(path: &Path) -> Result<()> {
    #[cfg(unix)]
    File::open(path)?.sync_all()?;
    #[cfg(windows)]
    {
        let _ = path;
    }
    Ok(())
}
pub fn scoped_path(root: &Path, relative: &str) -> Result<PathBuf> {
    let p = Path::new(relative);
    ensure!(
        p.components().count() == 1
            && !relative.contains(['\\', '/'])
            && relative.ends_with(".opus"),
        "invalid media handle"
    );
    let path = root.join(p);
    ensure!(
        path.canonicalize()?.starts_with(root.canonicalize()?),
        "media escaped workspace"
    );
    Ok(path)
}
fn read_commit_file(path: &Path) -> Result<Commit> {
    let bytes = fs::read(path)?;
    ensure!(bytes.len() <= 16384, "oversize media metadata");
    Ok(serde_json::from_slice(&bytes)?)
}

pub fn verify_commit(root: &Path, commit: &Commit) -> Result<PathBuf> {
    let p = scoped_path(root, &commit.relative_path)?;
    let (hash, len) = hash_file(&p)?;
    ensure!(
        hash == commit.sha256 && len == commit.bytes,
        "committed media hash mismatch"
    );
    let decoded = decode_opus(File::open(&p)?)?;
    ensure!(
        decoded.len() == commit.frame_count as usize,
        "committed media timeline mismatch"
    );
    Ok(p)
}

/// Lightweight metadata catalog scan: reads `.commit` sidecars without hashing or decoding
/// `.opus` payloads, and skips any segment with an active `.purge` deletion marker.
pub fn catalog(root: &Path) -> Result<Vec<Commit>> {
    let mut commits = vec![];
    if !root.exists() {
        return Ok(commits);
    }
    for entry in fs::read_dir(root)? {
        let e = entry?;
        let path = e.path();
        if path.extension().and_then(|ext| ext.to_str()) == Some("commit") {
            if let Some(stem) = path.file_stem().and_then(|s| s.to_str()) {
                if root.join(format!("{stem}.purge")).exists() {
                    continue;
                }
            }
            if let Ok(commit) = read_commit_file(&path) {
                commits.push(commit);
            }
        }
    }
    Ok(commits)
}

/// Looks up a single committed segment by `media_id` without scanning or decoding unrelated media.
pub fn find_commit(root: &Path, media_id: &str) -> Result<Option<Commit>> {
    uuid::Uuid::parse_str(media_id)?;
    if root.join(format!("{media_id}.purge")).exists() {
        return Ok(None);
    }
    let sidecar = root.join(format!("{media_id}.commit"));
    if !sidecar.exists() {
        return Ok(None);
    }
    let commit = read_commit_file(&sidecar)?;
    ensure!(commit.media_id == media_id, "media sidecar id mismatch");
    Ok(Some(commit))
}

/// Crash-recoverable, idempotent media purge.
/// Ordering: durable `.purge` marker -> delete `.commit` sidecar -> delete `.opus` payload ->
/// delete `.purge` marker. Interrupted purges leave a `.purge` marker that `reconcile` and
/// subsequent `purge` calls finish cleanly without poisoning unrelated retained media.
pub fn purge(root: &Path, media_id: &str) -> Result<()> {
    uuid::Uuid::parse_str(media_id)?;
    if !root.exists() {
        return Ok(());
    }
    let marker = root.join(format!("{media_id}.purge"));
    if !marker.exists() {
        let file = OpenOptions::new()
            .create(true)
            .write(true)
            .truncate(true)
            .open(&marker)?;
        file.sync_all()?;
        drop(file);
        sync_directory(root)?;
    }
    finish_purge(root, media_id)
}

fn finish_purge(root: &Path, media_id: &str) -> Result<()> {
    let sidecar = root.join(format!("{media_id}.commit"));
    if sidecar.exists() {
        remove_if_exists(&sidecar)?;
    }
    let opus = root.join(format!("{media_id}.opus"));
    if opus.exists() {
        let scoped = scoped_path(root, &format!("{media_id}.opus"))?;
        remove_if_exists(&scoped)?;
    }
    let marker = root.join(format!("{media_id}.purge"));
    remove_if_exists(&marker)?;
    sync_directory(root)?;
    Ok(())
}

fn remove_if_exists(path: &Path) -> Result<()> {
    match fs::remove_file(path) {
        Ok(()) => Ok(()),
        Err(err) if err.kind() == std::io::ErrorKind::NotFound => Ok(()),
        Err(err) => Err(err.into()),
    }
}

pub fn reconcile(root: &Path) -> Result<ReconcileReport> {
    let mut report = ReconcileReport::default();
    if !root.exists() {
        return Ok(report);
    }
    // First complete any interrupted purges so stale `.commit` / `.opus` remnants cannot
    // poison reconciliation of unrelated retained media.
    for entry in fs::read_dir(root)? {
        let e = entry?;
        let path = e.path();
        if path.extension().and_then(|ext| ext.to_str()) == Some("purge") {
            if let Some(stem) = path.file_stem().and_then(|s| s.to_str()) {
                if uuid::Uuid::parse_str(stem).is_ok() {
                    if let Err(error) = finish_purge(root, stem) {
                        report.corrupt.push(CorruptEntry {
                            path: e.file_name().to_string_lossy().into_owned(),
                            media_id: Some(stem.to_owned()),
                            meeting_id: None,
                            reason: error.to_string(),
                        });
                    }
                }
            }
        }
    }
    for entry in fs::read_dir(root)? {
        let e = entry?;
        let path = e.path();
        if path.extension().and_then(|ext| ext.to_str()) == Some("commit") {
            if path.with_extension("purge").exists() {
                continue;
            }
            let commit = read_commit_file(&path);
            let (error, media_id, meeting_id) = match commit {
                Ok(c) => match verify_commit(root, &c) {
                    Ok(_) => {
                        report.items.push(c);
                        continue;
                    }
                    Err(error) => (error, Some(c.media_id), Some(c.meeting_id)),
                },
                Err(error) => {
                    let id = path
                        .file_stem()
                        .and_then(|s| s.to_str())
                        .filter(|s| uuid::Uuid::parse_str(s).is_ok())
                        .map(str::to_owned);
                    (error, id, None)
                }
            };
            report.corrupt.push(CorruptEntry {
                path: e.file_name().to_string_lossy().into_owned(),
                media_id,
                meeting_id,
                reason: error.to_string(),
            });
        } else if path.extension().and_then(|ext| ext.to_str()) == Some("part")
            && e.metadata()?
                .modified()?
                .elapsed()
                .unwrap_or_default()
                .as_secs()
                > 86400
        {
            remove_if_exists(&path)?;
        }
    }
    report.items.sort_by(|a, b| a.media_id.cmp(&b.media_id));
    report.corrupt.sort_by(|a, b| a.path.cmp(&b.path));
    Ok(report)
}

pub fn decode_opus(file: File) -> Result<Vec<f32>> {
    ensure!(
        file.metadata()?.len() < 16 * 1024 * 1024,
        "segment exceeds size bound"
    );
    let mut reader = PacketReader::new(file);
    let head = reader
        .read_packet()?
        .ok_or_else(|| anyhow::anyhow!("missing OpusHead"))?;
    ensure!(
        head.data.len() == 19
            && &head.data[..8] == b"OpusHead"
            && head.data[9] == 1
            && head.data[18] == 0,
        "unsupported Opus header"
    );
    let skip = u16::from_le_bytes(head.data[10..12].try_into().unwrap()) as usize;
    let tags = reader
        .read_packet()?
        .ok_or_else(|| anyhow::anyhow!("missing OpusTags"))?;
    ensure!(tags.data.starts_with(b"OpusTags"), "invalid OpusTags");
    let mut decoder = Decoder::new(SampleRate::Hz48000, Channels::Mono)?;
    let mut out = Vec::with_capacity(48000 * 31);
    let mut pcm = [0f32; 5760];
    let mut final_granule = None;
    while let Some(packet) = reader.read_packet()? {
        let input = audiopus::packet::Packet::try_from(packet.data.as_slice())?;
        let signals = audiopus::MutSignals::try_from(pcm.as_mut_slice())?;
        let n = decoder.decode_float(Some(input), signals, false)?;
        out.extend_from_slice(&pcm[..n]);
        ensure!(
            out.len() <= 48000 * 31,
            "decoded segment exceeds duration bound"
        );
        if packet.last_in_stream() {
            final_granule = Some(packet.absgp_page());
        }
    }
    let final_granule =
        final_granule.ok_or_else(|| anyhow::anyhow!("uncommitted Opus stream"))? as usize;
    ensure!(
        final_granule >= skip && final_granule <= out.len(),
        "invalid final granule"
    );
    Ok(out[skip..final_granule].to_vec())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn temp_media_dir(label: &str) -> PathBuf {
        let dir =
            std::env::temp_dir().join(format!("ma-native-media-{label}-{}", uuid::Uuid::new_v4()));
        fs::create_dir_all(&dir).unwrap();
        dir
    }

    #[test]
    fn purge_is_idempotent_and_recovers_from_interrupted_deletion() {
        let root = temp_media_dir("purge-recovery");
        let meeting = uuid::Uuid::new_v4().to_string();
        let source = uuid::Uuid::new_v4().to_string();
        let samples = vec![0.1f32; 960];

        let mut writer =
            SegmentWriter::new(root.clone(), meeting.clone(), source.clone(), 0, 10_000_000)
                .unwrap();
        writer.position(1_000_000_000);
        writer.push(&samples).unwrap();
        let kept = writer.flush().unwrap().unwrap();

        writer.position(2_000_000_000);
        writer.push(&samples).unwrap();
        let doomed = writer.flush().unwrap().unwrap();

        // Simulate an interrupted purge where `.purge` marker was written and `.opus` was removed
        // before `.commit` could be deleted (or vice versa).
        fs::write(root.join(format!("{}.purge", doomed.media_id)), b"").unwrap();
        fs::remove_file(root.join(format!("{}.opus", doomed.media_id))).unwrap();

        // Catalog must not expose the doomed segment and must still list the healthy segment.
        let listed = catalog(&root).unwrap();
        assert_eq!(listed.len(), 1);
        assert_eq!(listed[0].media_id, kept.media_id);
        assert!(find_commit(&root, &doomed.media_id).unwrap().is_none());

        // Reconcile must finish cleaning up the interrupted purge and succeed for unrelated media.
        let reconciled = reconcile(&root).unwrap().items;
        assert_eq!(reconciled.len(), 1);
        assert_eq!(reconciled[0].media_id, kept.media_id);
        assert!(!root.join(format!("{}.commit", doomed.media_id)).exists());
        assert!(!root.join(format!("{}.purge", doomed.media_id)).exists());

        // Retrying purge on an already-purged segment must succeed idempotently.
        purge(&root, &doomed.media_id).unwrap();
        purge(&root, &kept.media_id).unwrap();
        purge(&root, &kept.media_id).unwrap();
        assert!(reconcile(&root).unwrap().items.is_empty());

        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn flush_before_reposition_splits_segments_at_clock_discontinuity() {
        let root = temp_media_dir("clock-split");
        let meeting = uuid::Uuid::new_v4().to_string();
        let source = uuid::Uuid::new_v4().to_string();
        let samples = vec![0.05f32; 480];

        let mut writer = SegmentWriter::new(root.clone(), meeting, source, 0, 10_000_000).unwrap();
        let pre_gap_ns = 1_000_000_000u64;
        let post_gap_ns = 10_000_000_000u64;

        writer.position(pre_gap_ns);
        writer.push(&samples).unwrap();
        // On a clock discontinuity, flush the open segment before re-anchoring to post_gap_ns.
        let first = writer.flush().unwrap().unwrap();
        writer.position(post_gap_ns);
        writer.push(&samples).unwrap();
        let second = writer.flush().unwrap().unwrap();

        assert_eq!(first.start_ns, pre_gap_ns);
        assert_eq!(first.frame_count, 480);
        assert_eq!(second.start_ns, post_gap_ns);
        assert_eq!(second.frame_count, 480);

        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn reconcile_report_isolates_corrupt_entries_and_recovers_healthy_segments() {
        let root = temp_media_dir("corrupt-isolation");
        let meeting_a = uuid::Uuid::new_v4().to_string();
        let meeting_b = uuid::Uuid::new_v4().to_string();
        let source = uuid::Uuid::new_v4().to_string();
        let samples = vec![0.08f32; 960];

        let mut writer_a = SegmentWriter::new(
            root.clone(),
            meeting_a.clone(),
            source.clone(),
            0,
            10_000_000,
        )
        .unwrap();
        writer_a.position(1_000_000_000);
        writer_a.push(&samples).unwrap();
        let missing_payload = writer_a.flush().unwrap().unwrap();
        writer_a.position(2_000_000_000);
        writer_a.push(&samples).unwrap();
        let corrupted_payload = writer_a.flush().unwrap().unwrap();

        let mut writer_b =
            SegmentWriter::new(root.clone(), meeting_b.clone(), source, 0, 10_000_000).unwrap();
        writer_b.position(3_000_000_000);
        writer_b.push(&samples).unwrap();
        let healthy = writer_b.flush().unwrap().unwrap();

        // 1) Orphaned .commit whose .opus disappeared without a .purge marker.
        fs::remove_file(root.join(format!("{}.opus", missing_payload.media_id))).unwrap();
        // 2) Corrupt .opus payload failing hash/decode verification.
        fs::write(
            root.join(format!("{}.opus", corrupted_payload.media_id)),
            b"not-valid-opus",
        )
        .unwrap();
        // 3) Malformed JSON .commit sidecar.
        let bad_id = uuid::Uuid::new_v4().to_string();
        fs::write(root.join(format!("{bad_id}.commit")), b"{not-json").unwrap();

        let report = reconcile(&root).unwrap();
        assert_eq!(report.items.len(), 1);
        assert_eq!(report.items[0].media_id, healthy.media_id);
        assert_eq!(report.items[0].meeting_id, meeting_b);

        assert_eq!(report.corrupt.len(), 3);
        assert!(report.corrupt.iter().any(|entry| {
            entry.media_id.as_deref() == Some(missing_payload.media_id.as_str())
                && entry.meeting_id.as_deref() == Some(meeting_a.as_str())
                && !entry.reason.is_empty()
        }));
        assert!(report.corrupt.iter().any(|entry| {
            entry.media_id.as_deref() == Some(corrupted_payload.media_id.as_str())
                && entry.meeting_id.as_deref() == Some(meeting_a.as_str())
                && entry.reason.contains("hash")
        }));
        assert!(report.corrupt.iter().any(|entry| {
            entry.media_id.as_deref() == Some(bad_id.as_str())
                && entry.meeting_id.is_none()
                && entry.path == format!("{bad_id}.commit")
        }));

        let listed = catalog(&root).unwrap();
        assert!(listed.iter().any(|c| c.media_id == healthy.media_id));
        assert!(!listed.iter().any(|c| c.media_id == bad_id));

        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn reconcile_report_completes_orphan_purge_marker_without_reporting_corrupt() {
        let root = temp_media_dir("pending-purge-only");
        let meeting = uuid::Uuid::new_v4().to_string();
        let source = uuid::Uuid::new_v4().to_string();
        let samples = vec![0.05f32; 480];

        let mut writer = SegmentWriter::new(root.clone(), meeting, source, 0, 10_000_000).unwrap();
        writer.position(1_000_000_000);
        writer.push(&samples).unwrap();
        let doomed = writer.flush().unwrap().unwrap();

        // Leave `.purge` + `.opus` with `.commit` already removed.
        fs::write(root.join(format!("{}.purge", doomed.media_id)), b"").unwrap();
        fs::remove_file(root.join(format!("{}.commit", doomed.media_id))).unwrap();

        let report = reconcile(&root).unwrap();
        assert!(report.items.is_empty());
        assert!(report.corrupt.is_empty());
        assert!(!root.join(format!("{}.opus", doomed.media_id)).exists());
        assert!(!root.join(format!("{}.purge", doomed.media_id)).exists());

        let _ = fs::remove_dir_all(&root);
    }
}
