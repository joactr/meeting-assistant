import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRoute, createRouter, Outlet, RouterProvider } from '@tanstack/react-router';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { useEffect } from 'react';
import { CaptureControls, CaptureReadiness, MeetingStatus } from '../src/features/capture';
import { LibraryPage, NewMeeting } from '../src/features/library';
import { useInterface } from '../src/lib/ui-store';
import type { RecordData } from '../src/lib/data';

const invoke = vi.hoisted(() => vi.fn());
const listen = vi.hoisted(() => vi.fn(async (_name: string, _cb: (event: { payload: Record<string, unknown> }) => void) => () => undefined));
vi.mock('@tauri-apps/api/core', () => ({ invoke }));
vi.mock('@tauri-apps/api/event', () => ({ listen }));

function makeClient() {
  return new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
}

function renderWithRouter(node: React.ReactNode, initialPath = '/meeting/m1') {
  const client = makeClient();
  const root = createRootRoute({ component: () => <Outlet /> });
  const meeting = createRoute({ getParentRoute: () => root, path: '/meeting/$meetingId', component: () => <>{node}</> });
  const settings = createRoute({ getParentRoute: () => root, path: '/settings', component: () => <div>Settings page</div> });
  const home = createRoute({ getParentRoute: () => root, path: '/', component: () => <>{node}</> });
  const router = createRouter({
    routeTree: root.addChildren([home, meeting, settings]),
    history: createMemoryHistory({ initialEntries: [initialPath] }),
  });
  return { client, router, ...render(<QueryClientProvider client={client}><RouterProvider router={router} /></QueryClientProvider>) };
}

function baseMeeting(overrides: RecordData = {}): RecordData {
  return {
    id: 'm1',
    title: 'Design sync',
    state: 'draft',
    revision: 1,
    config_snapshot: { source: 'both' },
    ...overrides,
  };
}

