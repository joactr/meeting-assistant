import { useEffect, useRef, useState, type ReactNode } from 'react';
import { useBlocker } from '@tanstack/react-router';
import { useMutation, useQueryClient } from '@tanstack/react-query';
import { nativeAvailable, nativeRequest } from '../lib/bridge';
import { flushDrafts } from '../lib/drafts';
import { useNativeResource, useResource } from '../lib/queries';
import { UPDATE_CHECKS_ANSWERED, updatePreferences } from '../lib/preferences';
import { useInterface } from '../lib/ui-store';
import { id, item, items, label, object, revision, text, type Json, type Payload, type RecordData } from '../lib/data';
import { AsyncView, Badge, buttonClass, CommandForm, ConfirmCommand, Details, Empty, ErrorNotice, FieldInput, Modal, Notice, PageHeader, Panel, TabSet, Toolbar, type Field } from '../components/ui';
import { AudioMeters } from './capture';
import { CalendarSettings, IntegrationSettings } from './connections';
import { AiSettings, ModelSettings, TaskRoutingSettings, settingsTabs } from './providers';
import { PrivacySettings } from './privacy';
import { LANGUAGES } from './library';
import styles from './workspace.module.css';

const groups: { id: string; key?: string; title: string; advancedTitle?: string; notice?: string; fields: Field[] }[] = [
  { id: 'capture', title: 'Capture', advancedTitle: 'Capture tuning', fields: [
    { name: 'mode', label: 'Record from', type: 'select', value: 'both', options: [{ value: 'both', label: 'Microphone and computer audio' }, { value: 'mic', label: 'Microphone only' }, { value: 'system', label: 'Computer audio only' }] },
    { name: 'meeting_language', label: 'Meeting language', type: 'select', value: 'auto', options: [{ value: 'auto', label: 'Detect automatically' }, ...LANGUAGES.map(([value, name]) => ({ value, label: name }))] },
    { name: 'microphone_device_key', label: 'Microphone', type: 'select' },
    { name: 'system_device_key', label: 'Computer audio', type: 'select' },
    { name: 'vad_threshold', label: 'Speech detection sensitivity (0 to 1)', type: 'number', value: .5, min: 0, max: 1 },
    { name: 'pre_roll_ms', label: 'Audio kept before speech starts (seconds)', type: 'number', value: 300, min: 0, max: 2000 },
    { name: 'post_silence_ms', label: 'Silence before a line ends (seconds)', type: 'number', value: 400, min: 0, max: 3000 },
    { name: 'minimum_true_speech_ms', label: 'Shortest speech to transcribe (seconds)', type: 'number', value: 250, min: 0, max: 2000 },
    { name: 'maximum_utterance_ms', label: 'Longest single line (seconds)', type: 'number', value: 12000, min: 1000, max: 30000 },
    { name: 'noise_suppression', label: 'Reduce microphone background noise', type: 'checkbox', value: false },
    { name: 'echo_cancellation', label: 'Cancel speaker echo (run calibration first)', type: 'checkbox', value: false },
    { name: 'source_failure_policy', label: 'If a device disconnects', type: 'select', value: 'warn', options: [{ value: 'warn', label: 'Keep going and show a warning' }, { value: 'pause', label: 'Pause the meeting' }] },
  ] },
  { id: 'recording', title: 'Recording', advancedTitle: 'Recording limits', notice: 'Recording is off by default. Get everyone\'s consent first.', fields: [
    { name: 'enabled', label: 'Keep meeting audio', type: 'checkbox', value: false },
    { name: 'retain_days', label: 'Delete kept audio after', type: 'select', value: '7', disabledWhen: (values) => values.enabled !== true, options: [{ value: '1', label: '1 day' }, { value: '7', label: '7 days' }, { value: '30', label: '30 days' }, { value: 'forever', label: 'Never (delete manually)' }] },
    { name: 'byte_cap', label: 'Total audio storage limit (GB)', type: 'number', value: 10737418240, min: 104857600 },
    { name: 'max_import_bytes', label: 'Largest audio file to import (MB)', type: 'number', value: 2147483648, min: 1024 },
    { name: 'max_import_seconds', label: 'Longest audio file to import (seconds)', type: 'number', value: 28800, min: 1 },
  ] },
  { id: 'analysis', title: 'Summaries & language', advancedTitle: 'Summary timing', fields: [
    { name: 'output_language', label: 'Summary language', type: 'select', value: 'auto', options: [{ value: 'auto', label: 'Same as the meeting' }, ...LANGUAGES.map(([value, name]) => ({ value, label: name }))] },
    { name: 'topic_sentiment', label: 'Show the tone of each topic', type: 'checkbox', value: false },
    { name: 'rolling_summary_seconds', label: 'Update live summary every (seconds)', type: 'number', value: 60, min: 60 },
    { name: 'checkpoint_seconds', label: 'Update topics and outcomes every (seconds)', type: 'number', value: 300, min: 60 },
  ] },
  { id: 'during', key: 'analysis', title: 'During meetings', fields: [
    { name: 'live_cues_enabled', label: 'Live suggestions during meetings', type: 'checkbox', value: true },
    { name: 'question_detection_enabled', label: 'Detect questions', type: 'checkbox', value: true },
  ] },
  { id: 'speakers', title: 'Speakers', advancedTitle: 'Speaker matching', fields: [
    { name: 'diarization_enabled', label: 'Tell speakers apart', type: 'checkbox', value: false },
    { name: 'voice_profiles_enabled', label: 'Recognise returning speakers by voice', type: 'checkbox', value: false },
    { name: 'match_threshold', label: 'Voice match strictness (0 to 1)', type: 'number', value: .45, min: 0, max: 1 },
  ] },
  { id: 'retrieval', title: 'Search', advancedTitle: 'Search tuning', fields: [
    { name: 'mode', label: 'Default search', type: 'select', value: 'keyword', options: [{ value: 'keyword', label: 'Exact words' }, { value: 'semantic', label: 'Meaning' }, { value: 'hybrid', label: 'Both' }] },
    { name: 'semantic_enabled', label: 'Enable search by meaning', type: 'checkbox', value: false },
    { name: 'embedding_profile_id', label: 'Search model', type: 'select' },
    { name: 'chunk_tokens', label: 'Passage size (tokens)', type: 'number', value: 256, min: 32, max: 512 },
    { name: 'overlap_tokens', label: 'Passage overlap (tokens)', type: 'number', value: 32, min: 0, max: 128 },
  ] },
  { id: 'jobs', title: 'Background processing', advancedTitle: 'Processing limits', fields: [
    { name: 'max_concurrent_inference', label: 'AI tasks at once', type: 'number', value: 1, min: 1, max: 4 },
    { name: 'queue_limit', label: 'Maximum queued tasks', type: 'number', value: 100, min: 1, max: 1000 },
    { name: 'worker_startup_seconds', label: 'Model start timeout (seconds)', type: 'number', value: 120, min: 1, max: 600 },
    { name: 'pyannote_startup_seconds', label: 'Speaker model start timeout (seconds)', type: 'number', value: 180, min: 1, max: 600 },
    { name: 'shutdown_grace_seconds', label: 'Time allowed to finish on quit (seconds)', type: 'number', value: 5, min: 1, max: 60 },
  ] },
  { id: 'privacy', title: 'Privacy', fields: [
    { name: 'network_disabled', label: 'Offline mode: block all AI providers and integrations', type: 'checkbox', value: false },
  ] },
  { id: 'exports', title: 'Export defaults', fields: [
    { name: 'include_transcript', label: 'Include the full transcript', type: 'checkbox', value: false },
    { name: 'default_format', label: 'Format', type: 'select', value: 'markdown', options: [{ value: 'markdown', label: 'Markdown' }, { value: 'pdf', label: 'PDF' }, { value: 'srt', label: 'Subtitles (SRT)' }, { value: 'json', label: 'JSON' }] },
  ] },
];

