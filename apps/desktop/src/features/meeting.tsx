import { Fragment, useEffect, useRef, useState, useSyncExternalStore } from 'react';
import { NotebookPen, X } from 'lucide-react';
import { Link, useNavigate } from '@tanstack/react-router';
import { useMutation, useQueryClient } from '@tanstack/react-query';
import { listen } from '@tauri-apps/api/event';
import { ApplicationError, nativeAvailable, nativeRequest, request } from '../lib/bridge';
import { flushDrafts, hasPendingDrafts, subscribeDraftState } from '../lib/drafts';
import { useResource } from '../lib/queries';
import { useInterface } from '../lib/ui-store';
import { id, item, items, label, object, revision, text, when, type RecordData } from '../lib/data';
import { ActionMenu } from '../components/controls';
import { AsyncView, Badge, buttonClass, CommandButton, CommandForm, ConfirmCommand, Details, EditResource, Empty, ErrorNotice, FieldInput, Modal, Notice, PageHeader, Panel, TabSet, Toolbar, useOpenState } from '../components/ui';
import { CaptureControls, LanguageControl, MeetingStatus, SpeakersPanel } from './capture';
import { Transcript } from './transcript';
import { HumanNotes } from './notes';
import { ResumeMeeting } from './resume';
import { useMeetingTarget } from './meeting-location';
import { ActionsPanel, AnalysisPanel, AuthHint, ImportantPanel, QuestionsPanel, failureText } from './outcomes';
import { hasMinutesContent, MakeMinutesButton, MinutesPanel } from './minutes';
import { CandidatePanel, ReplayPanel } from './media';
import { LlmNotice } from './providers';
import styles from './workspace.module.css';

export function MeetingPage({ meetingId, utteranceId }: { meetingId: string; utteranceId?: string }) {
  const query = useResource('meetings.get', { id: meetingId });
  const setActiveMeeting = useInterface((state) => state.setActiveMeeting);
  const selectUtterance = useInterface((state) => state.selectUtterance);
  const action = useMeetingTarget('action');
  const minutes = useMeetingTarget('minutes');
  const setPanel = useInterface((state) => state.setPanel);
  useEffect(() => { setActiveMeeting(meetingId); return () => setActiveMeeting(null); }, [meetingId, setActiveMeeting]);
  useEffect(() => {
    if (utteranceId) selectUtterance({ meetingId, utteranceId });
    else {
      selectUtterance(null);
      if (action) setPanel('Summary & actions');
      if (minutes) setPanel('Minutes');
    }
  }, [meetingId, utteranceId, action, minutes, selectUtterance, setPanel]);
  // Deleted elsewhere (another window, the API): say so instead of a raw not_found error.
  if (query.error instanceof ApplicationError && query.error.code === 'not_found') return <Empty title="This meeting no longer exists"><Link to="/">Back to the library</Link></Empty>;
  return <AsyncView query={query}>{(data) => <MeetingWorkspace key={meetingId} meeting={item(data)} />}</AsyncView>;
}

function MeetingWorkspace({ meeting }: { meeting: RecordData }) {
  const meetingId = id(meeting);
  const panel = useInterface((state) => state.panel);
  const setPanel = useInterface((state) => state.setPanel);
  const recording = ['recording', 'starting', 'paused'].includes(text(meeting.state));
  return <><PageHeader title={label(meeting)} showTitle><CaptureControls meeting={meeting} /><MeetingActions meeting={meeting} /></PageHeader>
    <MeetingStatus meeting={meeting} /><ProcessingStatus meeting={meeting} /><CaptureAlert meeting={meeting} />
    {meeting.state === 'draft' && <ResumeMeeting key={meetingId} meeting={meeting} />}
    <div className={styles.meeting}><div className={styles.record}><TabSet label="Meeting panels" value={panel} onValueChange={setPanel} tabs={[
    { label: 'Transcript', content: <><Transcript meetingId={meetingId} recording={recording} />{!recording && <CandidatePanel meetingId={meetingId} />}</> },
    { label: 'Summary & actions', content: <><LlmNotice>Summaries, actions, topics and suggestions need an AI model.</LlmNotice><AnalysisPanel meetingId={meetingId} /><ActionsPanel meetingId={meetingId} /><AnalysisPanel meetingId={meetingId} task="topics" /><QuestionsPanel meetingId={meetingId} /><ImportantPanel meetingId={meetingId} /></> },
    { label: 'Minutes', content: <><MinutesPanel meeting={meeting} /><FinalizationPanel meetingId={meetingId} /></> },
  ]} /></div>
      <aside className={styles.margin} aria-label="Meeting tools">
        <MeetingNotes meetingId={meetingId} />
        {!recording && <ReplayPanel meetingId={meetingId} recording={recording} />}
      </aside>
    </div></>;
}