describe('Capture readiness UX improvements', () => {
  beforeEach(() => {
    Object.defineProperty(window, '__TAURI_INTERNALS__', { value: {}, configurable: true });
    invoke.mockReset();
    listen.mockReset();
    listen.mockImplementation(async () => () => undefined);
    useInterface.setState({ activeMeeting: null, selectedUtterance: null, playbackMedia: null, panel: 'Transcript', autoStart: null, shortcutsOpen: false });
  });

  it('F5: shows inline error with Retry devices and Audio settings link when device or settings query fails', async () => {
    let devicesAttempts = 0;
    invoke.mockImplementation(async (command: string, args: { command?: { operation_id?: string }; preferences?: unknown }) => {
      if (command === 'audio_devices') {
        devicesAttempts += 1;
        if (devicesAttempts === 1) throw { code: 'unavailable', message: 'audio host offline' };
        return {
          items: [
            { kind: 'mic', key: 'mic-1', name: 'USB Mic', is_default: true },
            { kind: 'system', key: 'sys-1', name: 'Speakers', is_default: true },
          ],
        };
      }
      if (command === 'native_preferences_update') return { preferences: args?.preferences ?? {} };
      const op = args?.command?.operation_id;
      if (op === 'settings.get') return { item: { settings: { capture: {}, recording: { enabled: false } } } };
      if (op === 'meetings.vocabulary_check') return { omitted: [] };
      return { items: [] };
    });

    renderWithRouter(<CaptureControls meeting={baseMeeting()} />);

    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent(/audio host offline/i);
    expect(screen.getByTestId('start-meeting')).toBeDisabled();

    const retryButton = screen.getByRole('button', { name: 'Retry devices' });
    const audioSettingsButton = screen.getByRole('button', { name: 'Audio settings' });
    expect(audioSettingsButton).toBeInTheDocument();

    fireEvent.click(retryButton);
    await waitFor(() => expect(screen.getByTestId('start-meeting')).toBeEnabled());
    expect(devicesAttempts).toBe(2);
  });

  it('F5: Audio settings button saves Audio tab preference and navigates to /settings', async () => {
    invoke.mockImplementation(async (command: string, args: { command?: { operation_id?: string }; preferences?: unknown }) => {
      if (command === 'audio_devices') return { items: [] };
      if (command === 'native_preferences_update') return { preferences: args?.preferences ?? {} };
      const op = args?.command?.operation_id;
      if (op === 'settings.get') throw { code: 'unavailable', message: 'settings store unavailable' };
      if (op === 'meetings.vocabulary_check') return { omitted: [] };
      return { items: [] };
    });

    renderWithRouter(<CaptureControls meeting={baseMeeting()} />);

    expect(await screen.findByText(/settings store unavailable/i)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Audio settings' }));
    expect(await screen.findByText('Settings page')).toBeInTheDocument();
  });

  it('Ctrl+Shift+M never stops a recording silently and opens stop confirmation instead', async () => {
    const ops: string[] = [];
    invoke.mockImplementation(async (_command: string, args: { command?: { operation_id?: string } }) => {
      const op = args?.command?.operation_id;
      if (op) ops.push(op);
      return { items: [] };
    });

    function Harness() {
      useEffect(() => {
        const onKeyDown = (event: KeyboardEvent): void => {
          const modifier = event.ctrlKey || event.metaKey;
          if (modifier && event.shiftKey && event.key.toLowerCase() === 'm') {
            event.preventDefault();
            if (document.querySelector('[data-testid="stop-meeting"]')) {
              window.dispatchEvent(new Event('meeting-stop-request'));
            }
          }
        };
        window.addEventListener('keydown', onKeyDown);
        return () => window.removeEventListener('keydown', onKeyDown);
      }, []);
      return <CaptureControls meeting={baseMeeting({ state: 'recording' })} />;
    }

    renderWithRouter(<Harness />);

    expect(await screen.findByTestId('stop-meeting')).toBeInTheDocument();
    fireEvent.keyDown(window, { key: 'M', ctrlKey: true, shiftKey: true });
    const dialog = await screen.findByRole('dialog', { name: 'Stop this meeting?' });
    expect(dialog).toBeInTheDocument();
    expect(ops).not.toContain('meetings.stop');

    fireEvent.click(within(dialog).getByRole('button', { name: 'Keep going' }));
    await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Stop this meeting?' })).not.toBeInTheDocument());
    expect(ops).not.toContain('meetings.stop');

    fireEvent.keyDown(window, { key: 'M', ctrlKey: true, shiftKey: true });
    const confirmDialog = await screen.findByRole('dialog', { name: 'Stop this meeting?' });
    fireEvent.click(within(confirmDialog).getByRole('button', { name: 'Stop' }));
    await waitFor(() => expect(ops).toContain('meetings.stop'));
  });

  it('aria-live: recording role=status announces only state transitions, not clock or audio meters', async () => {
    let emit: ((event: { payload: Record<string, unknown> }) => void) | undefined;
    listen.mockImplementation(async (_name, cb) => {
      emit = cb;
      return () => undefined;
    });
    invoke.mockImplementation(async (_command: string, args: { command?: { operation_id?: string } }) => {
      const op = args?.command?.operation_id;
      if (op === 'entity.list') return { items: [] };
      return { items: [] };
    });

    const startedAt = Date.now() - 65_000;
    renderWithRouter(<MeetingStatus meeting={baseMeeting({ state: 'recording', started_at: startedAt })} />);

    await waitFor(() => expect(emit).toBeDefined());
    act(() => {
      emit?.({ payload: { type: 'native.audio.level', data: { source_kind: 'mic', rms: 0.42, peak: 0.5 } } });
    });

    const status = screen.getByRole('status');
    expect(status).toHaveTextContent('Recording');
    expect(status).not.toHaveTextContent(/\d+:\d+/);
    expect(within(status).queryByRole('meter')).not.toBeInTheDocument();
    expect(screen.getByLabelText('Microphone audio level')).toBeInTheDocument();
  });

  it('M10 + Big Bet 1: readiness strip shows sources, test level meter, ready local ASR, Audio not saved, and download progress', async () => {
    let emit: ((event: { payload: Record<string, unknown> }) => void) | undefined;
    listen.mockImplementation(async (_name, cb) => {
      emit = cb;
      return () => undefined;
    });
    const nativeCalls: string[] = [];
    let catalogDownloading = false;
    let recordingEnabled = false;
    let remoteAsr = false;

    invoke.mockImplementation(async (command: string, args: { command?: { operation_id?: string; payload?: { collection?: string } } }) => {
      if (command === 'audio_devices') {
        return {
          items: [
            { kind: 'mic', key: 'mic-1', name: 'Studio Mic', is_default: true },
            { kind: 'system', key: 'sys-1', name: 'Desktop Output', is_default: true },
          ],
        };
      }
      if (command === 'audio_test_start' || command === 'audio_test_stop') {
        nativeCalls.push(command);
        return { active: command === 'audio_test_start' };
      }
      const op = args?.command?.operation_id;
      if (op === 'settings.get') return { item: { settings: { capture: {}, recording: { enabled: recordingEnabled } } } };
      if (op === 'setup.status') {
        return {
          asr_ready: !catalogDownloading,
          asr: remoteAsr
            ? { profile_id: 'p-remote', adapter: 'deepgram', label: 'nova-3' }
            : { profile_id: 'p-local', adapter: 'faster-whisper', label: 'whisper-small' },
        };
      }
      if (op === 'catalog.list') {
        return {
          items: catalogDownloading
            ? [{ id: 'whisper-small', name: 'Whisper Small', role: 'asr', download: { state: 'downloading', done: 50, total: 100 } }]
            : [],
        };
      }
      if (op === 'entity.list') {
        if (args?.command?.payload?.collection === 'model_profiles') {
          return {
            items: [
              { id: 'p-local', connection_id: 'c-local' },
              { id: 'p-remote', connection_id: 'c-remote' },
            ],
          };
        }
        if (args?.command?.payload?.collection === 'provider_connections') {
          return {
            items: [
              { id: 'c-local', adapter_id: 'faster-whisper', declared_execution: 'local', endpoint: 'local://faster-whisper' },
              { id: 'c-remote', adapter_id: 'deepgram', declared_execution: 'remote', endpoint: 'https://api.deepgram.com', destination_fingerprint: 'api.deepgram.com' },
            ],
          };
        }
      }
      return { items: [] };
    });

    const { client } = renderWithRouter(<CaptureReadiness meeting={baseMeeting()} />);

    const strip = await screen.findByRole('region', { name: 'Capture readiness' });
    expect(await within(strip).findByText('Studio Mic, Desktop Output')).toBeInTheDocument();
    expect(within(strip).getByText('Ready')).toBeInTheDocument();
    expect(within(strip).getByText('Local')).toBeInTheDocument();
    expect(within(strip).getByText('Audio not saved')).toBeInTheDocument();
    expect(within(strip).getByRole('button', { name: 'Audio settings' })).toBeInTheDocument();

    // Test level meter toggles audio_test_start and displays live meter
    fireEvent.click(within(strip).getByRole('button', { name: 'Test level' }));
    await waitFor(() => expect(nativeCalls).toContain('audio_test_start'));
    act(() => {
      emit?.({ payload: { type: 'native.audio.level', data: { source_kind: 'mic', rms: 0.65, peak: 0.7 } } });
    });
    expect(await within(strip).findByLabelText('Microphone audio level')).toBeInTheDocument();

    fireEvent.click(within(strip).getByRole('button', { name: 'Stop test' }));
    await waitFor(() => expect(nativeCalls).toContain('audio_test_stop'));

    // Switch to remote destination + saved audio + active model download
    remoteAsr = true;
    recordingEnabled = true;
    catalogDownloading = true;
    await act(async () => {
      await client.invalidateQueries();
    });

    expect(await within(strip).findByText('Audio saved')).toBeInTheDocument();
    expect(within(strip).getByText(/Remote \(api\.deepgram\.com\)/)).toBeInTheDocument();
    expect(within(strip).getByRole('progressbar', { name: /Whisper Small download progress/i })).toBeInTheDocument();
    expect(within(strip).getByText('50%')).toBeInTheDocument();
  });

  it('Top bar New meeting dialog shows real recording sources and starts capture on Start recording', async () => {
    invoke.mockImplementation(async (_command: string, args: { command?: { operation_id?: string } }) => {
      const op = args?.command?.operation_id;
      if (op === 'settings.get') return { item: { settings: { capture: { mode: 'mic' } } } };
      if (op === 'meetings.create') return { item: { id: 'm-new', title: 'Now' } };
      return { items: [] };
    });

    renderWithRouter(<NewMeeting />, '/');

    fireEvent.click(await screen.findByRole('button', { name: 'New meeting' }));
    const dialog = await screen.findByRole('dialog', { name: 'New meeting' });
    expect(await within(dialog).findByText('Recording sources: Microphone only')).toBeInTheDocument();

    fireEvent.change(within(dialog).getByLabelText('Meeting name (optional)'), { target: { value: 'Planning' } });
    fireEvent.click(within(dialog).getByText('More options'));
    fireEvent.change(within(dialog).getByLabelText('Capture'), { target: { value: 'both' } });
    expect(within(dialog).getByText('Recording sources: Microphone + computer audio')).toBeInTheDocument();

    fireEvent.click(within(dialog).getByRole('button', { name: 'Start recording' }));

    await waitFor(() => expect(useInterface.getState().autoStart).toBe('m-new'));
    const createCall = invoke.mock.calls.find(([, args]) => {
      const command = typeof args === 'object' && args !== null && 'command' in args ? args.command : undefined;
      return typeof command === 'object' && command !== null && 'operation_id' in command && command.operation_id === 'meetings.create';
    });
    expect(JSON.stringify(createCall)).toContain('Planning');
    expect(JSON.stringify(createCall)).toContain('"source":"both"');
  });

  it('New meeting Create without recording creates without starting capture', async () => {
    invoke.mockImplementation(async (_command: string, args: { command?: { operation_id?: string } }) => {
      const op = args?.command?.operation_id;
      if (op === 'settings.get') return { item: { settings: { capture: { mode: 'system' } } } };
      if (op === 'meetings.create') return { item: { id: 'm-later', title: 'Later' } };
      return { items: [] };
    });
    useInterface.setState({ autoStart: null });
    renderWithRouter(<NewMeeting />, '/');
    fireEvent.click(await screen.findByRole('button', { name: 'New meeting' }));
    const dialog = await screen.findByRole('dialog', { name: 'New meeting' });
    expect(await within(dialog).findByText('Recording sources: Computer audio only')).toBeInTheDocument();
    fireEvent.click(within(dialog).getByRole('button', { name: 'Create without recording' }));

    await waitFor(() => expect(screen.queryByRole('dialog', { name: 'New meeting' })).toBeNull());
    expect(useInterface.getState().autoStart).toBeNull();
  });

  it('New meeting without transcription offers only Create without recording and never auto-starts', async () => {
    invoke.mockImplementation(async (_command: string, args: { command?: { operation_id?: string } }) => {
      const op = args?.command?.operation_id;
      if (op === 'setup.status') return { asr_ready: false };
      if (op === 'settings.get') return { item: { settings: { capture: { mode: 'mic' } } } };
      if (op === 'meetings.create') return { item: { id: 'm-noasr', title: 'No ASR' } };
      return { items: [] };
    });
    useInterface.setState({ autoStart: null, getStartedOpen: false });
    renderWithRouter(<NewMeeting />, '/');
    fireEvent.click(await screen.findByRole('button', { name: 'New meeting' }));
    const dialog = await screen.findByRole('dialog', { name: 'New meeting' });
    expect(await within(dialog).findByText(/Transcription isn't set up/)).toBeInTheDocument();
    expect(within(dialog).queryByRole('button', { name: 'Start recording' })).toBeNull();
    fireEvent.click(within(dialog).getByRole('button', { name: 'Create without recording' }));
    await waitFor(() => expect(screen.queryByRole('dialog', { name: 'New meeting' })).toBeNull());
    expect(useInterface.getState().autoStart).toBeNull();
  });

  it('Library hides filters when empty without filters and offers an actionable first step without duplicate setup or New meeting buttons', async () => {
    invoke.mockImplementation(async (_command: string, args: { command?: { operation_id?: string } }) => {
      const op = args?.command?.operation_id;
      if (op === 'setup.status') return { asr_ready: false };
      if (op === 'meetings.list') return { items: [] };
      return { items: [] };
    });

    renderWithRouter(<LibraryPage />, '/');

    expect(await screen.findByText('No meetings yet')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Filters/i })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Set up transcription' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'New meeting' })).toBeNull();
    expect(screen.getByRole('button', { name: 'Import audio' })).toBeInTheDocument();
  });

  it('Library groups project, status and date under compact Filters with active count and Clear filters', async () => {
    invoke.mockImplementation(async (_command: string, args: { command?: { operation_id?: string; payload?: Record<string, unknown> } }) => {
      const op = args?.command?.operation_id;
      const payload = args?.command?.payload ?? {};
      if (op === 'projects.list') return { items: [{ id: 'p-1', name: 'Apollo' }] };
      if (op === 'meetings.list') {
        if (payload.project_id === 'p-1') return { items: [] };
        return { items: [{ id: 'm-1', title: 'Weekly Sync', state: 'complete', created_at: '2026-10-01T10:00:00Z', updated_at: '2026-10-01T11:00:00Z' }] };
      }
      return { items: [] };
    });

    renderWithRouter(<LibraryPage />, '/');

    expect(await screen.findByRole('link', { name: 'Weekly Sync' })).toBeInTheDocument();
    const filtersButton = screen.getByRole('button', { name: 'Filters' });
    expect(filtersButton).toHaveAttribute('aria-expanded', 'false');
    expect(screen.queryByRole('button', { name: 'Clear filters' })).toBeNull();

    fireEvent.click(filtersButton);
    expect(filtersButton).toHaveAttribute('aria-expanded', 'true');
    fireEvent.change(screen.getByLabelText('Project'), { target: { value: 'p-1' } });

    expect(await screen.findByText('No meetings match these filters')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Filters\s*1/ })).toBeInTheDocument();

    const clearButtons = screen.getAllByRole('button', { name: 'Clear filters' });
    fireEvent.click(clearButtons[0]!);

    expect(await screen.findByRole('link', { name: 'Weekly Sync' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Clear filters' })).toBeNull();
  });
});