/** Tuning knobs most people never touch; shown under Advanced on the App tab instead of their group. */
const advanced: Record<string, true> = { 'capture.vad_threshold': true, 'capture.pre_roll_ms': true, 'capture.post_silence_ms': true, 'capture.minimum_true_speech_ms': true, 'capture.maximum_utterance_ms': true, 'recording.byte_cap': true, 'recording.max_import_bytes': true, 'recording.max_import_seconds': true, 'analysis.rolling_summary_seconds': true, 'analysis.checkpoint_seconds': true, 'speakers.match_threshold': true, 'speakers.match_margin': true, 'retrieval.embedding_profile_id': true, 'retrieval.chunk_tokens': true, 'retrieval.overlap_tokens': true, 'jobs.max_concurrent_inference': true, 'jobs.queue_limit': true, 'jobs.worker_startup_seconds': true, 'jobs.pyannote_startup_seconds': true, 'jobs.shutdown_grace_seconds': true };

function tabForDraftKey(key: string): string {
  if (key.endsWith(':adv') || key === 'window' || key === 'updates') return 'App';
  if (key === 'capture:std' || key === 'recording:std') return 'Audio';
  if (key === 'privacy:std') return 'Privacy & data';
  return 'Meetings';
}

export function SettingsPage() {
  const settingsDrafts = useInterface((state) => state.settingsDrafts);
  const clearAllSettingsDrafts = useInterface((state) => state.clearAllSettingsDrafts);
  const dirtyTabs = new Set(Object.keys(settingsDrafts).map(tabForDraftKey));
  const blocker = useBlocker({
    shouldBlockFn: ({ current, next }) => {
      if (current.pathname === next.pathname) return false;
      return Object.keys(useInterface.getState().settingsDrafts).length > 0;
    },
    withResolver: true,
    enableBeforeUnload: () => Object.keys(useInterface.getState().settingsDrafts).length > 0,
  });
  const panels: Record<string, ReactNode> = {
    'Transcription & AI': <><AiSettings /><details className={styles.advanced}><summary>Models and providers</summary><ModelSettings /><TaskRoutingSettings /></details></>,
    'Audio': <><AudioSettings /><SettingsGroup groupId="capture" /><SettingsGroup groupId="recording" /></>,
    'Meetings': <><SettingsGroup groupId="analysis" /><SettingsGroup groupId="during" /><SettingsGroup groupId="speakers" /><Profiles /><SettingsGroup groupId="retrieval" /><SettingsGroup groupId="exports" /></>,
    'Integrations': <><CalendarSettings /><IntegrationSettings /></>,
    'Privacy & data': <><SettingsGroup groupId="privacy" /><PrivacySettings /></>,
    'App': <><WindowSettings /><UpdatesSettings /><details className={styles.advanced}><summary>Advanced</summary>{groups.map((group) => <SettingsGroup key={group.id} groupId={group.id} advancedOnly />)}</details><About /></>,
  };
  return <>
    <PageHeader title="Settings" />
    <TabSet label="Settings sections" tabs={settingsTabs.map((tabLabel) => ({ label: tabLabel, badge: dirtyTabs.has(tabLabel) ? <> <Badge tone="warning">Unsaved changes</Badge></> : undefined, content: panels[tabLabel] }))} />
    {blocker.status === 'blocked' && <Modal open onOpenChange={(open) => { if (!open) blocker.reset?.(); }} title="Unsaved changes">
      <Notice>You have unsaved settings changes. Leave without saving?</Notice>
      <Toolbar>
        <button type="button" className={buttonClass.primary} onClick={() => blocker.reset?.()}>Stay</button>
        <button type="button" className={buttonClass.danger} onClick={() => { clearAllSettingsDrafts(); blocker.proceed?.(); }}>Discard and leave</button>
      </Toolbar>
    </Modal>}
  </>;
}

