import { QueryClient, QueryObserver } from '@tanstack/react-query';
import { waitFor } from '@testing-library/react';
import { expect, it, vi } from 'vitest';
import type { EventEnvelope } from '../../../engine/contracts/types';
import { subscribeEngine } from '../src/lib/bridge';

const nativeEvents = vi.hoisted(() => ({
  listener: undefined as ((event: { payload: EventEnvelope }) => void) | undefined,
}));
vi.mock('@tauri-apps/api/core', () => ({ invoke: vi.fn(async () => ({ sequence: 0 })) }));
vi.mock('@tauri-apps/api/event', () => ({
  listen: async (_name: string, listener: (event: { payload: EventEnvelope }) => void) => {
    nativeEvents.listener = listener;
    return () => { nativeEvents.listener = undefined; };
  },
}));

it('bounds event-burst reads, catches the final revision and isolates foreign meetings', async () => {
  Object.defineProperty(window, '__TAURI_INTERNALS__', { value: {}, configurable: true });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const cleanup = await subscribeEngine(client);
  const key = ['engine', 'transcript.list', { meeting_id: 'meeting-one' }];
  const foreignKey = ['engine', 'transcript.list', { meeting_id: 'meeting-two' }];
  client.setQueryData(key, { revision: 0 });
  client.setQueryData(foreignKey, { revision: 0 });
  let revision = 0;
  let activeReads = 0;
  let maximumActiveReads = 0;
  let foreignReads = 0;
  const reads: { revision: number; release: () => void }[] = [];
  const observer = new QueryObserver(client, {
    queryKey: key,
    staleTime: Infinity,
    queryFn: async () => {
      activeReads += 1;
      maximumActiveReads = Math.max(maximumActiveReads, activeReads);
      const requestedRevision = revision;
      await new Promise<void>((release) => { reads.push({ revision: requestedRevision, release }); });
      activeReads -= 1;
      return { revision: requestedRevision };
    },
  });
  const foreignObserver = new QueryObserver(client, {
    queryKey: foreignKey,
    staleTime: Infinity,
    queryFn: async () => { foreignReads += 1; return { revision: 0 }; },
  });
  const unsubscribe = observer.subscribe(() => undefined);
  const unsubscribeForeign = foreignObserver.subscribe(() => undefined);
  const emit = (sequence: number): void => {
    revision = sequence;
    nativeEvents.listener?.({ payload: {
      protocol_version: 1, seq: sequence, event_id: `event-${sequence}`,
      type: 'transcript.utterance_updated', meeting_id: 'meeting-one',
      entity_id: 'utterance-one', revision: sequence, occurred_at_ms: sequence, data: {},
    } });
  };
  try {
    emit(1);
    await waitFor(() => expect(reads).toHaveLength(1));
    for (let sequence = 2; sequence <= 30; sequence += 1) emit(sequence);
    expect(reads).toHaveLength(1);
    reads[0]?.release();
    // Reloads are throttled to one per second; the trailing one carries the final revision.
    await waitFor(() => expect(reads).toHaveLength(2), { timeout: 3000 });
    expect(reads[1]?.revision).toBe(30);
    reads[1]?.release();
    await waitFor(() => expect(client.getQueryData(key)).toEqual({ revision: 30 }));
    expect(maximumActiveReads).toBe(1);
    expect(foreignReads).toBe(0);
    expect(client.getQueryData(foreignKey)).toEqual({ revision: 0 });
  } finally {
    cleanup();
    unsubscribe();
    unsubscribeForeign();
    for (const read of reads) read.release();
    client.clear();
    Reflect.deleteProperty(window, '__TAURI_INTERNALS__');
  }
});

it('invalidates meeting-scoped entity.list queries using nested filters.meeting_id', async () => {
  Object.defineProperty(window, '__TAURI_INTERNALS__', { value: {}, configurable: true });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const cleanup = await subscribeEngine(client);
  const ownKey = ['engine', 'entity.list', { collection: 'timeline_gaps', filters: { meeting_id: 'meeting-one' } }];
  const otherKey = ['engine', 'entity.list', { collection: 'timeline_gaps', filters: { meeting_id: 'meeting-two' } }];
  client.setQueryData(ownKey, { items: [] });
  client.setQueryData(otherKey, { items: [] });
  let ownReads = 0;
  let otherReads = 0;
  const ownObserver = new QueryObserver(client, {
    queryKey: ownKey,
    staleTime: Infinity,
    queryFn: async () => { ownReads += 1; return { items: [{ id: 'gap-1' }] }; },
  });
  const otherObserver = new QueryObserver(client, {
    queryKey: otherKey,
    staleTime: Infinity,
    queryFn: async () => { otherReads += 1; return { items: [] }; },
  });
  const unsubOwn = ownObserver.subscribe(() => undefined);
  const unsubOther = otherObserver.subscribe(() => undefined);
  try {
    nativeEvents.listener?.({
      payload: {
        protocol_version: 1,
        seq: 1,
        event_id: 'gap-event-1',
        type: 'timeline_gaps.created',
        meeting_id: 'meeting-one',
        entity_id: 'gap-1',
        revision: 1,
        occurred_at_ms: 1000,
        data: {},
      },
    });
    await waitFor(() => expect(ownReads).toBe(1));
    expect(otherReads).toBe(0);
  } finally {
    cleanup();
    unsubOwn();
    unsubOther();
    client.clear();
    Reflect.deleteProperty(window, '__TAURI_INTERNALS__');
  }
});
