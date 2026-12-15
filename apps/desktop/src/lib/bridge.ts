import { invoke } from '@tauri-apps/api/core';
import { listen } from '@tauri-apps/api/event';
import type { QueryClient } from '@tanstack/react-query';
import type { ApplicationCommand, EventEnvelope } from '../../../../engine/contracts/types';
import { object, text, number, type Payload, type RecordData } from './data';
import { clearMeetingDraft, resetWorkspaceDrafts } from './drafts';

export class ApplicationError extends Error {
  readonly code: string;
  readonly retryable: boolean;
  readonly details: RecordData;
  readonly traceId: string;

  constructor(value: unknown) {
    let parsed = value;
    if (typeof value === 'string') {
      try { parsed = JSON.parse(value) as unknown; } catch { parsed = { message: value }; }
    }
    const data = object(parsed);
    super(text(data.message, value instanceof Error ? value.message : 'The operation could not be completed.'));
    this.name = 'ApplicationError';
    this.code = text(data.code, 'unavailable');
    this.retryable = data.retryable === true;
    this.details = object(data.details);
    this.traceId = text(data.trace_id);
  }
}

export function nativeAvailable(): boolean {
  return '__TAURI_INTERNALS__' in window;
}

/** The native host's answer to requests that arrive before the engine process has finished starting. */
export function engineStarting(error: unknown): boolean {
  return error instanceof ApplicationError && error.message === 'engine is not ready';
}

export async function nativeRequest<T = RecordData>(command: string, args: Payload = {}): Promise<T> {
  if (!nativeAvailable()) {
    throw new ApplicationError({
      code: 'native_unavailable',
      message: 'This feature requires the installed desktop application. Browser development has no native engine, capture, files, credentials or playback.',
      retryable: false,
    });
  }
  try { return await invoke<T>(command, args); } catch (error) { throw new ApplicationError(error); }
}

export async function request(operationId: string, payload: Payload = {}): Promise<RecordData> {
  const command: ApplicationCommand = { operation_id: operationId, payload };
  const result = await nativeRequest('engine_request', { command: { ...command } });
  if (operationId === 'meetings.delete') {
    const deletedId = text(payload.id) || text(payload.meeting_id);
    if (deletedId) clearMeetingDraft(deletedId);
  } else if (operationId === 'backup.restore' && payload.validate_only !== true) {
    resetWorkspaceDrafts();
  }
  return result;
}

export type EngineEvent = EventEnvelope;

// The bounded cursor is transport metadata, not a second copy of domain state.
export class EventCursor {
  sequence = 0;
  workspaceEpoch: string | null = null;
  private readonly seen = new Set<string>();
  private readonly revisions = new Map<string, number>();

  accept(event: EngineEvent): boolean {
    if (event.protocol_version !== 1) return false;
    const epoch = typeof event.workspace_epoch === 'string' && event.workspace_epoch ? event.workspace_epoch : null;
    if (epoch) {
      if (this.workspaceEpoch && this.workspaceEpoch !== epoch) {
        this.snapshot(0, epoch);
      } else if (!this.workspaceEpoch) {
        this.workspaceEpoch = epoch;
      }
    }
    if (this.seen.has(event.event_id)) return false;
    if (event.seq && event.seq < this.sequence) return false;
    const key = `${event.meeting_id ?? ''}:${event.entity_id ?? ''}`;
    const previous = this.revisions.get(key) ?? -1;
    if (event.revision != null && event.revision <= previous) return false;
    this.seen.add(event.event_id);
    if (this.seen.size > 4096) {
      const oldest = this.seen.values().next().value;
      if (oldest !== undefined) this.seen.delete(oldest);
    }
    if (event.entity_id && event.revision != null) this.revisions.set(key, event.revision);
    if (this.revisions.size > 4096) this.revisions.delete(this.revisions.keys().next().value ?? '');
    this.sequence = Math.max(this.sequence, event.seq || 0);
    return true;
  }

  snapshot(sequence: number, workspaceEpoch?: string | null): void {
    // Accept the snapshot watermark unconditionally, including lower values after a restore/resync.
    this.sequence = Math.max(0, sequence);
    if (typeof workspaceEpoch === 'string' && workspaceEpoch) {
      this.workspaceEpoch = workspaceEpoch;
    }
    this.seen.clear();
    this.revisions.clear();
  }
}

/** Meeting ID encoded either directly on the query payload or under `filters.meeting_id`. */
export function queryMeetingId(queryKey: readonly unknown[]): string {
  const payload = object(queryKey[2]);
  return text(payload.meeting_id) || text(object(payload.filters).meeting_id);
}

// Entity events that only ever change their own meeting's views (transcript, speakers, capture).
// While recording these arrive several times a second; they must not reload global lists too.
const MEETING_ONLY = /^(utterances|utterance_revisions|words|transcript|speaker_\w+|meeting_speakers|timeline_gaps|citations|objects|entity_sources|capture_sources|media_segments)\./;