const credits = [
  ['Whisper small', 'OpenAI; CTranslate2 conversion by SYSTRAN', 'MIT', 'https://huggingface.co/Systran/faster-whisper-small'],
  ['Whisper large-v3-turbo', 'OpenAI; CTranslate2 conversion by Mobius Labs', 'MIT', 'https://huggingface.co/mobiuslabsgmbh/faster-whisper-large-v3-turbo'],
  ['Whisper large-v3', 'OpenAI; CTranslate2 conversion by SYSTRAN', 'MIT', 'https://huggingface.co/Systran/faster-whisper-large-v3'],
  ['Parakeet TDT 0.6B v3', 'NVIDIA; converted to ONNX and int8-quantized by sherpa-onnx (modified)', 'CC BY 4.0 (creativecommons.org/licenses/by/4.0)', 'https://huggingface.co/nvidia/parakeet-tdt-0.6b-v3'],
  ['Phonon-2.5', 'Fermion Research; re-trained for 25 languages and compressed from NVIDIA Parakeet TDT 0.6B v3 (modified)', 'CC BY 4.0 (creativecommons.org/licenses/by/4.0)', 'https://huggingface.co/FermionResearch/Phonon-2.5'],
  ['Peel Listen 1', 'BananaPeelLabs, fine-tuned from SpeedASR-v1-65M by SpeedAudio; English only', 'Apache-2.0 (apache.org/licenses/LICENSE-2.0)', 'https://huggingface.co/BananaPeelLabs/peel-listen-1'],
  ['TinyASR (en-es-it-pt)', 'dkaraush; trained mainly on YODAS v3 (CC BY 3.0). Includes Silero VAD by Silero Team (MIT)', 'Apache-2.0 (apache.org/licenses/LICENSE-2.0)', 'https://github.com/dkaraush/tinyasr'],
  ['Cohere Transcribe 2 Nano', 'Cohere Labs; 450M, 14 languages', 'Apache-2.0 (apache.org/licenses/LICENSE-2.0)', 'https://huggingface.co/CohereLabs/cohere-transcribe-2.0-nano'],
  ['Cohere Transcribe 2', 'Cohere Labs; 14 languages', 'Apache-2.0 (apache.org/licenses/LICENSE-2.0)', 'https://huggingface.co/CohereLabs/cohere-transcribe-2.0'],
  ['speaker-diarization-community-1', 'pyannote', 'CC BY 4.0 (creativecommons.org/licenses/by/4.0)', 'https://huggingface.co/pyannote/speaker-diarization-community-1'],
  ['multilingual-e5-small', 'Microsoft (intfloat)', 'MIT', 'https://huggingface.co/intfloat/multilingual-e5-small'],
];

