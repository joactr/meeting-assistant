import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRoute, createRouter, Link, Outlet, RouterProvider } from '@tanstack/react-router';
import type { ReactNode } from 'react';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { resetWorkspaceDrafts } from '../src/lib/drafts';
import { useInterface } from '../src/lib/ui-store';
import { ImportMeeting } from '../src/features/library';
import { SettingsPage } from '../src/features/settings';

const invoke = vi.hoisted(() => vi.fn());
const listen = vi.hoisted(() => vi.fn(async (_name: string, _cb: (event: { payload: Record<string, unknown> }) => void) => () => undefined));
vi.mock('@tauri-apps/api/core', () => ({ invoke }));
vi.mock('@tauri-apps/api/event', () => ({ listen }));

function makeClient() {
  return new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
}

function renderWithRouter(initialPath: string, components: { settings?: () => ReactNode; library?: () => ReactNode }) {
  const client = makeClient();
  const root = createRootRoute({
    component: () => (
      <div>
        <nav>
          <Link to="/">Library</Link>
          <Link to="/settings">Settings</Link>
        </nav>
        <Outlet />
      </div>
    ),
  });
  const libraryRoute = createRoute({
    getParentRoute: () => root,
    path: '/',
    component: components.library ?? (() => <div>Library destination</div>),
  });
  const settingsRoute = createRoute({
    getParentRoute: () => root,
    path: '/settings',
    component: components.settings ?? (() => <SettingsPage />),
  });
  const meetingRoute = createRoute({
    getParentRoute: () => root,
    path: '/meeting/$meetingId',
    component: () => <div>Meeting destination</div>,
  });
  const router = createRouter({
    routeTree: root.addChildren([libraryRoute, settingsRoute, meetingRoute]),
    history: createMemoryHistory({ initialEntries: [initialPath] }),
  });
  const utils = render(
    <QueryClientProvider client={client}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  return { ...utils, client, router };
}

describe('F6 Settings drafts and leave prompt', () => {
  beforeEach(() => {
    Object.defineProperty(window, '__TAURI_INTERNALS__', { value: {}, configurable: true });
    if (typeof globalThis.ResizeObserver === 'undefined') {
      globalThis.ResizeObserver = class {
        observe() {}
        unobserve() {}
        disconnect() {}
      };
    }
    invoke.mockReset();
    listen.mockReset();
    listen.mockImplementation(async () => () => undefined);
    resetWorkspaceDrafts();
    useInterface.setState({ activeMeeting: null, selectedUtterance: null, playbackMedia: null, panel: 'Transcript', settingsDrafts: {} });
  });

  function mockSettingsBackend(saveHandler?: (payload: unknown) => unknown) {
    invoke.mockImplementation(async (command: string, args?: { command?: { operation_id?: string; payload?: unknown } }) => {
      if (command === 'native_preferences_get') {
        return { preferences: { theme: 'dark', selected_tabs: {}, tray_enabled: false, always_on_top: false, updates: { consent: false, privacy_mode: false, channel: 'stable' } } };
      }
      if (command === 'native_preferences_update') return { ok: true };
      if (command === 'audio_devices') return { items: [{ key: 'mic-1', name: 'USB Mic', kind: 'mic', is_default: true }] };
      const op = args?.command?.operation_id;
      if (op === 'settings.get') {
        return {
          item: {
            revision: 1,
            nonsecret_settings: {
              capture: { mode: 'both', meeting_language: 'auto' },
              recording: { enabled: false },
              retention_days: 7,
              analysis: { output_language: 'auto', topic_sentiment: false, live_cues_enabled: true, question_detection_enabled: true },
              speakers: { diarization_enabled: false, voice_profiles_enabled: false },
              retrieval: { mode: 'keyword', semantic_enabled: false },
              privacy: { network_disabled: false },
              exports: { include_transcript: false, default_format: 'markdown' },
            },
          },
        };
      }
      if (op === 'settings.save') {
        return saveHandler ? saveHandler(args?.command?.payload) : { item: { revision: 2 } };
      }
      if (op === 'setup.status') return { asr_ready: true, llm_ready: true, ollama: { available: false, models: [] } };
      if (op === 'workspace.status') return { item: { build_id: 'test-1' } };
      return { items: [] };
    });
  }

  it('preserves unsaved settings drafts across tab switches, marks tabs and forms with Unsaved changes, and clears after save', async () => {
    const savedPayloads: unknown[] = [];
    mockSettingsBackend((payload) => {
      savedPayloads.push(payload);
      return { item: { revision: 2 } };
    });
    const user = userEvent.setup();
    renderWithRouter('/settings', {});

    const audioTab = await screen.findByRole('tab', { name: /Audio/i });
    await user.click(audioTab);

    const recordFrom = await screen.findByLabelText('Record from');
    expect(recordFrom).toHaveValue('both');
    await user.selectOptions(recordFrom, 'mic');
    expect(recordFrom).toHaveValue('mic');

    // Both the form and the Audio tab show "Unsaved changes".
    expect(screen.getAllByText('Unsaved changes').length).toBeGreaterThanOrEqual(2);
    expect(screen.getByRole('tab', { name: /Audio.*Unsaved changes/i })).toBeInTheDocument();

    // Switch away to Meetings tab, then back to Audio tab.
    await user.click(screen.getByRole('tab', { name: /Meetings/i }));
    expect(await screen.findByLabelText('Summary language')).toBeInTheDocument();
    // Audio tab still indicates unsaved changes while viewing Meetings.
    expect(screen.getByRole('tab', { name: /Audio.*Unsaved changes/i })).toBeInTheDocument();

    await user.click(screen.getByRole('tab', { name: /Audio/i }));
    const restoredSelect = await screen.findByLabelText('Record from');
    expect(restoredSelect).toHaveValue('mic');

    // Saving clears the draft and the Unsaved changes markers.
    const saveButtons = screen.getAllByRole('button', { name: 'Save' });
    await user.click(saveButtons[0]!);
    await waitFor(() => expect(savedPayloads).toHaveLength(1));
    await waitFor(() => expect(screen.queryByText('Unsaved changes')).not.toBeInTheDocument());
  });

  it('prompts when leaving Settings with unsaved changes, allowing Stay or Discard and leave', async () => {
    mockSettingsBackend();
    const user = userEvent.setup();
    renderWithRouter('/settings', {});

    await user.click(await screen.findByRole('tab', { name: /Audio/i }));
    const recordFrom = await screen.findByLabelText('Record from');
    await user.selectOptions(recordFrom, 'system');

    // Attempt to leave the Settings route via nav link.
    await user.click(screen.getByRole('link', { name: 'Library' }));

    // Leave prompt dialog appears; we are still on Settings.
    const dialog = await screen.findByRole('dialog', { name: 'Unsaved changes' });
    expect(dialog).toBeInTheDocument();
    expect(screen.queryByText('Library destination')).not.toBeInTheDocument();

    // Choosing Stay keeps us on Settings with the draft intact.
    await user.click(screen.getByRole('button', { name: 'Stay' }));
    await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Unsaved changes' })).not.toBeInTheDocument());
    expect(screen.getByLabelText('Record from')).toHaveValue('system');

    // Try leaving again and choose Discard and leave.
    await user.click(screen.getByRole('link', { name: 'Library' }));
    await screen.findByRole('dialog', { name: 'Unsaved changes' });
    await user.click(screen.getByRole('button', { name: 'Discard and leave' }));

    expect(await screen.findByText('Library destination')).toBeInTheDocument();
    expect(Object.keys(useInterface.getState().settingsDrafts)).toHaveLength(0);
  });

  it('leaves Settings without prompting when there are no unsaved changes', async () => {
    mockSettingsBackend();
    const user = userEvent.setup();
    renderWithRouter('/settings', {});

    await screen.findByRole('tab', { name: /Audio/i });
    await user.click(screen.getByRole('link', { name: 'Library' }));
    expect(await screen.findByText('Library destination')).toBeInTheDocument();
    expect(screen.queryByRole('dialog', { name: 'Unsaved changes' })).not.toBeInTheDocument();
  });
});

describe('F8 Import audio', () => {
  beforeEach(() => {
    Object.defineProperty(window, '__TAURI_INTERNALS__', { value: {}, configurable: true });
    invoke.mockReset();
    listen.mockReset();
    listen.mockImplementation(async () => () => undefined);
    resetWorkspaceDrafts();
  });

  it('shows Set up transcription action instead of a disabled form when no ASR profile exists', async () => {
    invoke.mockImplementation(async (command: string, args?: { command?: { operation_id?: string; payload?: { collection?: string } } }) => {
      if (command === 'native_preferences_update') return { ok: true };
      const op = args?.command?.operation_id;
      if (op === 'entity.list' && args?.command?.payload?.collection === 'model_profiles') return { items: [] };
      if (op === 'entity.list' && args?.command?.payload?.collection === 'provider_connections') return { items: [] };
      if (op === 'setup.status') return { asr_ready: false, asr: null };
      return { items: [] };
    });

    const user = userEvent.setup();
    renderWithRouter('/', {
      library: () => <ImportMeeting />,
      settings: () => <div>Settings destination</div>,
    });

    await user.click(await screen.findByRole('button', { name: 'Import audio' }));
    expect(await screen.findByText(/No transcription profile is set up yet/i)).toBeInTheDocument();
    const setupButton = screen.getByRole('button', { name: 'Set up transcription' });
    expect(setupButton).toBeEnabled();
    expect(screen.queryByRole('button', { name: 'Choose file and import' })).not.toBeInTheDocument();

    // Setup happens in Get started: the import dialog closes and the shared dialog state opens.
    await user.click(setupButton);
    expect(useInterface.getState().getStartedOpen).toBe(true);
    await waitFor(() => expect(screen.queryByText(/No transcription profile is set up yet/i)).not.toBeInTheDocument());
    useInterface.getState().setGetStartedOpen(false);
  });

  it('defaults to configured ASR profile and shows local vs remote destination accurately', async () => {
    const importPayloads: unknown[] = [];
    invoke.mockImplementation(async (command: string, args?: { command?: { operation_id?: string; payload?: { collection?: string } } }) => {
      if (command === 'file_grant') return { grant_id: 'grant-1' };
      const op = args?.command?.operation_id;
      if (op === 'entity.list' && args?.command?.payload?.collection === 'model_profiles') {
        return {
          items: [
            { id: 'asr-remote', role: 'asr', name: 'Cloud Whisper', connection_id: 'conn-remote' },
            { id: 'asr-local', role: 'asr', name: 'Local Whisper', connection_id: 'conn-local' },
          ],
        };
      }
      if (op === 'entity.list' && args?.command?.payload?.collection === 'provider_connections') {
        return {
          items: [
            { id: 'conn-local', adapter_id: 'faster-whisper', declared_execution: 'local', endpoint: 'local://faster-whisper', destination_fingerprint: 'local://faster-whisper' },
            { id: 'conn-remote', adapter_id: 'openai', declared_execution: 'remote', endpoint: 'https://api.openai.com/v1', destination_fingerprint: 'openai:api.openai.com' },
          ],
        };
      }
      if (op === 'setup.status') {
        return { asr_ready: true, asr: { profile_id: 'asr-local', model_id: 'whisper-large-v3-turbo', adapter: 'faster-whisper' } };
      }
      if (op === 'media.import') {
        importPayloads.push(args?.command?.payload);
        return { item: { id: 'meeting-imported' } };
      }
      return { items: [] };
    });

    const user = userEvent.setup();
    renderWithRouter('/', { library: () => <ImportMeeting /> });

    await user.click(await screen.findByRole('button', { name: 'Import audio' }));

    // Defaults to the configured ASR profile (asr-local), even though asr-remote is first in the list.
    const profileSelect = await screen.findByLabelText(/Transcription profile/i);
    await waitFor(() => expect(profileSelect).toHaveValue('asr-local'));

    // Local profile shows local processing notice and NOT a remote-send warning.
    expect(screen.getByText('Processed locally on this device.')).toBeInTheDocument();
    expect(screen.queryByText(/will be sent to/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/remote transcription provider/i)).not.toBeInTheDocument();

    // Switching to remote profile shows the actual remote destination.
    await user.selectOptions(profileSelect, 'asr-remote');
    expect(await screen.findByText(/Audio will be sent to openai:api\.openai\.com for transcription\./i)).toBeInTheDocument();
    expect(screen.queryByText('Processed locally on this device.')).not.toBeInTheDocument();

    // Fill title + consent and submit with the selected profile.
    await user.type(screen.getByLabelText(/Meeting name/i), 'Quarterly Sync');
    await user.click(screen.getByLabelText(/Allow temporary decoded audio/i));
    await user.click(screen.getByRole('button', { name: 'Choose file and import' }));

    await waitFor(() => expect(importPayloads).toHaveLength(1));
    expect(importPayloads[0]).toMatchObject({
      title: 'Quarterly Sync',
      file_grant: 'grant-1',
      temporary_decode_consent: true,
      asr_policy: { model_profile_id: 'asr-remote' },
    });
  });
});