export async function subscribeEngine(client: QueryClient): Promise<() => void> {
  if (!nativeAvailable()) return () => undefined;
  const cursor = new EventCursor();
  let disposed = false;
  let refreshing = false;
  // Scope (meeting ID, or null for everything) -> whether global queries need reloading too.
  let pendingScopes = new Map<string | null, boolean>();
  const refresh = async (meetingId: string | null = null, global = true): Promise<void> => {
    pendingScopes.set(meetingId, global || pendingScopes.get(meetingId) === true);
    if (refreshing || disposed) return;
    refreshing = true;
    try {
      while (pendingScopes.size && !disposed) {
        const scopes = pendingScopes;
        pendingScopes = new Map();
        const anyGlobal = [...scopes.values()].some(Boolean);
        // Do not cancel native requests already in flight. Events received while
        // they finish are drained in the next batch, including the final update.
        await client.invalidateQueries({
          predicate: (query) => {
            if (query.queryKey[0] !== 'engine') return false;
            if (scopes.has(null)) return true;
            const scoped = queryMeetingId(query.queryKey);
            return scoped ? scopes.has(scoped) : anyGlobal;
          },
        }, { cancelRefetch: false });
        // At most one reload per second: a live meeting emits several events a second and
        // each reload is served by the same engine loop that reads the audio.
        await new Promise((resolve) => setTimeout(resolve, 1000));
      }
    } finally { refreshing = false; }
  };
  // Coalesced, non-cancelling refresh for live transcript arrivals: keeps new utterances
  // responsive without cancelling in-flight native requests or piling up concurrent reloads.
  let refreshingTranscripts = false;
  let pendingTranscripts = new Set<string>();
  const refreshTranscript = async (meetingId: string): Promise<void> => {
    pendingTranscripts.add(meetingId);
    if (refreshingTranscripts || disposed) return;
    refreshingTranscripts = true;
    try {
      while (pendingTranscripts.size && !disposed) {
        const meetings = pendingTranscripts;
        pendingTranscripts = new Set();
        await client.invalidateQueries({
          predicate: (query) =>
            query.queryKey[0] === 'engine'
            && query.queryKey[1] === 'transcript.list'
            && meetings.has(queryMeetingId(query.queryKey)),
        }, { cancelRefetch: false });
        await new Promise((resolve) => setTimeout(resolve, 250));
      }
    } finally { refreshingTranscripts = false; }
  };
  let reconciling = false;
  const reconcile = async (watermark?: number): Promise<void> => {
    if (reconciling) return;
    reconciling = true;
    try {
      const snapshot = await request('events.snapshot', { after_seq: watermark ?? cursor.sequence });
      const next = snapshot.sequence ?? snapshot.seq ?? snapshot.watermark ?? watermark;
      const snapshotEpoch = typeof snapshot.workspace_epoch === 'string' && snapshot.workspace_epoch ? snapshot.workspace_epoch : null;
      if (snapshotEpoch && cursor.workspaceEpoch && cursor.workspaceEpoch !== snapshotEpoch) {
        resetWorkspaceDrafts();
      }
      cursor.snapshot(number(next), snapshotEpoch);
      await refresh();
    } finally { reconciling = false; }
  };
  const unlisten = await listen<EngineEvent & { watermark?: number; reason?: string; workspace_epoch?: string }>('engine-event', ({ payload }) => {
    const payloadEpoch = typeof payload.workspace_epoch === 'string' && payload.workspace_epoch ? payload.workspace_epoch : null;
    const epochChanged = Boolean(payloadEpoch && cursor.workspaceEpoch && cursor.workspaceEpoch !== payloadEpoch);
    if (payload.type === 'resync_required' || payload.type === 'engine.reconnected' || payload.type === 'native.engine.ready') {
      const watermark = typeof payload.watermark === 'number' ? payload.watermark : undefined;
      if (payload.type === 'resync_required') {
        // Reset drafts when the workspace was replaced (explicit epoch change or workspace_replaced,
        // with cursor_ahead retained as fallback). Never reset on slow_consumer or retention_gap
        // when the epoch is unchanged.
        if (epochChanged || payload.reason === 'workspace_replaced' || payload.reason === 'cursor_ahead') {
          resetWorkspaceDrafts();
        }
        if (watermark !== undefined) {
          cursor.snapshot(watermark, payloadEpoch);
        } else if (payloadEpoch) {
          cursor.workspaceEpoch = payloadEpoch;
        }
      } else if (epochChanged) {
        resetWorkspaceDrafts();
        cursor.snapshot(watermark ?? 0, payloadEpoch);
      }
      void reconcile(watermark).catch(() => refresh());
      return;
    }
    if (epochChanged) resetWorkspaceDrafts();
    if (!cursor.accept(payload)) return;
    if (payload.type === 'workspace.restored') resetWorkspaceDrafts();
    if (payload.type === 'meetings.deleted') {
      const deletedId = text(payload.entity_id) || text(payload.meeting_id);
      if (deletedId) clearMeetingDraft(deletedId);
    }
    // Live captions and level meters render straight from the event; nothing stored to reload.
    // (Level events arrive several times a second and otherwise reloaded every query, including
    // the second-long setup.status, on a 2 s loop for the whole meeting.)
    if (payload.type === 'transcript.interim' || payload.type === 'native.audio.level') return;
    if (payload.type === 'native.media.playback') {
      const data = object(payload.data);
      client.setQueriesData({ queryKey: ['native', 'playback'] }, (current) => ({ ...object(current), ...data }));
      return;
    }
    // A new line is what people watch for: reload the transcript through the coalesced, non-cancelling path.
    // (Its transcript.utterance_final shares the entity revision and is deduplicated above.)
    if (payload.type === 'utterances.created' && payload.meeting_id) void refreshTranscript(payload.meeting_id);
    // Query keys include meeting IDs. Foreign events never replace another meeting's rows.
    void refresh(payload.meeting_id ?? null, !payload.meeting_id || !MEETING_ONLY.test(payload.type));
  });
  const onFocus = (): void => { void reconcile().catch(() => undefined); };
  window.addEventListener('focus', onFocus);
  await reconcile().catch(() => undefined);
  return () => { disposed = true; pendingScopes.clear(); pendingTranscripts.clear(); unlisten(); window.removeEventListener('focus', onFocus); };
}