function About() {
  const version = text(item(useResource('workspace.status').data).build_id);
  return <Panel title="About">{version && <p>Version {version}</p>}<h3>Model credits</h3><ul>{credits.map(([name, author, license, source]) => <li key={name}><strong>{name}</strong>: {author}. License: {license}. Source: <code>{source}</code></li>)}</ul><p>Runtimes: faster-whisper (MIT), sherpa-onnx (Apache-2.0), fermion-research (Apache-2.0) with PyTorch (BSD-3-Clause), transformers (Apache-2.0) with PyTorch and torchaudio (BSD-3-Clause), pyannote.audio (MIT), ONNX Runtime (MIT). The optional GPU Whisper pack includes NVIDIA cuBLAS, cuDNN and NVRTC under NVIDIA's license terms (not MIT), shipped inside the pack. The optional Azure Speech pack uses Microsoft's Speech SDK license.</p></Panel>;
}

/** Settings stored in bytes or milliseconds but shown as GB, MB or seconds; the engine still gets its own units. */
const units: Record<string, number> = { 'capture.pre_roll_ms': 1000, 'capture.post_silence_ms': 1000, 'capture.minimum_true_speech_ms': 1000, 'capture.maximum_utterance_ms': 1000, 'recording.byte_cap': 2 ** 30, 'recording.max_import_bytes': 2 ** 20 };

