import { useRef, useState, type ReactNode } from 'react';
import { Link, useNavigate } from '@tanstack/react-router';
import { useMutation, useQueryClient } from '@tanstack/react-query';
import { nativeAvailable, nativeRequest, request } from '../lib/bridge';
import { useResource } from '../lib/queries';
import { useAllMeetings } from '../lib/paged-query';
import { date, humanize, id, item, items, label, object, text, when, type Payload } from '../lib/data';
import { FilterDisclosure } from '../components/controls';
import { AsyncView, Badge, buttonClass, CommandButton, CommandForm, Details, Empty, ErrorNotice, FieldInput, Modal, Notice, PageHeader, Panel, TabSet, Toolbar } from '../components/ui';
import { VirtualList } from '../components/virtual-list';
import { PrepareEvent, SeriesMeetings } from './connections';
import { destinationOf, GetStartedLink } from './providers';
import { useInterface } from '../lib/ui-store';
import styles from './workspace.module.css';

export const LANGUAGES = [['en', 'English'], ['es', 'Spanish'], ['fr', 'French'], ['de', 'German'], ['it', 'Italian'], ['pt', 'Portuguese'], ['nl', 'Dutch'], ['ca', 'Catalan'], ['pl', 'Polish'], ['ja', 'Japanese'], ['zh', 'Chinese'], ['ko', 'Korean'], ['ar', 'Arabic'], ['hi', 'Hindi'], ['ru', 'Russian']] as const;

const CAPTURE_SOURCE_LABEL: Record<string, string> = {
  both: 'Microphone + computer audio',
  mic: 'Microphone only',
  system: 'Computer audio only',
};

export function NewMeeting({ trigger = 'New meeting', plain = false }: { trigger?: ReactNode; plain?: boolean }) {
  const open = useInterface((state) => state.newMeetingOpen);
  const setOpen = useInterface((state) => state.setNewMeetingOpen);
  const [sourceOverride, setSourceOverride] = useState('');
  const navigate = useNavigate();
  const setAutoStart = useInterface((state) => state.setAutoStart);
  const projects = useResource('projects.list', {}, open);
  const setup = useResource('setup.status', {}, open);
  const settings = useResource('settings.get', {}, open);
  const languageSelectable = object(setup.data?.asr).language_selectable === true;
  // Without transcription, starting would fail after creating an empty meeting; only creating is offered.
  const canRecord = setup.data?.asr_ready !== false;
  const stored = item(settings.data);
  const saved = object(stored.nonsecret_settings ?? stored.settings);
  const defaultSource = text(object(saved.capture).mode, 'both');
  const effectiveSource = sourceOverride || defaultSource;
  const sourceSummary = CAPTURE_SOURCE_LABEL[effectiveSource];
  // Both buttons submit the same form, so name, project and options apply to either path;
  // the submitter decides whether capture starts right away.
  const startAfterCreate = useRef(true);
  return <Modal open={open} onOpenChange={(next) => { setOpen(next); if (!next) setSourceOverride(''); }} trigger={<button data-testid="new-meeting" className={plain ? undefined : buttonClass.primary}>{trigger}</button>} title="New meeting">
    <div onSubmitCapture={(event) => { startAfterCreate.current = (event.nativeEvent as SubmitEvent).submitter?.dataset.intent !== 'create'; }}><CommandForm operation="meetings.create" fields={[
      { name: 'title', label: 'Meeting name (optional)' },
      { name: 'project_id', label: 'Project', type: 'select', advanced: true, options: [{ value: '', label: 'No project' }, ...items(projects.data).filter((row) => !row.archived_at).map((row) => ({ value: id(row), label: label(row) }))] },
      ...(languageSelectable ? [{ name: 'language', label: 'Language', type: 'select' as const, advanced: true, value: '', options: [{ value: '', label: 'As in Settings' }, { value: 'auto', label: 'Detect automatically' }, ...LANGUAGES.map(([value, name]) => ({ value, label: name }))] }] : []),
      { name: 'source', label: 'Capture', type: 'select', advanced: true, value: '', options: [{ value: '', label: 'As in Settings' }, { value: 'both', label: 'Microphone and computer audio' }, { value: 'mic', label: 'Microphone only' }, { value: 'system', label: 'Computer audio only' }] },
      { name: 'pre_briefing', label: 'Agenda', type: 'textarea', advanced: true },
    ]} onValuesChange={(values) => setSourceOverride(text(values.source))} mapPayload={(payload) => { const { pre_briefing, ...meeting } = payload; return { ...meeting, config: { human_agenda: pre_briefing ?? '' } }; }} submit={canRecord ? 'Start recording' : 'Create without recording'} extraActions={canRecord ? ({ pending }) => <button type="submit" data-intent="create" disabled={pending || !nativeAvailable()}>Create without recording</button> : undefined} onSuccess={(result) => { const meetingId = id(item(result)); setOpen(false); setSourceOverride(''); if (startAfterCreate.current && canRecord) setAutoStart(meetingId); void navigate({ to: '/meeting/$meetingId', params: { meetingId } }); }}>
      {!canRecord && <Notice><span>Transcription isn't set up, so meetings can't record yet.</span><Toolbar><GetStartedLink onClick={() => setOpen(false)} /></Toolbar></Notice>}
      {canRecord && settings.isSuccess && sourceSummary && <p className={styles.resumeEmpty}>Recording sources: {sourceSummary}</p>}
    </CommandForm></div>
  </Modal>;
}

