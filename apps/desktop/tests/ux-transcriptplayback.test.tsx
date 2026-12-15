import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { ReplayPanel } from '../src/features/media';
import { Transcript, formatSplitTime, parseSplitTime } from '../src/features/transcript';
import { resetPlaybackPreferencesForTests, setPlaybackPreferences } from '../src/lib/preferences';
import { useInterface } from '../src/lib/ui-store';

const invoke = vi.hoisted(() => vi.fn());
const listen = vi.hoisted(() => vi.fn(async (_name: string, _cb: (event: { payload: Record<string, unknown> }) => void) => () => undefined));

vi.mock('@tauri-apps/api/core', () => ({ invoke }));
vi.mock('@tauri-apps/api/event', () => ({ listen }));

function makeClient() {
  return new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
}

describe('transcript and playback UX improvements', () => {
  beforeEach(() => {
    Object.defineProperty(window, '__TAURI_INTERNALS__', { value: {}, configurable: true });
    // TanStack Virtual reads the scroll element's rect via getBoundingClientRect/offsetHeight;
    // jsdom defaults those to 0, which leaves getVirtualItems() empty unless sized.
    vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (this: HTMLElement) {
      const height = this.getAttribute('aria-label') === 'Meeting transcript' ? 600 : 80;
      return { width: 800, height, top: 0, left: 0, bottom: height, right: 800, x: 0, y: 0, toJSON: () => ({}) } as DOMRect;
    });
    Object.defineProperty(HTMLElement.prototype, 'offsetHeight', { configurable: true, get: () => 600 });
    Object.defineProperty(HTMLElement.prototype, 'clientHeight', { configurable: true, get: () => 600 });
    globalThis.ResizeObserver = class {
      private cb: ResizeObserverCallback;
      constructor(cb: ResizeObserverCallback) { this.cb = cb; }
      observe(target: Element) {
        this.cb(
          [{ target, contentRect: { width: 800, height: 600, top: 0, left: 0, bottom: 600, right: 800, x: 0, y: 0, toJSON: () => ({}) } as DOMRectReadOnly } as ResizeObserverEntry],
          this,
        );
      }
      unobserve() {}
      disconnect() {}
    };
    invoke.mockReset();
    listen.mockReset();
    listen.mockImplementation(async () => () => undefined);
    resetPlaybackPreferencesForTests();
    useInterface.setState({ activeMeeting: null, selectedUtterance: null, playbackMedia: null, panel: 'Transcript' });
  });

  it('M5: playing from a transcript timestamp sends the UI speed and muted sources', async () => {
    const user = userEvent.setup();
    const playbackCalls: Record<string, unknown>[] = [];
    let storedPrefs: Record<string, unknown> = { schema_version: 1, selected_tabs: {} };

    invoke.mockImplementation(async (command: string, args?: Record<string, unknown>) => {
      if (command === 'native_preferences_get') {
        return { preferences: storedPrefs };
      }
      if (command === 'native_preferences_set') {
        storedPrefs = (args?.preferences as Record<string, unknown>) ?? storedPrefs;
        return { preferences: storedPrefs };
      }
      if (command === 'media_playback') {
        const req = (args?.request as Record<string, unknown>) ?? {};
        playbackCalls.push(req);
        return { playing: req.operation === 'play', position_ms: req.position_ms ?? 0, speed: req.speed ?? 1 };
      }
      const engineCmd = args?.command as { operation_id?: string; payload?: Record<string, unknown> } | undefined;
      const op = engineCmd?.operation_id;
      if (op === 'transcript.list') {
        return {
          items: [
            {
              id: 'u-1',
              meeting_id: 'm-1',
              source_id: 'src-mic',
              start_ms: 12000,
              end_ms: 18000,
              text: 'Let us ship the fix today.',
              revision: 1,
              speaker_assignments: [{ speaker_id: 'spk-1' }],
              words: [],
            },
          ],
          next_cursor: null,
        };
      }
      if (op === 'speakers.list') {
        return { items: [{ id: 'spk-1', display_name: 'Alex', revision: 1 }] };
      }
      if (op === 'entity.list') {
        const collection = engineCmd?.payload?.collection;
        if (collection === 'media_segments') {
          return {
            items: [
              {
                id: 'media-1',
                meeting_id: 'm-1',
                source_id: 'src-mic',
                start_ms: 0,
                duration_ms: 60000,
                state: 'committed',
                revision: 1,
              },
            ],
          };
        }
        if (collection === 'capture_sources') {
          return { items: [{ id: 'src-mic', source_kind: 'mic' }] };
        }
      }
      return { items: [] };
    });

    const client = makeClient();
    render(
      <QueryClientProvider client={client}>
        <Transcript meetingId="m-1" recording={false} />
        <ReplayPanel meetingId="m-1" recording={false} />
      </QueryClientProvider>,
    );

    const trackSelect = await screen.findByLabelText('Track');
    await user.selectOptions(trackSelect, 'media-1');

    const speedSelect = screen.getByLabelText('Speed');
    await user.selectOptions(speedSelect, '1.5');

    const systemToggle = screen.getByLabelText('Computer audio audible');
    await user.click(systemToggle);

    playbackCalls.length = 0;

    const timestampButton = await screen.findByRole('button', { name: 'Play from 00:12' });
    await user.click(timestampButton);

    await waitFor(() => {
      const playCall = playbackCalls.find((call) => call.operation === 'play');
      expect(playCall).toEqual({
        operation: 'play',
        media_id: 'media-1',
        position_ms: 11000,
        end_ms: 19000,
        speed: 1.5,
        muted_sources: ['system'],
      });
    });

    // Pause first, then verify ReplayPanel's own Play button sends the same shared preferences.
    await user.click(screen.getByRole('button', { name: 'Pause' }));
    playbackCalls.length = 0;
    const playButton = await screen.findByRole('button', { name: 'Play' });
    await user.click(playButton);

    await waitFor(() => {
      const playCall = playbackCalls.find((call) => call.operation === 'play');
      expect(playCall).toMatchObject({
        operation: 'play',
        media_id: 'media-1',
        speed: 1.5,
        muted_sources: ['system'],
      });
    });
  });

  it('M5: hydrates saved playback speed and muted sources from native preferences on first play', async () => {
    const user = userEvent.setup();
    const playbackCalls: Record<string, unknown>[] = [];

    invoke.mockImplementation(async (command: string, args?: Record<string, unknown>) => {
      if (command === 'native_preferences_get') {
        return {
          preferences: {
            schema_version: 1,
            selected_tabs: {
              'playback.speed': '1.25',
              'playback.muted_sources': 'mic',
            },
          },
        };
      }
      if (command === 'media_playback') {
        const req = (args?.request as Record<string, unknown>) ?? {};
        playbackCalls.push(req);
        return { playing: true, position_ms: req.position_ms ?? 0, speed: req.speed ?? 1 };
      }
      const engineCmd = args?.command as { operation_id?: string; payload?: Record<string, unknown> } | undefined;
      const op = engineCmd?.operation_id;
      if (op === 'transcript.list') {
        return {
          items: [
            {
              id: 'u-2',
              meeting_id: 'm-2',
              source_id: 'src-mic',
              start_ms: 5000,
              end_ms: 9000,
              text: 'Hydrated preferences test.',
              revision: 1,
              speaker_assignments: [],
              words: [],
            },
          ],
          next_cursor: null,
        };
      }
      if (op === 'entity.list' && engineCmd?.payload?.collection === 'media_segments') {
        return {
          items: [{ id: 'media-2', meeting_id: 'm-2', source_id: 'src-mic', start_ms: 0, duration_ms: 30000, state: 'committed', revision: 1 }],
        };
      }
      return { items: [] };
    });

    const client = makeClient();
    render(
      <QueryClientProvider client={client}>
        <Transcript meetingId="m-2" recording={false} />
      </QueryClientProvider>,
    );

    const timestampButton = await screen.findByRole('button', { name: 'Play from 00:05' });
    // Wait a tick for native_preferences_get query to resolve and hydrate.
    await waitFor(() => {
      expect(invoke).toHaveBeenCalledWith('native_preferences_get', {});
    });
    await user.click(timestampButton);

    await waitFor(() => {
      expect(playbackCalls).toContainEqual({
        operation: 'play',
        media_id: 'media-2',
        position_ms: 4000,
        end_ms: 10000,
        speed: 1.25,
        muted_sources: ['mic'],
      });
    });
  });

  it('M8: splits a line by placing cursor in the text with a readable time and calls it "line"', async () => {
    const user = userEvent.setup();
    const splitPayloads: Record<string, unknown>[] = [];
    const lineText = 'First speaker thought. Second speaker reply.';

    invoke.mockImplementation(async (command: string, args?: Record<string, unknown>) => {
      if (command === 'native_preferences_get') {
        return { preferences: { schema_version: 1, selected_tabs: {} } };
      }
      const engineCmd = args?.command as { operation_id?: string; payload?: Record<string, unknown> } | undefined;
      const op = engineCmd?.operation_id;
      if (op === 'transcript.list') {
        return {
          items: [
            {
              id: 'u-split',
              meeting_id: 'm-split',
              source_id: 'src-mic',
              start_ms: 10000,
              end_ms: 20000,
              text: lineText,
              revision: 3,
              speaker_assignments: [{ speaker_id: 'spk-1' }],
              words: [],
            },
          ],
          next_cursor: null,
        };
      }
      if (op === 'speakers.list') {
        return { items: [{ id: 'spk-1', display_name: 'Sam', revision: 1 }] };
      }
      if (op === 'transcript.split') {
        splitPayloads.push(engineCmd?.payload ?? {});
        return { items: [] };
      }
      return { items: [] };
    });

    const client = makeClient();
    render(
      <QueryClientProvider client={client}>
        <Transcript meetingId="m-split" recording={false} />
      </QueryClientProvider>,
    );

    const moreButton = await screen.findByRole('button', { name: 'More' });
    await user.click(moreButton);

    const splitMenuItem = await screen.findByRole('menuitem', { name: 'Split line…' });
    expect(screen.queryByRole('menuitem', { name: /utterance/i })).not.toBeInTheDocument();
    await user.click(splitMenuItem);

    expect(await screen.findByRole('heading', { name: 'Split line' })).toBeInTheDocument();

    const textArea = screen.getByLabelText('Place cursor where the new line starts') as HTMLTextAreaElement;
    const splitIndex = lineText.indexOf('Second');
    textArea.setSelectionRange(splitIndex, splitIndex);
    fireEvent.select(textArea);

    const preview = screen.getByLabelText('Split preview');
    expect(preview).toHaveTextContent('First speaker thought.');
    expect(preview).toHaveTextContent('Second speaker reply.');

    // Readable time input should be formatted as MM:SS(.d), not raw milliseconds.
    const timeInput = screen.getByLabelText(/Split time \(00:10 to 00:20\)/) as HTMLInputElement;
    expect(timeInput.value).toMatch(/^00:1\d(?:\.\d)?$/);

    // User can also adjust the readable time directly.
    await user.clear(timeInput);
    await user.type(timeInput, '00:16.5');

    await user.click(screen.getByRole('button', { name: 'Split line' }));

    await waitFor(() => {
      expect(splitPayloads).toEqual([
        {
          id: 'u-split',
          meeting_id: 'm-split',
          expected_revision: 3,
          timestamp_ms: 16500,
          text_offset: splitIndex,
        },
      ]);
    });
  });

  it('M8: snaps cursor split to timed word boundaries when words have timing', async () => {
    const user = userEvent.setup();
    const splitPayloads: Record<string, unknown>[] = [];
    const lineText = 'Hello world again';

    invoke.mockImplementation(async (command: string, args?: Record<string, unknown>) => {
      if (command === 'native_preferences_get') {
        return { preferences: { schema_version: 1, selected_tabs: {} } };
      }
      const engineCmd = args?.command as { operation_id?: string; payload?: Record<string, unknown> } | undefined;
      const op = engineCmd?.operation_id;
      if (op === 'transcript.list') {
        return {
          items: [
            {
              id: 'u-timed',
              meeting_id: 'm-timed',
              source_id: 'src-mic',
              start_ms: 1000,
              end_ms: 4000,
              text: lineText,
              revision: 2,
              speaker_assignments: [],
              words: [
                { text: 'Hello', start_ms: 1000, end_ms: 1800 },
                { text: 'world', start_ms: 2100, end_ms: 2900 },
                { text: 'again', start_ms: 3200, end_ms: 4000 },
              ],
            },
          ],
          next_cursor: null,
        };
      }
      if (op === 'transcript.split') {
        splitPayloads.push(engineCmd?.payload ?? {});
        return { items: [] };
      }
      return { items: [] };
    });

    const client = makeClient();
    render(
      <QueryClientProvider client={client}>
        <Transcript meetingId="m-timed" recording={false} />
      </QueryClientProvider>,
    );

    await user.click(await screen.findByRole('button', { name: 'More' }));
    await user.click(await screen.findByRole('menuitem', { name: 'Split line…' }));

    const textArea = await screen.findByLabelText('Place cursor where the new line starts') as HTMLTextAreaElement;
    // Place cursor near "again" (offset 12); should snap to word boundary "again" at 3200 ms.
    textArea.setSelectionRange(13, 13);
    fireEvent.select(textArea);

    const timeInput = screen.getByLabelText(/Split time/) as HTMLInputElement;
    expect(timeInput.value).toBe('00:03.2');

    await user.click(screen.getByRole('button', { name: 'Split line' }));

    await waitFor(() => {
      expect(splitPayloads).toEqual([
        {
          id: 'u-timed',
          meeting_id: 'm-timed',
          expected_revision: 2,
          timestamp_ms: 3200,
          text_offset: 12,
        },
      ]);
    });
  });

  it('M8: formats and parses readable split times', () => {
    expect(formatSplitTime(15000)).toBe('00:15');
    expect(formatSplitTime(15400)).toBe('00:15.4');
    expect(formatSplitTime(3661200)).toBe('1:01:01.2');
    expect(parseSplitTime('00:15')).toBe(15000);
    expect(parseSplitTime('00:15.4')).toBe(15400);
    expect(parseSplitTime('1:01:01.2')).toBe(3661200);
    expect(parseSplitTime('15.5')).toBe(15500);
    expect(parseSplitTime('00:75')).toBeNull();
    expect(parseSplitTime('not a time')).toBeNull();
  });

  it('preferences helper normalizes invalid speeds and sources', () => {
    const next = setPlaybackPreferences({ speed: 99, mutedSources: ['mic', 'invalid', 'mic'] });
    expect(next).toEqual({ speed: 1, mutedSources: ['mic'] });
  });
});