// Keep one editor mounted across resizes, including while a note save is in flight.
function MeetingNotes({ meetingId }: { meetingId: string }) {
  const target = useMeetingTarget('note');
  const [open, setOpen] = useState(Boolean(target));
  const trigger = useRef<HTMLButtonElement>(null);
  const sheet = useRef<HTMLDivElement>(null);
  const dirty = useSyncExternalStore(subscribeDraftState, () => hasPendingDrafts(`notes:${meetingId}`));
  useEffect(() => { setOpen(Boolean(target)); }, [target]);
  useEffect(() => {
    if (!open) return;
    const dismiss = (event: Event): void => {
      const el = event.target;
      if (el instanceof Element && el.closest('main') && !sheet.current?.contains(el) && !trigger.current?.contains(el)) setOpen(false);
    };
    document.addEventListener('pointerdown', dismiss);
    document.addEventListener('focusin', dismiss);
    return () => {
      document.removeEventListener('pointerdown', dismiss);
      document.removeEventListener('focusin', dismiss);
    };
  }, [open]);
  const close = (): void => {
    setOpen(false);
    trigger.current?.focus({ preventScroll: true });
  };
  return <>
    <button ref={trigger} type="button" className={styles.notesToggle} aria-expanded={open} aria-controls="meeting-notes" onClick={() => {
      setOpen(true);
      requestAnimationFrame(() => {
        const editor = sheet.current?.querySelector('textarea') ?? sheet.current?.querySelector('section button');
        if (editor instanceof HTMLElement) editor.focus();
        else sheet.current?.focus();
      });
    }}><NotebookPen size={16} aria-hidden="true" />Notes{dirty && <span aria-label="Unsaved changes">*</span>}</button>
    <div ref={sheet} id="meeting-notes" className={styles.notesSheet} data-open={open} tabIndex={-1} onKeyDown={(event) => {
      if (event.key === 'Escape' && !event.defaultPrevented && trigger.current?.offsetWidth) close();
    }}>
      <HumanNotes meetingId={meetingId} />
      <button type="button" className={styles.closeNotes} aria-label="Close notes" onClick={close}><X size={18} aria-hidden="true" /></button>
    </div>
  </>;
}

const CAPTURE_ALERTS: Record<string, string> = {
  'capture.attention': 'Transcription needs attention.',
  'capture.backpressure': 'Transcription fell behind, so some speech was skipped.',
  'native.capture.error': 'Capture stopped due to a problem.',
  'native.capture.source_lost': 'An audio source stopped. Reconnect the device, then restart capture.',
  'native.dsp.mode': 'The speech detection model did not load, so quiet speech may be missed.',
  'native.dsp.warning': 'Audio processing ran into a problem.',
  'native.engine.interrupted': 'The engine stopped, so capture stopped.',
  'native.media.cap': 'Audio is no longer being saved.',
};

interface CaptureAlertState {
  type: string;
  code: string;
  reason: string;
  message: string;
  sourceId: string;
  sourceIndex?: number;
  sourceKind: string;
  details: RecordData;
  /** When the alert arrived (ms since epoch). */
  at: number;
}