export function ImportMeeting() {
  const [open, setOpen] = useState(false);
  const [title, setTitle] = useState('');
  const [retained, setRetained] = useState(false);
  const [consented, setConsented] = useState(false);
  const [pickedProfileId, setPickedProfileId] = useState('');
  const profiles = useResource('entity.list', { collection: 'model_profiles' }, open);
  const connections = useResource('entity.list', { collection: 'provider_connections' }, open);
  const setup = useResource('setup.status', {}, open);
  const client = useQueryClient();
  const navigate = useNavigate();
  const asrProfiles = items(profiles.data).filter((profile) => profile.role === 'asr');
  const configuredProfileId = text(object(setup.data?.asr).profile_id);
  const defaultProfileId = asrProfiles.some((profile) => id(profile) === configuredProfileId)
    ? configuredProfileId
    : id(asrProfiles[0] ?? {});
  const profileId = pickedProfileId && asrProfiles.some((profile) => id(profile) === pickedProfileId)
    ? pickedProfileId
    : defaultProfileId;
  const selectedProfile = asrProfiles.find((profile) => id(profile) === profileId);
  const selectedConnection = selectedProfile
    ? items(connections.data).find((connection) => id(connection) === text(selectedProfile.connection_id))
    : undefined;
  const destination = selectedConnection ? destinationOf(selectedConnection) : '';
  const isLocal = selectedConnection
    ? selectedConnection.declared_execution === 'local'
      || (selectedConnection.declared_execution !== 'remote' && /^(local:\/\/|https?:\/\/(localhost|127\.\d+\.\d+\.\d+|\[::1\])(?::|\/|$))/i.test(text(selectedConnection.endpoint)))
    : false;
  const noProfiles = profiles.isSuccess && asrProfiles.length === 0;
  const operation = useMutation({
    mutationFn: async () => {
      const grant = await nativeRequest('file_grant', { purpose: 'import_audio' });
      if (grant.cancelled === true) return {};
      return request('media.import', { file_grant: grant.grant_id ?? '', title, retain_audio: retained, temporary_decode_consent: consented, asr_policy: { model_profile_id: profileId }, idempotency_key: crypto.randomUUID() });
    },
    onSuccess: async (result) => { await client.invalidateQueries({ queryKey: ['engine'] }); const meetingId = text(item(result).meeting_id ?? item(result).id); if (meetingId) { setOpen(false); void navigate({ to: '/meeting/$meetingId', params: { meetingId } }); } },
  });
  return <Modal open={open} onOpenChange={(next) => { setOpen(next); if (!next) setPickedProfileId(''); }} trigger={<button>Import audio</button>} title="Import audio">
    {noProfiles ? <>
      <Notice>No transcription profile is set up yet.</Notice>
      <Toolbar><GetStartedLink onClick={() => setOpen(false)} /></Toolbar>
    </> : <form className={styles.settingsForm} onSubmit={(event) => { event.preventDefault(); operation.mutate(); }}>
      <FieldInput field={{ name: 'title', label: 'Meeting name', required: true }} value={title} onChange={(value) => setTitle(text(value))} />
      <FieldInput field={{ name: 'profile_id', label: 'Transcription profile', type: 'select', required: true, options: [...(profileId ? [] : [{ value: '', label: 'Choose profile' }]), ...asrProfiles.map((profile) => ({ value: id(profile), label: label(profile) }))] }} value={profileId} onChange={(value) => setPickedProfileId(text(value))} />
      {profiles.error && <ErrorNotice error={profiles.error} />}
      {connections.error && <ErrorNotice error={connections.error} />}
      {selectedProfile && selectedConnection && (isLocal
        ? <Notice>Processed locally on this device.</Notice>
        : <Notice>Audio will be sent to {destination || label(selectedConnection)} for transcription.</Notice>)}
      <label className={styles.check}><input type="checkbox" checked={consented} onChange={(event) => setConsented(event.target.checked)} required />Allow temporary decoded audio (deleted afterwards)</label>
      <label className={styles.check}><input type="checkbox" checked={retained} onChange={(event) => setRetained(event.target.checked)} />Keep the audio. I have permission from participants.</label>
      <button type="submit" className={buttonClass.primary} disabled={!nativeAvailable() || operation.isPending || !consented || !profileId}>{operation.isPending ? 'Importing…' : 'Choose file and import'}</button>
      {operation.error && <ErrorNotice error={operation.error} />}
    </form>}
  </Modal>;
}