function SettingsGroup({ groupId, advancedOnly = false }: { groupId: string; advancedOnly?: boolean }) {
  const query = useResource('settings.get');
  const devices = useNativeResource('audio_devices', {}, groupId === 'capture');
  const group = groups.find((candidate) => candidate.id === groupId);
  const profiles = useResource('entity.list', { collection: 'model_profiles' }, groupId === 'retrieval');
  const deviceOptions = (kind: string) => [{ value: '', label: 'Automatic (Windows default)' }, ...items(devices.data).filter((row) => row.kind === kind).map((row) => ({ value: text(row.key), label: row.is_default ? `${text(row.name)} (Windows default)` : text(row.name) }))];
  const fields = (group?.fields.filter((field) => (advanced[`${groupId}.${field.name}`] === true) === advancedOnly) ?? []).map((field) => field.name === 'microphone_device_key' || field.name === 'system_device_key' ? { ...field, options: deviceOptions(field.name === 'microphone_device_key' ? 'mic' : 'system') } : field);
  if (!group || fields.length === 0) return null;
  const embeddingProfiles = items(profiles.data).filter((profile) => profile.role === 'embeddings');
  const shown = (field: Field, value: Json): Field => {
    const scale = units[`${groupId}.${field.name}`];
    if (scale) return { ...field, value: typeof value === 'number' ? value / scale : value, min: field.min === undefined ? undefined : field.min / scale, max: field.max === undefined ? undefined : field.max / scale };
    if (field.name === 'embedding_profile_id') return { ...field, value, options: [{ value: '', label: 'None' }, ...embeddingProfiles.map((profile) => ({ value: id(profile), label: label(profile) })), ...(text(value) && !embeddingProfiles.some((profile) => id(profile) === text(value)) ? [{ value: text(value), label: text(value) }] : [])] };
    return { ...field, value };
  };
  const draftKey = `${groupId}:${advancedOnly ? 'adv' : 'std'}`;
  return <Panel title={advancedOnly ? group.advancedTitle ?? group.title : group.title}><AsyncView query={query}>{(data) => { const saved = item(data); const settings = object(saved.nonsecret_settings ?? saved.settings); const values = object(settings[group.key ?? groupId]); const retention = settings.retention_days === null ? 'forever' : String(settings.retention_days ?? 7); const initial = (field: Field): Json => groupId === 'recording' && field.name === 'retain_days' ? retention : values[field.name] ?? field.value ?? null; const groupSync = JSON.stringify(groupId === 'recording' ? [values, retention] : values); return <>{group.notice && !advancedOnly && <Notice>{group.notice}</Notice>}<CommandForm key={draftKey} draftKey={draftKey} syncKey={groupSync} operation="settings.save" fixed={{ expected_revision: revision(saved) }} fields={fields.map((field) => shown(field, initial(field)))} mapPayload={(payload) => { const { expected_revision, ...changes } = payload; for (const field of fields) { const scale = units[`${groupId}.${field.name}`]; const value = changes[field.name]; if (scale && typeof value === 'number') changes[field.name] = Math.round(value * scale); } const { retain_days, ...merged } = { ...values, ...changes }; /* The engine reads retention as a top-level setting, not inside the recording group. */ const extra: RecordData = groupId === 'recording' && 'retain_days' in changes ? { retention_days: retain_days === 'forever' ? null : Number(retain_days) } : {}; return { expected_revision: expected_revision ?? 1, settings: { [group.key ?? groupId]: merged, ...extra } }; }} submit="Save" /></>; }}</AsyncView></Panel>;
}

function AudioSettings() {
  const devices = useNativeResource('audio_devices');
  const settings = item(useResource('settings.get').data);
  const capture = object(object(settings.nonsecret_settings ?? settings.settings).capture);
  return <Panel title="Audio devices"><AsyncView query={devices}>{(data) => { const rows = items(data); const saved = (kind: string, key: unknown) => text(key) || text(rows.find((row) => row.kind === kind && row.is_default)?.key); const preset = { mic: saved('mic', capture.microphone_device_key), system: saved('system', capture.system_device_key) }; return <><Toolbar><AudioTest devices={rows} preset={preset} mode={text(capture.mode, 'both')} /><AudioCalibration devices={rows} preset={preset} /></Toolbar><details className={styles.disclosure}><summary>{rows.length} devices</summary><div className={styles.deviceGrid}>{rows.map((row) => <section key={text(row.key)}><strong>{text(row.name)}</strong><Badge>{row.kind === 'system' ? 'computer audio' : 'microphone'}</Badge>{row.available === false && <Notice danger>Device unavailable.</Notice>}</section>)}</div></details></>; }}</AsyncView></Panel>;
}