function resolveSource(alert: CaptureAlertState, sources: RecordData[]): { source?: RecordData; label: string } {
  const matched = sources.find((entry) => (alert.sourceId && id(entry) === alert.sourceId) || (alert.sourceIndex !== undefined && entry.source_index === alert.sourceIndex));
  const kind = text(matched?.source_kind) || alert.sourceKind;
  if (kind === 'mic') return { source: matched, label: 'Microphone' };
  if (kind === 'system') return { source: matched, label: 'Computer audio' };
  if (alert.sourceIndex === 0) return { source: matched, label: 'Microphone' };
  if (alert.sourceIndex === 1) return { source: matched, label: 'Computer audio' };
  return { source: matched, label: 'Audio source' };
}

function captureAlertText(alert: CaptureAlertState, sourceLabel: string): string {
  const lower = sourceLabel.toLowerCase();
  const code = alert.reason || alert.code;
  switch (code) {
    case 'endpoint_changed_or_bounded_ring_overflow':
    case 'source_lost':
      return `${sourceLabel} stopped. Reconnect the device, then restart capture.`;
    case 'audio_transport_timeout':
      return 'Audio capture stalled. Restart capture to continue.';
    case 'source_stopped':
      return `${sourceLabel} stopped unexpectedly. Restart capture to continue.`;
    case 'utterance_rejected':
    case 'utterance_handoff_timeout':
      return `Some speech from ${lower} could not be sent for transcription.`;
    case 'clock_reset':
      return `${sourceLabel} timing reset. Some audio may have been skipped.`;
    case 'asr_stalled':
    case 'asr_failed':
      return `Transcription stopped for ${lower}. Restart capture to continue.`;
    case 'diarization_failed':
      return `Speaker identification stopped for ${lower}. Transcripts will continue without speaker labels.`;
  }
  if (alert.type === 'native.capture.source_lost') return `${sourceLabel} stopped. Reconnect the device, then restart capture.`;
  if (alert.type === 'native.dsp.warning') return `Echo cancellation turned off for ${lower}.`;
  if (alert.type === 'native.media.cap') {
    const since = new Date(alert.at).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
    return `Kept audio reached its storage limit, so audio is no longer saved since ${since}. The transcript continues. Delete old recordings, or raise the limit in Settings > App > Advanced.`;
  }
  return CAPTURE_ALERTS[alert.type] ?? 'Capture needs attention.';
}

/** Problems reported while capturing, with the way out: restart capture (new stream, fresh speech timing) or reload. */
export function CaptureAlert({ meeting }: { meeting: RecordData }) {
  const meetingId = id(meeting);
  const client = useQueryClient();
  const sources = useResource('entity.list', { collection: 'capture_sources', filters: { meeting_id: meetingId } });
  const [alert, setAlert] = useState<CaptureAlertState | null>(null);
  useEffect(() => {
    if (!nativeAvailable()) return;
    let disposed = false; let cleanup: (() => void) | undefined;
    void listen<RecordData>('engine-event', ({ payload }) => {
      const type = text(payload.type);
      if (type === 'capture.recovered') { setAlert(null); return; }
      if (!(type in CAPTURE_ALERTS)) return;
      const data = object(payload.data);
      const target = text(payload.meeting_id ?? data.meeting_id);
      if (target && target !== meetingId) return;
      const sourceIndex = typeof data.source_index === 'number' ? data.source_index : undefined;
      const details: RecordData = {};
      if (text(data.code)) details.code = text(data.code);
      if (text(data.reason)) details.reason = text(data.reason);
      if (text(data.message)) details.message = text(data.message);
      if (sourceIndex !== undefined) details.source_index = sourceIndex;
      setAlert({
        type,
        code: text(data.code),
        reason: text(data.reason),
        message: text(data.message),
        sourceId: text(data.source_id),
        sourceIndex,
        sourceKind: text(data.source_kind),
        details,
        at: typeof payload.occurred_at_ms === 'number' ? payload.occurred_at_ms : Date.now(),
      });
    }).then((unlisten) => { if (disposed) unlisten(); else cleanup = unlisten; });
    return () => { disposed = true; cleanup?.(); };
  }, [meetingId]);
  const live = ['recording', 'paused'].includes(text(meeting.state));
  const sourceList = items(sources.data);
  const resolved = alert ? resolveSource(alert, sourceList) : { source: undefined, label: 'Audio source' };
  const source = resolved.source ?? sourceList[0];
  if (!alert && !(live && meeting.health === 'degraded')) return null;
  const interrupted = alert?.type === 'native.engine.interrupted';
  // Restarting capture cannot free storage, so the storage limit offers only Dismiss.
  const capped = alert?.type === 'native.media.cap';
  return <Notice danger={!capped}>{alert ? captureAlertText(alert, resolved.label) : 'Some audio was not transcribed.'}{alert && Object.keys(alert.details).length > 0 && <Details title="Technical details" value={alert.details} />}<Toolbar>{live && source && !interrupted && !capped && <CommandButton operation="meetings.source_retry" payload={{ source_id: id(source) }} onSuccess={() => setAlert(null)}>Restart capture</CommandButton>}{interrupted && <button type="button" onClick={() => { setAlert(null); void client.invalidateQueries({ queryKey: ['engine'] }); }}>Reopen meeting</button>}{alert && <button type="button" onClick={() => setAlert(null)}>Dismiss</button>}</Toolbar></Notice>;
}