const STATE_LABEL: Record<string, string> = { draft: 'Not started', recording: 'Recording', paused: 'Paused', processing: 'Processing', complete: 'Complete', interrupted: 'Capture stopped', attention_required: 'Needs attention' };
/** The library only flags meetings that are live or need you; everything else reads as a plain entry. */
const FLAGGED = new Set(['recording', 'paused', 'processing', 'interrupted', 'attention_required']);

const PAGE = 20;

function AttentionQueue() {
  const query = useResource('jobs.attention');
  const meetings = useAllMeetings();
  const [shown, setShown] = useState(PAGE);
  return <Panel>{meetings.isError && <ErrorNotice error={meetings.error} retry={meetings.retry} />}<AsyncView query={query}>{(data) => {
    const flagged = items({ items: data.meetings });
    const titles = new Map([...meetings.rows, ...flagged].map((meeting) => [id(meeting), label(meeting)]));
    const rows = [
      ...flagged.map((meeting) => <article className={styles.listRow} key={`meeting-${id(meeting)}`}><div><strong>{label(meeting)}</strong><p>{text(meeting.interrupted_reason) || STATE_LABEL[text(meeting.state)] || text(meeting.state)}</p></div><Link to="/meeting/$meetingId" params={{ meetingId: id(meeting) }}>Open meeting</Link></article>),
      ...items(data).map((row) => {
        const meetingId = text(row.meeting_id ?? object(row.payload).meeting_id);
        const step = humanize(object(row.payload).task ?? row.stage ?? row.kind) || 'Background task';
        return <article className={styles.listRow} key={`job-${id(row)}`}><div><strong>{titles.get(meetingId) ?? step}</strong><p>{step} failed.</p><Details value={row} /></div><Toolbar>{meetingId && <Link to="/meeting/$meetingId" params={{ meetingId }}>Open meeting</Link>}{(row.retryable ?? object(row.error).retryable) !== false && <CommandButton operation="jobs.retry" payload={{ job_id: id(row) }}>Retry</CommandButton>}</Toolbar></article>;
      }),
    ];
    return rows.length === 0 ? <Empty title="Nothing needs attention" /> : <>{rows.slice(0, shown)}{rows.length > shown && <Toolbar><button onClick={() => setShown((count) => count + PAGE)}>Show more</button><small>Showing {shown} of {rows.length}</small></Toolbar>}</>;
  }}</AsyncView></Panel>;
}

function Upcoming() {
  const query = useResource('calendar.events', { upcoming: true });
  return <Panel><AsyncView query={query}>{(data) => items(data).length === 0 ? <Empty title="No upcoming events" /> : items(data).map((row) => <article className={styles.listRow} key={id(row)}><div><strong>{label(row)}</strong><p>{date(row.start)}, {text(row.original_timezone, 'calendar timezone')}</p><SeriesMeetings event={row} /></div><PrepareEvent event={row} /></article>)}</AsyncView></Panel>;
}