function AudioTest({ devices, preset, mode }: { devices: RecordData[]; preset: { mic: string; system: string }; mode: string }) {
  const [open, setOpen] = useState(false);
  const [picked, setPicked] = useState('');
  const deviceKey = picked || (mode === 'system' ? preset.system : preset.mic || preset.system);
  const kinds = mode === 'mic' ? ['mic'] : mode === 'system' ? ['system'] : ['mic', 'system'];
  const [lease, setLease] = useState<RecordData | null>(null);
  const openRef = useRef(open); openRef.current = open;
  const start = useMutation({ mutationFn: () => nativeRequest('audio_test_start', { deviceKey }), onSuccess: async (result) => { if (openRef.current) setLease(result); else await nativeRequest('audio_test_stop'); } });
  const stop = useMutation({ mutationFn: () => nativeRequest('audio_test_stop'), onSuccess: () => setLease(null) });
  useEffect(() => () => { if (nativeAvailable()) void nativeRequest('audio_test_stop').catch(() => undefined); }, []);
  return <Modal open={open} onOpenChange={(next) => { setOpen(next); if (!next && nativeAvailable()) stop.mutate(); }} trigger={<button>Test audio…</button>} title="Test audio"><FieldInput field={{ name: 'device', label: 'Device', type: 'select', required: true, options: [{ value: '', label: 'Choose device' }, ...devices.filter((device) => kinds.includes(text(device.kind))).map((device) => ({ value: text(device.key), label: device.kind === 'system' ? `${text(device.name)} (computer audio)` : text(device.name) }))] }} value={deviceKey} disabled={!!lease} onChange={(value) => setPicked(text(value))} /><AudioMeters /><Toolbar><button disabled={!deviceKey || start.isPending || stop.isPending} onClick={() => (lease ? stop.mutate() : start.mutate())}>{lease ? 'Stop test' : 'Start test'}</button>{lease && <Badge tone="success">Testing…</Badge>}</Toolbar>{(start.error || stop.error) && <ErrorNotice error={start.error ?? stop.error} />}</Modal>;
}

function AudioCalibration({ devices, preset }: { devices: RecordData[]; preset: { mic: string; system: string } }) {
  const [picked, setPicked] = useState({ mic: '', system: '' });
  const mic = picked.mic || preset.mic;
  const system = picked.system || preset.system;
  const run = useMutation({ mutationFn: async () => { await nativeRequest('audio_test_stop'); return nativeRequest('audio_calibrate', { request: { mic_key: mic, system_key: system, seconds: 5 } }); } });
  const options = (kind: string) => [{ value: '', label: 'Choose device' }, ...devices.filter((device) => device.kind === kind).map((device) => ({ value: text(device.key), label: text(device.name) }))];
  return <Modal trigger={<button>Calibrate echo…</button>} title="Echo calibration" description="Play audio through your speakers. Measures 5 seconds; nothing is saved.">
    <FieldInput field={{ name: 'mic', label: 'Microphone', type: 'select', options: options('mic') }} value={mic} onChange={(value) => setPicked((current) => ({ ...current, mic: text(value) }))} />
    <FieldInput field={{ name: 'system', label: 'Computer audio', type: 'select', options: options('system') }} value={system} onChange={(value) => setPicked((current) => ({ ...current, system: text(value) }))} />
    <button disabled={!nativeAvailable() || !mic || !system || run.isPending} onClick={() => run.mutate()}>{run.isPending ? 'Measuring…' : 'Measure'}</button>
    {run.error && <ErrorNotice error={run.error} />}
    {run.data && <><Badge tone={run.data.passed === true ? 'success' : 'warning'}>{run.data.passed === true ? 'Calibration passed' : 'Echo cancellation unavailable'}</Badge><Details title="Details" value={run.data} /></>}
  </Modal>;
}

