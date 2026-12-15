import { useEffect, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { nativeAvailable, nativeRequest } from '../lib/bridge';
import { useMeetingMedia, useNativeResource, useResource } from '../lib/queries';
import { hydratePlaybackPreferences, setPlaybackPreferences, usePlaybackPreferences } from '../lib/preferences';
import { useInterface } from '../lib/ui-store';
import { clock, id, items, label, number, object, revision, text, type RecordData } from '../lib/data';
import { AsyncView, Badge, CommandForm, ConfirmCommand, Details, Empty, ErrorNotice, FieldInput, Modal, Notice, Panel, Toolbar } from '../components/ui';
import { channel } from './capture';
import styles from './workspace.module.css';

export function ReplayPanel({ meetingId, recording }: { meetingId: string; recording: boolean }) {
  const media = useMeetingMedia(meetingId);
  const captureSources = useResource('entity.list', { collection: 'capture_sources', filters: { meeting_id: meetingId } });
  const playbackMedia = useInterface((state) => state.playbackMedia);
  const setPlaybackMedia = useInterface((state) => state.setPlaybackMedia);
  const mediaId = playbackMedia?.meetingId === meetingId ? playbackMedia.mediaId : '';
  const setMediaId = (next: string): void => setPlaybackMedia(next ? { meetingId, mediaId: next } : null);
  const { speed, mutedSources: muted } = usePlaybackPreferences();
  const nativePreferences = useNativeResource('native_preferences_get');
  useEffect(() => {
    if (nativePreferences.data) {
      hydratePlaybackPreferences(object(nativePreferences.data.preferences ?? nativePreferences.data));
    }
  }, [nativePreferences.data]);
  const [focused, setFocused] = useState(false);
  const client = useQueryClient();
  const cached = object(client.getQueryData(['native', 'playback', meetingId]));
  const player = useQuery({ queryKey: ['native', 'playback', meetingId], queryFn: () => nativeRequest('media_playback', { request: { operation: 'state' } }), enabled: nativeAvailable() && (Boolean(mediaId) || cached.playing === true), refetchInterval: focused ? 750 : 2500, retry: false });
  const control = useMutation({ mutationFn: (operation: RecordData) => nativeRequest('media_playback', { request: { ...(mediaId ? { media_id: mediaId } : {}), ...operation } }), onSuccess: (result) => client.setQueryData(['native', 'playback', meetingId], result) });
  useEffect(() => { if (recording && nativeAvailable()) control.mutate({ operation: 'pause' }); }, [recording]);
  useEffect(() => () => {
    if (useInterface.getState().playbackMedia?.meetingId === meetingId) setPlaybackMedia(null);
    if (nativeAvailable()) void nativeRequest('media_playback', { request: { operation: 'close' } }).catch(() => undefined);
  }, [meetingId, setPlaybackMedia]);
  const state = object(player.data);
  const playing = state.playing === true;
  const segments: RecordData[] = items(media.data).map((row) => ({ ...row, end_ms: number(row.start_ms) + number(row.duration_ms), source_kind: text(items(captureSources.data).find((source) => id(source) === row.source_id)?.source_kind, text(row.source_id, 'file')) }));
  const playable = segments.filter((row) => row.state === 'committed');
  const chosen = playable.find((row) => id(row) === mediaId);
  const timelineEnd = playable.reduce((end, segment) => Math.max(end, number(segment.end_ms)), 0);
  const canToggle = !recording && !control.isPending && (Boolean(mediaId) || playing);
  const toggle = (): void => control.mutate(
    playing
      ? { operation: 'pause' }
      : { operation: 'play', position_ms: number(state.position_ms, number(chosen?.start_ms)), speed, muted_sources: muted },
  );
  return <Panel title="Retained audio" actions={recording ? <Badge>Paused while recording</Badge> : null}>
    <AsyncView query={media}>{() => playable.length === 0 ? <Empty title="Audio unavailable" /> : <div role="region" aria-label="Native audio player" className={styles.player} tabIndex={0} onFocus={() => setFocused(true)} onBlur={(event) => { if (!event.currentTarget.contains(event.relatedTarget)) setFocused(false); }} onKeyDown={(event) => { if (event.key === ' ' && !['INPUT', 'SELECT', 'BUTTON', 'TEXTAREA'].includes((event.target as HTMLElement).tagName)) { event.preventDefault(); if (canToggle) toggle(); } }}>
      <FieldInput field={{ name: 'media', label: 'Track', type: 'select', options: [{ value: '', label: 'Choose track' }, ...playable.map((row) => ({ value: id(row), label: `${channel(row.source_kind)}, ${clock(row.start_ms)} to ${clock(row.end_ms)}` }))] }} value={mediaId} onChange={(value) => { setMediaId(text(value)); control.reset(); }} />
      <Toolbar>
        <button disabled={!canToggle} onClick={toggle}>{playing ? 'Pause' : 'Play'}</button>
        <label>Speed<select value={speed} disabled={(!mediaId && !playing) || recording} onChange={(event) => { const value = Number(event.target.value); setPlaybackPreferences({ speed: value }); control.mutate({ operation: 'speed', speed: value }); }}>{[.75, 1, 1.25, 1.5, 2].map((value) => <option key={value} value={value}>{value}×</option>)}</select></label>
        <span>{clock(state.position_ms)} / {clock(timelineEnd)}</span>
      </Toolbar>
      <label>Seek<input type="range" aria-label="Replay position" min={0} max={Math.max(timelineEnd, 1)} value={number(state.position_ms)} disabled={(!mediaId && !playing) || recording} onChange={(event) => control.mutate({ operation: 'seek', position_ms: Number(event.target.value) })} /></label>
      <Toolbar>{['mic', 'system'].map((source) => <label className={styles.check} key={source}><input type="checkbox" checked={!muted.includes(source)} disabled={(!mediaId && !playing) || recording} onChange={(event) => { const next = event.target.checked ? muted.filter((entry) => entry !== source) : [...muted, source]; setPlaybackPreferences({ mutedSources: next }); control.mutate({ operation: 'sources', muted_sources: next }); }} />{channel(source)} audible</label>)}</Toolbar>
      {chosen && <Details value={chosen} />}
    </div>}</AsyncView>
    {(control.error || player.error) && <ErrorNotice error={control.error ?? player.error} />}
    <Details title="Details" value={{ items: segments }} />
    <Toolbar><Retranscribe meetingId={meetingId} hasMedia={playable.length > 0} disabled={recording} />{chosen && <ConfirmCommand trigger="Delete audio" title="Delete this audio?" message="The audio file is deleted. The transcript stays." operation="media.delete" payload={{ id: id(chosen), expected_revision: revision(chosen), confirm: true }} />}</Toolbar>
  </Panel>;
}

function Retranscribe({ meetingId, hasMedia, disabled }: { meetingId: string; hasMedia: boolean; disabled: boolean }) {
  const [open, setOpen] = useState(false);
  const [grant, setGrant] = useState<RecordData | null>(null);
  const [grantError, setGrantError] = useState<unknown>();
  const profiles = useResource('entity.list', { collection: 'model_profiles' }, open);
  return <Modal open={open} onOpenChange={setOpen} trigger={<button disabled={disabled}>{hasMedia ? 'Re-transcribe…' : 'Re-transcribe from file…'}</button>} title="Re-transcribe">{!hasMedia && <><Notice>No saved audio. Choose the original file.</Notice><button onClick={() => { void nativeRequest('file_grant', { purpose: 'import_audio' }).then((selected) => setGrant(selected.cancelled ? null : selected)).catch(setGrantError); }}>Choose original file</button></>}
  {grant && <Badge>File chosen</Badge>}
  {Boolean(grantError) && <ErrorNotice error={grantError} />}
  {profiles.error && <ErrorNotice error={profiles.error} />}
  {(hasMedia || grant) && <CommandForm operation="media.retranscribe" fixed={{ meeting_id: meetingId, ...(grant ? { file_grant: grant.grant_id ?? '' } : {}), idempotency_key: crypto.randomUUID() }} fields={[
    { name: 'profile_id', label: 'Transcription profile', type: 'select', options: [{ value: '', label: 'Choose profile' }, ...items(profiles.data).filter((profile) => profile.role === 'asr').map((profile) => ({ value: id(profile), label: label(profile) }))], required: true },
    { name: 'start_ms', label: 'Start (ms)', type: 'number', value: 0, min: 0 },
    { name: 'end_ms', label: 'End (ms, optional)', type: 'number', min: 0 },
    { name: 'language', label: 'Language (auto)', value: 'auto' },
    { name: 'temporary_decode_consent', label: 'Allow temporary decoded audio (deleted afterwards)', type: 'checkbox', value: false, required: true },
  ]} mapPayload={(payload) => { const { profile_id, end_ms, ...rest } = payload; return { ...rest, asr_policy: { model_profile_id: profile_id ?? '' }, ...(typeof end_ms === 'number' ? { end_ms } : {}) }; }} submit="Re-transcribe" confirm="I accept the provider and cost for this audio." onSuccess={() => setOpen(false)} />}</Modal>;
}

export function CandidatePanel({ meetingId }: { meetingId: string }) {
  const runs = useResource('entity.list', { collection: 'transcript_runs', filters: { meeting_id: meetingId } });
  const [candidateId, setCandidateId] = useState('');
  const selected = items(runs.data).find((run) => id(run) === candidateId);
  const diff = useResource('transcript.diff', { meeting_id: meetingId, run_id: candidateId }, !!candidateId);
  const candidates = items(runs.data).filter((run) => run.state === 'candidate' && !!run.completed_at);
  if (!candidates.length) return null;
  return <Panel title="Transcript candidates">
    <FieldInput field={{ name: 'candidate', label: 'Candidate', type: 'select', options: [{ value: '', label: 'Choose candidate' }, ...candidates.map((run, index) => ({ value: id(run), label: `Run ${index + 1}, ${text(run.source)}` }))] }} value={candidateId} onChange={(value) => setCandidateId(text(value))} />
    {selected && <AsyncView query={diff}>{(data) => <>
      <pre className={styles.preWrap} aria-label="Transcript changes">{Array.isArray(data.diff) ? data.diff.map((line) => text(line)).join('\n') : text(data.diff, 'No text differences')}</pre>
      <Details value={data} />
      <CommandForm operation="transcript.promote" fixed={{ meeting_id: meetingId, run_id: candidateId, expected_revision: revision(selected) }} fields={[{ name: 'acknowledge_manual_conflicts', label: 'I reviewed the conflicts', type: 'checkbox', value: false, required: items({ items: data.manual_conflicts }).length > 0 }]} submit="Use this transcript" confirm="I reviewed the changes." onSuccess={() => setCandidateId('')} />
    </>}</AsyncView>}
  </Panel>;
}