type MeetingDialog = 'export' | 'edit' | 'language' | 'speakers' | 'delete' | null;

/** Keep the dialogs mounted when their menu closes. */
function MeetingActions({ meeting }: { meeting: RecordData }) {
  const navigate = useNavigate();
  const projects = useResource('projects.list');
  const [dialog, setDialog] = useState<MeetingDialog>(null);
  const bind = (name: Exclude<MeetingDialog, null>) => ({ open: dialog === name, onOpenChange: (open: boolean) => setDialog(open ? name : null) });
  return <>
    <button onClick={() => setDialog('export')}>Export…</button>
    {meeting.state === 'complete' && <CopyRecap meeting={meeting} />}
    <ActionMenu label="More meeting actions" actions={[
      { label: 'Edit details…', onSelect: () => setDialog('edit') },
      { label: 'Speakers…', onSelect: () => setDialog('speakers') },
      { label: 'Summary language…', onSelect: () => setDialog('language') },
      { label: 'Delete meeting…', danger: true, onSelect: () => setDialog('delete') },
    ]} />
    <ExportControls meeting={meeting} {...bind('export')} />
    <LanguageControl meeting={meeting} {...bind('language')} />
    <Modal title="Speakers" {...bind('speakers')}><SpeakersPanel meetingId={id(meeting)} /></Modal>
    <EditResource operation="meetings.update" row={meeting} label="Edit meeting" fields={[{ name: 'title', label: 'Title', required: true }, { name: 'project_id', label: 'Project', type: 'select', options: [{ value: '', label: 'No project' }, ...items(projects.data).filter((row) => !row.archived_at || id(row) === meeting.project_id).map((row) => ({ value: id(row), label: label(row) }))] }]} {...bind('edit')} />
    <ConfirmCommand trigger="Delete meeting…" title={`Delete "${label(meeting)}"?`} message="Deletes the transcript, notes and audio. Anything already sent elsewhere stays." operation="meetings.delete" payload={{ id: id(meeting), expected_revision: revision(meeting), confirm: true }} onSuccess={() => { void navigate({ to: '/' }); }} {...bind('delete')} />
  </>;
}

function useHasSummary(meetingId: string, enabled: boolean) {
  const summary = useResource('analysis.list', { meeting_id: meetingId, task: 'summary' }, enabled);
  return items(summary.data).some((row) => row.state === 'promoted');
}