export function LibraryPage() {
  const [project, setProject] = useState('');
  const [status, setStatus] = useState('');
  const [fromDate, setFromDate] = useState('');
  const [cursor, setCursor] = useState<string | null>(null);
  const [previous, setPrevious] = useState<(string | null)[]>([]);
  const projects = useResource('projects.list');
  const setup = useResource('setup.status');
  const openProjects = items(projects.data).filter((row) => !row.archived_at);
  const payload: Payload = { limit: 100, ...(project ? { project_id: project } : {}), ...(status ? { state: status } : {}), ...(fromDate ? { from_date: fromDate } : {}), ...(cursor ? { cursor } : {}) };
  const query = useResource('meetings.list', payload);
  const reset = (): void => { setCursor(null); setPrevious([]); };
  const activeFilters = [project, status, fromDate].filter(Boolean).length;
  const hasFilters = activeFilters > 0;
  const clearFilters = (): void => { setProject(''); setStatus(''); setFromDate(''); reset(); };
  const rows = items(query.data);
  const emptyWithoutFilters = query.isSuccess && rows.length === 0 && !hasFilters;
  const asrMissing = setup.data?.asr_ready === false;
  return <><PageHeader title="Library" /><TabSet label="Library views" tabs={[
    { label: 'Meetings', content: <div>
      {!emptyWithoutFilters && <FilterDisclosure title="Filters" count={activeFilters} bar={<>{hasFilters && <button type="button" className={buttonClass.quiet} onClick={clearFilters}>Clear filters</button>}<ImportMeeting /></>}>
        <FieldInput field={{ name: 'project', label: 'Project', type: 'select', options: [{ value: '', label: 'All projects' }, ...openProjects.map((row) => ({ value: id(row), label: label(row) }))] }} value={project} onChange={(value) => { setProject(text(value)); reset(); }} />
        <FieldInput field={{ name: 'status', label: 'Status', type: 'select', options: ['', ...Object.keys(STATE_LABEL)].map((value) => ({ value, label: STATE_LABEL[value] ?? 'All statuses' })) }} value={status} onChange={(value) => { setStatus(text(value)); reset(); }} />
        <FieldInput field={{ name: 'from', label: 'From date', type: 'date' }} value={fromDate} onChange={(value) => { setFromDate(text(value)); reset(); }} />
      </FilterDisclosure>}
      <AsyncView query={query}>{(data) => {
        const meetingRows = items(data);
        if (meetingRows.length === 0) {
          if (hasFilters) {
            return <Empty title="No meetings match these filters" />;
          }
          return <Empty title="No meetings yet">
            <p>{asrMissing ? 'Set up transcription above before you record or import audio.' : 'Choose New meeting to record a call, or import an audio file.'}</p>
            <Toolbar><ImportMeeting /></Toolbar>
          </Empty>;
        }
        return <>
          <div className={styles.tableHeader}><span>Meeting</span><span>Last updated</span></div>
          <VirtualList rows={meetingRows} label="Meeting history" render={(row) => {
            const state = text(row.state ?? row.status, 'draft');
            const projectName = text(items(projects.data).find((p) => id(p) === row.project_id)?.name);
            return <article className={styles.listRow}>
              <div>
                <Link className={styles.meetingTitle} to="/meeting/$meetingId" params={{ meetingId: id(row) }}>{label(row)}</Link>
                <p>{projectName ? `${projectName}, ` : ''}{when(row.started_at ?? row.created_at)}</p>
              </div>
              <div>
                {FLAGGED.has(state) && <Badge tone={state === 'interrupted' || state === 'attention_required' ? 'warning' : state === 'recording' ? 'success' : 'neutral'}>{STATE_LABEL[state]}</Badge>}
                <p>{when(row.updated_at ?? row.created_at)}</p>
              </div>
            </article>;
          }} />
          {(previous.length > 0 || Boolean(data.next_cursor)) && <Toolbar>
            <button disabled={previous.length === 0} onClick={() => { setCursor(previous[previous.length - 1] ?? null); setPrevious((current) => current.slice(0, -1)); }}>Previous page</button>
            <button disabled={!data.next_cursor} onClick={() => { setPrevious((current) => [...current, cursor]); setCursor(text(data.next_cursor)); }}>Next page</button>
            <small>{meetingRows.length} meetings</small>
          </Toolbar>}
        </>;
      }}</AsyncView>
    </div> },
    { label: 'Upcoming', content: <Upcoming /> },
    { label: 'Attention', content: <AttentionQueue /> },
  ]} /></>;
}