function Profiles() {
  const people = useResource('people.list');
  const profiles = useResource('voice_profiles.list');
  const names = new Map(items(people.data ?? {}).map((row) => [id(row), text(row.display_name)]));
  return <Panel title="People"><Modal trigger={<button>Add person</button>} title="Add person"><CommandForm operation="people.create" fields={[{ name: 'display_name', label: 'Name', required: true }]} /></Modal><AsyncView query={people}>{(data) => items(data).map((row) => <article className={styles.listRow} key={id(row)}><strong>{text(row.display_name)}</strong><ConfirmCommand trigger="Delete person" title="Delete person?" message="Deletes this person and their voice data. Transcripts remain." operation="people.delete" payload={{ id: id(row), expected_revision: revision(row) }} /></article>)}</AsyncView><AsyncView query={profiles}>{(data) => items(data).length === 0 ? <Empty title="No voice profiles" /> : items(data).map((row) => <article className={styles.actionRow} key={id(row)}><div><strong>{names.get(text(row.person_id)) ?? 'Unknown person'}</strong><Details value={row} title="Details" /></div><ConfirmCommand trigger="Delete voice data" title="Delete voice data?" message="Permanently deletes this voice profile." operation="voice_profiles.delete" payload={{ id: id(row), expected_revision: revision(row) }} /></article>)}</AsyncView></Panel>;
}

export function WindowSettings() {
  const query = useNativeResource('native_preferences_get');
  return <Panel title="Window"><AsyncView query={query}>{(data) => <NativePreferences saved={object(data.preferences ?? data)} />}</AsyncView></Panel>;
}

function NativePreferences({ saved }: { saved: RecordData }) {
  const savedDefaults = (): Payload => ({ theme: saved.theme ?? 'system', tray_enabled: saved.tray_enabled ?? false, always_on_top: saved.always_on_top ?? false });
  const initialDraft = useRef(useInterface.getState().settingsDrafts.window);
  const [values, setValues] = useState<Payload>(() => initialDraft.current ? { ...savedDefaults(), ...initialDraft.current.values } : savedDefaults());
  const [dirty, setDirty] = useState(() => Boolean(initialDraft.current));
  const client = useQueryClient();
  const save = useMutation({ mutationFn: () => updatePreferences(values), onSuccess: async () => { setDirty(false); useInterface.getState().clearSettingsDraft('window'); document.documentElement.dataset.theme = text(values.theme); await client.invalidateQueries({ queryKey: ['native'] }); } });
  const theme = useMutation({ mutationFn: (value: string) => updatePreferences({ theme: value }), onSuccess: () => client.invalidateQueries({ queryKey: ['native'] }) });
  const change = (name: string, value: Json) => {
    const next = { ...values, [name]: value };
    setValues(next);
    if (name === 'theme') {
      document.documentElement.dataset.theme = text(value);
      if (nativeAvailable()) theme.mutate(text(value));
      if (dirty) useInterface.getState().setSettingsDraft('window', { values: next });
    } else {
      setDirty(true);
      useInterface.getState().setSettingsDraft('window', { values: next });
    }
  };
  return <form className={styles.settingsForm} onSubmit={(event) => { event.preventDefault(); save.mutate(); }}>{dirty && <Badge tone="warning">Unsaved changes</Badge>}{[{ name: 'theme', label: 'Theme', type: 'select' as const, options: [{ value: 'system', label: 'Match Windows' }, { value: 'light', label: 'Light' }, { value: 'dark', label: 'Dark' }] }, { name: 'always_on_top', label: 'Always on top', type: 'checkbox' as const }, { name: 'tray_enabled', label: 'Tray icon', type: 'checkbox' as const }].map((field) => <FieldInput key={field.name} field={field} value={values[field.name] ?? false} onChange={(value) => change(field.name, value)} />)}<button disabled={save.isPending || !nativeAvailable()} type="submit">Save</button>{(save.error || theme.error) && <ErrorNotice error={save.error ?? theme.error} />}{save.isSuccess && <Notice>Saved.</Notice>}</form>;
}