function CopyRecap({ meeting }: { meeting: RecordData }) {
  const meetingId = id(meeting);
  const minutes = useResource('minutes.get', { meeting_id: meetingId });
  const hasMinutes = hasMinutesContent(object(minutes.data?.item));
  const hasSummary = useHasSummary(meetingId, !hasMinutes);
  const copy = useMutation({
    mutationFn: async () => {
      const result = await request('export.create', { meeting_id: id(meeting), expected_revision: revision(meeting), format: 'email', include_transcript: false });
      if (typeof result.text !== 'string' || !result.text.trim()) throw new Error('There is no recap to copy yet.');
      await nativeRequest('clipboard_share', { request: { operation: 'copy', text: result.text, recipients: [], subject: text(meeting.title) } });
    },
  });
  useEffect(() => { if (!copy.isSuccess) return; const timer = setTimeout(copy.reset, 2000); return () => clearTimeout(timer); }, [copy.isSuccess]);
  if (!hasMinutes && !hasSummary) return null;
  const contents = hasMinutes ? 'approved minutes' : 'summary';
  return <><button title={`Copy the ${contents}, actions and included moments`} disabled={copy.isPending} onClick={() => copy.mutate()}>{copy.isSuccess ? 'Copied' : 'Copy recap'}</button>{copy.error && <ErrorNotice error={copy.error} />}</>;
}

const STAGES: Record<string, string> = { drain: 'Finishing the transcript', final_diarization: 'Identifying speakers', final_analysis: 'Writing summary, actions and topics', minutes: 'Writing minutes', memory: 'Updating project memory', index: 'Indexing for search' };
const STAGE_TITLES: Record<string, string> = { drain: 'Finish the transcript', final_diarization: 'Tell speakers apart', final_analysis: 'Summary, actions and topics', minutes: 'Minutes', memory: 'Project memory', index: 'Search index' };
const JOB_STATUS: Record<string, string> = { queued: 'Waiting', running: 'Running', succeeded: 'Done', failed: 'Failed', skipped: 'Skipped', cancelled: 'Cancelled' };

const STAGE_TASKS: Record<string, string[]> = { final_analysis: ['summary', 'actions', 'topics', 'artifacts'], minutes: ['minutes'], memory: ['memory'] };
const TASK_NAMES: Record<string, string> = { summary: 'Summary', actions: 'Actions', topics: 'Topics', artifacts: 'Decisions and risks', minutes: 'Minutes', memory: 'Project memory' };

function stageOf(job: RecordData): string {
  return text(job.stage ?? object(job.payload).stage ?? job.kind);
}

function stageReasons(job: RecordData, stage: string, taskRows: RecordData[], hasMinutes: boolean): Map<string, { code: unknown; names: string[] }> {
  const reasons = new Map<string, { code: unknown; names: string[] }>();
  for (const row of taskRows) {
    if (job.status !== 'succeeded' || row.status !== 'failed' || !STAGE_TASKS[stage]?.includes(text(row.task)) || (row.task === 'minutes' && hasMinutes)) continue;
    const message = text(row.error, 'unknown error');
    const reason = reasons.get(message) ?? { code: row.error_code, names: [] };
    reason.names.push(TASK_NAMES[text(row.task)] ?? text(row.task));
    reasons.set(message, reason);
  }
  return reasons;
}

function useFinalizationOverview(meeting: RecordData) {
  const meetingId = id(meeting);
  const state = text(meeting.state, 'draft');
  const active = state === 'processing' || state === 'stopping' || state === 'attention_required';
  const enabled = state !== 'draft' && state !== 'starting' && state !== 'recording' && state !== 'paused';
  const jobsQuery = useResource(
    'meetings.finalization',
    { meeting_id: meetingId },
    enabled,
    (data) => active || items(data).some((job) => job.status === 'queued' || job.status === 'running'),
  );
  const tasksQuery = useResource(
    'analysis.status',
    { meeting_id: meetingId },
    enabled,
    (data) => active || items(data).some((row) => row.status === 'queued' || row.status === 'running'),
  );
  const minutesQuery = useResource('minutes.get', { meeting_id: meetingId }, enabled);
  const jobs = items(jobsQuery.data);
  const tasks = items(tasksQuery.data);
  const approvedMinutes = object(minutesQuery.data?.item);
  const hasMinutes = Boolean(id(approvedMinutes));
  // Minutes written without an AI model and without notes have only empty sections.
  const minutesReady = hasMinutesContent(approvedMinutes);
  const runningJob = jobs.find((job) => job.status === 'running') ?? jobs.find((job) => job.status === 'queued');
  const failedJob = jobs.find((job) => job.status === 'failed' || job.status === 'cancelled');
  const softFailed = !failedJob ? jobs.find((job) => stageReasons(job, stageOf(job), tasks, hasMinutes).size > 0) : undefined;
  return { minutesQuery, tasks, hasMinutes, minutesReady, runningJob, failedJob, softFailed };
}

/** One status line under the title after Stop: real stage from job data, View processing, and recovery action on failure. */
export function ProcessingStatus({ meeting }: { meeting: RecordData }) {
  const state = text(meeting.state, 'draft');
  const setPanel = useInterface((s) => s.setPanel);
  const { runningJob, failedJob, softFailed, hasMinutes, minutesReady, minutesQuery, tasks } = useFinalizationOverview(meeting);
  const panel = useInterface((s) => s.panel);
  const meetingId = id(meeting);
  const dirty = useSyncExternalStore(subscribeDraftState, () => hasPendingDrafts(`notes:${meetingId}`));
  const hasSummary = useHasSummary(meetingId, state === 'complete' && !minutesReady);
  // AI failures come from the jobs themselves (softFailed), which a successful retry clears;
  // meeting health stays "degraded" after that, and also marks capture gaps, not AI results.
  if (!runningJob && !failedJob && !softFailed && state !== 'processing') {
    if (state !== 'complete' || panel !== 'Summary & actions' || !minutesQuery.isSuccess) return null;
    return <div className={styles.status} role="status">
      <span>{minutesReady ? 'Minutes ready' : hasSummary ? 'Summary ready' : 'Transcript ready'}</span>
      {dirty && <Badge tone="warning">Notes unsaved</Badge>}
      {minutesReady
        ? <button type="button" onClick={() => setPanel('Minutes')}>View minutes</button>
        : hasSummary && <MakeMinutesButton meeting={meeting} />}
    </div>;
  }

  const activeStage = runningJob ? stageOf(runningJob) : '';
  const failure = failedJob ?? softFailed;
  const failedStage = failure ? stageOf(failure) : '';
  const failedTasks = softFailed ? [...stageReasons(softFailed, failedStage, tasks, hasMinutes).values()].flatMap((reason) => reason.names) : [];
  const failedLabel = failedTasks.join(', ') || STAGE_TITLES[failedStage] || failedStage.replaceAll('_', ' ');
  const word = runningJob
    ? (STAGES[activeStage] ?? `Running ${activeStage.replaceAll('_', ' ')}`)
    : failure
      ? `${failedLabel} ${failedJob?.status === 'cancelled' ? 'cancelled' : 'failed'}`
      : 'Processing';
  const isFailure = !runningJob && Boolean(failure);

  return <div className={styles.status} role="status" data-testid="processing-status">
    <span className={`${styles.statusWord} ${isFailure ? styles.attention : ''}`}>{word}</span>
    {dirty && <Badge tone="warning">Notes unsaved</Badge>}
    <button type="button" className={buttonClass.quiet} onClick={() => setPanel('Minutes')}>View processing</button>
    {runningJob && <CommandButton operation="jobs.cancel" payload={{ id: id(runningJob), expected_revision: revision(runningJob) }}>Cancel</CommandButton>}
    {!runningJob && failure && <CommandButton operation="meetings.retry" payload={{ meeting_id: meetingId, stage: failedStage }}>Retry {STAGE_TITLES[failedStage]?.toLowerCase() ?? 'stage'}</CommandButton>}
  </div>;
}