export function UpdatesSettings() {
  const preferences = useNativeResource('native_preferences_get');
  const initialDraft = useRef(useInterface.getState().settingsDrafts.updates);
  const [status, setStatus] = useState<RecordData | null>(null);
  const [consent, setConsent] = useState(() => initialDraft.current ? initialDraft.current.values.consent === true : false);
  const [privacy, setPrivacy] = useState(() => initialDraft.current ? initialDraft.current.values.privacy === true : false);
  const [channel, setChannel] = useState(() => initialDraft.current ? text(initialDraft.current.values.channel, 'stable') : 'stable');
  const [dirty, setDirty] = useState(() => Boolean(initialDraft.current));
  const settings = object(preferences.data?.preferences ?? preferences.data);
  const seeded = useRef(Boolean(initialDraft.current));
  useEffect(() => { if (seeded.current || !preferences.data) return; seeded.current = true; const updates = object(settings.updates); setConsent(updates.consent === true); setPrivacy(updates.privacy_mode === true); setChannel(text(updates.channel, 'stable')); }, [preferences.data]);
  const persistDraft = (nextConsent: boolean, nextPrivacy: boolean, nextChannel: string) => {
    setDirty(true);
    useInterface.getState().setSettingsDraft('updates', { values: { consent: nextConsent, privacy: nextPrivacy, channel: nextChannel } });
  };
  const update = useMutation({ mutationFn: async (operation: 'check' | 'install' | 'save') => {
    if (operation === 'save') return updatePreferences({ updates: { consent, channel, privacy_mode: privacy }, selected_tabs: { [UPDATE_CHECKS_ANSWERED]: 'yes' } });
    await flushDrafts();
    return nativeRequest(operation === 'check' ? 'update_check' : 'update_install');
  }, onSuccess: (result, operation) => {
    if (operation === 'save') { setDirty(false); useInterface.getState().clearSettingsDraft('updates'); }
    else setStatus(result);
  } });
  return <Panel title="Updates">{dirty && <Badge tone="warning">Unsaved changes</Badge>}<label className={styles.check}><input type="checkbox" checked={consent} onChange={(event) => { const next = event.target.checked; setConsent(next); persistDraft(next, privacy, channel); }} />Check for updates automatically</label><label className={styles.check}><input type="checkbox" checked={privacy} onChange={(event) => { const next = event.target.checked; setPrivacy(next); persistDraft(consent, next, channel); }} />Privacy mode (no update requests)</label><Toolbar><button disabled={!nativeAvailable() || update.isPending} onClick={() => update.mutate('save')}>Save</button><button disabled={!nativeAvailable() || !consent || privacy || update.isPending} onClick={() => update.mutate('check')}>Check now</button><Modal trigger={<button disabled={!status || update.isPending} title={status ? undefined : 'Check for updates first'}>Install…</button>} title="Install update?"><Details title="Details" value={status} /><button disabled={!nativeAvailable() || update.isPending} onClick={() => update.mutate('install')}>Install update</button><PrepareExit cancelOnly /></Modal><PrepareExit /></Toolbar>{update.error && <ErrorNotice error={update.error} />}{status && <Details title="Details" value={status} />}<Diagnostics /></Panel>;
}

function Diagnostics() {
  const query = useResource('workspace.status');
  return <AsyncView query={query}>{(data) => <Details value={data} title="Details" />}</AsyncView>;
}

export function PrepareExit({ cancelOnly = false }: { cancelOnly?: boolean }) {
  const client = useQueryClient();
  const pending = Boolean(item(useResource('workspace.status').data).shutdown_reservation);
  const [result, setResult] = useState<RecordData | null>(null);
  const exit = useMutation({ mutationFn: async (cancel: boolean) => { await flushDrafts(); return nativeRequest('prepare_exit', { cancel }); }, onSuccess: async (data) => { setResult(data); await client.invalidateQueries({ queryKey: ['engine'] }); } });
  return <span>{!cancelOnly && <button disabled={!nativeAvailable() || exit.isPending} onClick={() => exit.mutate(false)}>Quit</button>}{pending && <button disabled={!nativeAvailable() || exit.isPending} onClick={() => exit.mutate(true)}>Cancel quit</button>}{exit.error && <ErrorNotice error={exit.error} />}{result && <Details value={result} title="Details" />}</span>;
}