/** The engine marks a stage done even when its AI tasks failed softly. analysis.status holds the latest outcome per task (including later retries), so a stage fails while any of its tasks' latest outcome is a failure. */
export function FinalizationPanel({ meetingId }: { meetingId: string }) {
  const query = useResource('meetings.finalization', { meeting_id: meetingId });
  const tasks = useResource('analysis.status', { meeting_id: meetingId });
  const minutes = useResource('minutes.get', { meeting_id: meetingId });
  const hasMinutes = Boolean(id(object(minutes.data?.item)));
  return <Panel title="Processing"><AsyncView query={query}>{(data) => items(data).length === 0
    ? (hasMinutes ? <Empty title="Minutes generated manually" /> : <Empty title="Not processed yet" />)
    : items(data).map((job) => {
      const stage = stageOf(job);
      const reasons = stageReasons(job, stage, items(tasks.data), hasMinutes);
      const failed = job.status === 'failed' || job.status === 'cancelled' || reasons.size > 0;
      return <article className={styles.actionRow} key={id(job)}><div><strong>{STAGE_TITLES[stage] ?? stage.replaceAll('_', ' ')}</strong><Badge tone={failed ? 'danger' : job.status === 'succeeded' ? 'success' : 'neutral'}>{failed ? (job.status === 'cancelled' ? 'Cancelled' : 'Failed') : JOB_STATUS[text(job.status)] ?? text(job.status)}</Badge>{Boolean(object(job.error).message) && <p>{failureText(object(job.error).message)}</p>}<AuthHint code={object(job.error).code} message={object(job.error).message} />{[...reasons].map(([message, reason]) => <Fragment key={message}><p>{reason.names.join(', ')}: {failureText(message)}</p><AuthHint code={reason.code} message={message} /></Fragment>)}{job.error && <Details title="Details" value={job.error} />}<small>Updated {when(job.updated_at)}</small></div><Toolbar>{(job.status === 'failed' || job.status === 'cancelled') && <CommandButton operation="meetings.retry" payload={{ meeting_id: meetingId, stage }}>Retry</CommandButton>}{['queued', 'running'].includes(text(job.status)) && <CommandButton operation="jobs.cancel" payload={{ id: id(job), expected_revision: revision(job) }}>Cancel</CommandButton>}</Toolbar></article>;
    })}</AsyncView></Panel>;
}

export function ExportControls({ meeting, open: controlledOpen, onOpenChange }: { meeting: RecordData; open?: boolean; onOpenChange?: (open: boolean) => void }) {
  const { open, setOpen, controlled } = useOpenState(controlledOpen, onOpenChange);
  const [format, setFormat] = useState('markdown');
  const [includeTranscript, setIncludeTranscript] = useState(false);
  const [recipients, setRecipients] = useState('');
  const [copied, setCopied] = useState(false);
  const exportOperation = useMutation({
    mutationFn: async (share: 'save' | 'copy' | 'mailto') => {
      await flushDrafts();
      const grant = share === 'save' ? await nativeRequest('file_grant', { purpose: 'export', fileName: `${text(meeting.title) || 'Meeting'}.${{ markdown: 'md', pdf: 'pdf', docx: 'docx', srt: 'srt', json: 'json' }[format] ?? format}` }) : null;
      if (grant?.cancelled === true) return { cancelled: true };
      const result = await request('export.create', { meeting_id: id(meeting), expected_revision: revision(meeting), format: share === 'save' ? format : 'email', include_transcript: share === 'save' && includeTranscript, ...(grant ? { file_grant: grant.grant_id ?? '' } : {}) });
      if (share !== 'save') {
        if (typeof result.text !== 'string' || !result.text.trim()) throw new Error('The meeting export did not return email text. Nothing was shared.');
        return nativeRequest('clipboard_share', { request: { operation: share, text: result.text, recipients: share === 'mailto' ? recipients.split(',').map((entry) => entry.trim()).filter(Boolean) : [], subject: text(meeting.title) } });
      }
      return result;
    },
    onSuccess: (_data, share) => {
      if (share === 'copy') setCopied(true);
    },
  });
  useEffect(() => {
    if (!copied) return;
    const timer = window.setTimeout(() => setCopied(false), 2000);
    return () => window.clearTimeout(timer);
  }, [copied]);
  useEffect(() => {
    const handler = (): void => setOpen(true);
    window.addEventListener('meeting-save-minutes', handler);
    return () => window.removeEventListener('meeting-save-minutes', handler);
  }, []);
  const shareResult = object(exportOperation.data);
  const emailShortened = exportOperation.variables === 'mailto' && exportOperation.isSuccess && shareResult.shortened === true;
  return <Modal open={open} onOpenChange={setOpen} trigger={controlled ? undefined : <button>Export…</button>} title="Export">
    <section className={styles.exportGroup}>
      <h3>Save to file</h3>
      <div className={styles.filters}>
        <label>Format<select value={format} onChange={(event) => setFormat(event.target.value)}>{[['markdown', 'Markdown'], ['pdf', 'PDF'], ['docx', 'Word (DOCX)'], ['srt', 'Subtitles (SRT)'], ['json', 'JSON']].map(([value, name]) => <option key={value} value={value}>{name}</option>)}</select></label>
        <label className={styles.check}><input type="checkbox" checked={includeTranscript} onChange={(event) => setIncludeTranscript(event.target.checked)} />Include transcript</label>
      </div>
      <Toolbar><button className={buttonClass.primary} disabled={exportOperation.isPending || !nativeAvailable()} onClick={() => exportOperation.mutate('save')}>Save export…</button></Toolbar>
      {exportOperation.variables === 'save' && <>{exportOperation.error && <ErrorNotice error={exportOperation.error} />}{exportOperation.isSuccess && <Details value={exportOperation.data} />}</>}
    </section>
    <section className={styles.exportGroup}>
      <h3>Share by email</h3>
      <label>Recipients, separated by commas<input value={recipients} onChange={(event) => setRecipients(event.target.value)} /></label>
      <Toolbar>
        <button type="button" disabled={exportOperation.isPending || !nativeAvailable()} onClick={() => exportOperation.mutate('copy')}>{copied ? 'Copied' : 'Copy email'}</button>
        <button type="button" disabled={exportOperation.isPending || !nativeAvailable() || !recipients.trim()} onClick={() => exportOperation.mutate('mailto')}>Open mail draft</button>
      </Toolbar>
      {copied && <Notice>Copied email text to clipboard.</Notice>}
      {emailShortened && <Notice>The email draft was shortened for your mail app. The full text is on the clipboard. Paste it to replace the draft.</Notice>}
      {exportOperation.variables !== undefined && exportOperation.variables !== 'save' && <>{exportOperation.error && <ErrorNotice error={exportOperation.error} />}{exportOperation.isSuccess && <Details value={exportOperation.data} />}</>}
    </section>
    <DeliveryPreview meeting={meeting} />
  </Modal>;
}
/** Meeting delivery to a configured Slack or email destination: preview the exact text, then send it there. Shown only when a destination covers this meeting. */
function DeliveryPreview({ meeting }: { meeting: RecordData }) {
  const destinations = useResource('delivery.list');
  const [destination, setDestination] = useState('');
  const [preview, setPreview] = useState<RecordData | null>(null);
  const eligible = items(destinations.data).filter((row) => row.enabled !== false && (row.meeting_id ? row.meeting_id === id(meeting) : Boolean(row.project_id) && row.project_id === meeting.project_id));
  if (!eligible.length) return null;
  return <><hr /><h3>Send to Slack or email</h3>
    <FieldInput field={{ name: 'delivery_id', label: 'Destination', type: 'select', options: [{ value: '', label: 'Choose destination' }, ...eligible.map((row) => ({ value: id(row), label: text(row.destination, text(row.transport)) }))] }} value={destination} onChange={(value) => { setDestination(text(value)); setPreview(null); }} />
    {destination && <CommandForm operation="delivery.preview" fixed={{ meeting_id: id(meeting), include_transcript: false }} fields={[]} submit="Preview" onSuccess={(result) => setPreview(item(result))} />}
    {preview && <><pre className={styles.preWrap} aria-label="Message preview">{text(object(preview.content).markdown)}</pre><CommandForm operation="delivery.send" fixed={{ preview_id: id(preview), preview_hash: text(preview.preview_hash), delivery_id: destination, reviewed: true }} fields={[]} submit="Send" confirm="I reviewed the content and recipients. Sent messages can’t be recalled." /></>}
  </>;
}
