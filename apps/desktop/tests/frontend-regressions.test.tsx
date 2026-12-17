import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRoute, createRouter, Link, Outlet, RouterProvider, useBlocker, useNavigate } from '@tanstack/react-router';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { useState } from 'react';
import { MeetingPicker } from '../src/components/controls';
import { AsyncView, CommandForm } from '../src/components/ui';
import { request, subscribeEngine } from '../src/lib/bridge';
import { flushDrafts, registerDraft, resetWorkspaceDrafts } from '../src/lib/drafts';
import { useAllMeetings } from '../src/lib/paged-query';
import { useInterface } from '../src/lib/ui-store';
import { CaptureAlert } from '../src/features/meeting';
import { HumanNotes } from '../src/features/notes';
import { ImportantPanel } from '../src/features/outcomes';
import { LlmSetup, isValidModelsEndpoint } from '../src/features/providers';
import { Transcript } from '../src/features/transcript';
const invoke = vi.hoisted(() => vi.fn());
const listen = vi.hoisted(() => vi.fn(async (_name: string, _cb: (event: { payload: Record<string, unknown> }) => void) => () => undefined));
vi.mock('@tauri-apps/api/core', () => ({ invoke }));
vi.mock('@tauri-apps/api/event', () => ({ listen }));

function makeClient() {
  return new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
}
describe('frontend review regressions', () => {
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
    useInterface.setState({ activeMeeting: null, selectedUtterance: null, playbackMedia: null, panel: 'Transcript' });
  });
  it('keeps mounted note editor and unsaved text when background refetch fails', async () => {
    let notesReads = 0;
    invoke.mockImplementation(async (_command: string, args: { command?: { operation_id?: string } }) => {
      const op = args?.command?.operation_id;
      if (op === 'notes.get') {
        notesReads += 1;
        if (notesReads === 1) {
          return { item: { revision: 1, blocks: [{ id: 'b1', heading: 'Agenda', body: 'Initial', order: 0 }] } };
        }
        throw { code: 'unavailable', message: 'engine temporarily offline' };
      }
      if (op === 'notes.save') {
        throw { code: 'unavailable', message: 'engine temporarily offline' };
      }
      return { items: [] };
    });

    const client = makeClient();
    render(<QueryClientProvider client={client}><HumanNotes meetingId="m-notes" /></QueryClientProvider>);

    const body = await screen.findByLabelText('Note');
    expect(body).toHaveValue('Initial');
    fireEvent.change(body, { target: { value: 'Unsaved critical note' } });
    expect(body).toHaveValue('Unsaved critical note');

    await act(async () => {
      await client.refetchQueries({ queryKey: ['engine', 'notes.get', { meeting_id: 'm-notes' }] });
    });

    expect(await screen.findByText(/engine temporarily offline/i)).toBeInTheDocument();
    expect(screen.getByLabelText('Note')).toHaveValue('Unsaved critical note');
  });

  it('AsyncView keeps cached children mounted during refetch error', () => {
    const query = {
      isPending: false,
      isError: true,
      error: new Error('refetch failed'),
      data: { item: { id: 'cached' } },
      isFetching: false,
      refetch: vi.fn(),
    };
    render(<AsyncView query={query}>{(data) => <div data-testid="kept">{JSON.stringify(data)}</div>}</AsyncView>);
    expect(screen.getByTestId('kept')).toBeInTheDocument();
    expect(screen.getByRole('alert')).toHaveTextContent('refetch failed');
  });

  it('blocks programmatic and link navigation when draft flush fails', async () => {
    const unregister = registerDraft(async () => {
      throw new Error('save failed');
    });
    const blocked: unknown[] = [];

    function TestShell() {
      const navigate = useNavigate();
      useBlocker({
        shouldBlockFn: async ({ current, next }) => {
          if (current.pathname === next.pathname) return false;
          try {
            await flushDrafts();
            return false;
          } catch (error) {
            blocked.push(error);
            return true;
          }
        },
        enableBeforeUnload: false,
      });
      return <>
        <Link to="/settings">Go link</Link>
        <button type="button" onClick={() => { void navigate({ to: '/settings' }); }}>Go programmatic</button>
        <Outlet />
      </>;
    }

    const root = createRootRoute({ component: TestShell });
    const home = createRoute({ getParentRoute: () => root, path: '/', component: () => <div>Home page</div> });
    const other = createRoute({ getParentRoute: () => root, path: '/settings', component: () => <div>Other page</div> });
    const router = createRouter({
      routeTree: root.addChildren([home, other]),
      history: createMemoryHistory({ initialEntries: ['/'] }),
    });

    try {
      render(<RouterProvider router={router} />);
      expect(await screen.findByText('Home page')).toBeInTheDocument();

      fireEvent.click(screen.getByRole('button', { name: 'Go programmatic' }));
      await waitFor(() => expect(blocked).toHaveLength(1));
      expect(screen.getByText('Home page')).toBeInTheDocument();
      expect(screen.queryByText('Other page')).not.toBeInTheDocument();

      fireEvent.click(screen.getByRole('link', { name: 'Go link' }));
      await waitFor(() => expect(blocked).toHaveLength(2));
      expect(screen.getByText('Home page')).toBeInTheDocument();
    } finally {
      unregister();
    }
  });

  it('stops automatic pagination on next-page failure and exposes retry', async () => {
    let calls = 0;
    let shouldFail = true;
    invoke.mockImplementation(async (_command: string, args: { command?: { operation_id?: string; payload?: { cursor?: string } } }) => {
      if (args?.command?.operation_id === 'meetings.list') {
        calls += 1;
        if (!args.command.payload?.cursor) {
          return { items: [{ id: 'm1', title: 'First' }], next_cursor: 'page-2' };
        }
        if (shouldFail) {
          throw { code: 'unavailable', message: 'page 2 failed' };
        }
        return { items: [{ id: 'm2', title: 'Second' }] };
      }
      return { items: [] };
    });

    function Probe() {
      const meetings = useAllMeetings();
      return <div>
        <span data-testid="count">{meetings.rows.length}</span>
        <span data-testid="pending">{String(meetings.isPending)}</span>
        {meetings.isError && <button type="button" onClick={meetings.retry}>Retry pages</button>}
      </div>;
    }

    const client = makeClient();
    render(<QueryClientProvider client={client}><Probe /></QueryClientProvider>);

    expect(await screen.findByRole('button', { name: 'Retry pages' })).toBeInTheDocument();
    expect(screen.getByTestId('pending')).toHaveTextContent('false');
    await new Promise((resolve) => setTimeout(resolve, 60));
    expect(calls).toBe(2);

    shouldFail = false;
    fireEvent.click(screen.getByRole('button', { name: 'Retry pages' }));
    await waitFor(() => expect(screen.getByTestId('count')).toHaveTextContent('2'));
    expect(calls).toBe(3);
  });

  it('does not fetch additional transcript pages for a foreign meeting selection', async () => {
    let transcriptCalls = 0;
    invoke.mockImplementation(async (_command: string, args: { command?: { operation_id?: string } }) => {
      const op = args?.command?.operation_id;
      if (op === 'transcript.list') {
        transcriptCalls += 1;
        return {
          items: [{ id: 'u-b1', start_ms: 1000, end_ms: 2000, text: 'Hello from B', speaker_assignments: [] }],
          next_cursor: 'page-2',
        };
      }
      return { items: [] };
    });

    useInterface.getState().selectUtterance({ meetingId: 'meeting-a', utteranceId: 'u-a99' });
    const client = makeClient();
    render(<QueryClientProvider client={client}><Transcript meetingId="meeting-b" recording={false} /></QueryClientProvider>);

    expect(await screen.findByRole('button', { name: 'Load more' })).toBeInTheDocument();
    await new Promise((resolve) => setTimeout(resolve, 60));
    expect(transcriptCalls).toBe(1);
  });

  it('loads remaining transcript pages while find is active before reporting matches', async () => {
    invoke.mockImplementation(async (_command: string, args: { command?: { operation_id?: string; payload?: { cursor?: string } } }) => {
      const op = args?.command?.operation_id;
      if (op === 'transcript.list') {
        if (!args?.command?.payload?.cursor) {
          return {
            items: [{ id: 'u1', start_ms: 1000, end_ms: 2000, text: 'Opening remarks', speaker_assignments: [] }],
            next_cursor: 'cursor-2',
          };
        }
        return {
          items: [{ id: 'u2', start_ms: 3000, end_ms: 4000, text: 'Final budget approval', speaker_assignments: [] }],
        };
      }
      return { items: [] };
    });

    const client = makeClient();
    render(<QueryClientProvider client={client}><Transcript meetingId="meeting-find" recording={false} /></QueryClientProvider>);

    await screen.findByRole('button', { name: 'Load more' });
    act(() => { window.dispatchEvent(new Event('transcript-find')); });

    const findInput = await screen.findByRole('textbox', { name: 'Find in transcript' });
    fireEvent.change(findInput, { target: { value: 'budget' } });

    await waitFor(() => expect(screen.getByText('1 of 1')).toBeInTheDocument());
  });

  it('renders important-moment quote_snapshot from stored moment records', async () => {
    invoke.mockImplementation(async (_command: string, args: { command?: { operation_id?: string } }) => {
      if (args?.command?.operation_id === 'moments.list') {
        return { items: [{ id: 'mom-1', utterance_id: 'u-1', start_ms: 5000, quote_snapshot: 'Ship it on Friday', note: 'Decision', include_in_minutes: true, revision: 1 }] };
      }
      return { items: [] };
    });

    const client = makeClient();
    const root = createRootRoute({ component: () => <ImportantPanel meetingId="m1" /> });
    const meeting = createRoute({ getParentRoute: () => root, path: '/meeting/$meetingId', component: () => null });
    const router = createRouter({ routeTree: root.addChildren([meeting]), history: createMemoryHistory({ initialEntries: ['/'] }) });
    render(<QueryClientProvider client={client}><RouterProvider router={router} /></QueryClientProvider>);

    expect(await screen.findByText('Ship it on Friday')).toBeInTheDocument();
  });

  it('gates setup.models behind valid URL and explicit List models action', async () => {
    expect(isValidModelsEndpoint('h')).toBe(false);
    expect(isValidModelsEndpoint('api.example.com/v1')).toBe(false);
    expect(isValidModelsEndpoint('ftp://api.example.com/v1')).toBe(false);
    expect(isValidModelsEndpoint('https://user:pass@api.example.com/v1')).toBe(false);
    expect(isValidModelsEndpoint('https://api.example.com/v1?foo=1')).toBe(false);
    expect(isValidModelsEndpoint('https://api.example.com/v1#frag')).toBe(false);
    expect(isValidModelsEndpoint('http://192.168.1.9:8080')).toBe(true);
    expect(isValidModelsEndpoint('http://localhost:8080/v1')).toBe(true);
    expect(isValidModelsEndpoint('https://api.example.com/v1')).toBe(true);
    const modelCalls: unknown[] = [];
    invoke.mockImplementation(async (_command: string, args: { command?: { operation_id?: string; payload?: unknown } }) => {
      const op = args?.command?.operation_id;
      if (op === 'providers.descriptors') {
        return { items: [{ id: 'openai-compatible', roles: ['llm'] }] };
      }
      if (op === 'setup.status') {
        return { ollama: { available: false }, llm: {} };
      }
      if (op === 'secrets.store') {
        return { secret_ref: 'secret-1' };
      }
      if (op === 'setup.models') {
        modelCalls.push(args?.command?.payload);
        return { items: [{ id: 'gpt-custom' }] };
      }
      return { items: [] };
    });

    const client = makeClient();
    render(<QueryClientProvider client={client}><LlmSetup /></QueryClientProvider>);

    const endpointInput = await screen.findByLabelText(/Endpoint/i);
    const keyInput = screen.getByLabelText('API key');
    fireEvent.change(keyInput, { target: { value: 'sk-test-secret' } });
    fireEvent.blur(keyInput);
    await waitFor(() => expect(invoke).toHaveBeenCalledWith('engine_request', { command: { operation_id: 'secrets.store', payload: { value: 'sk-test-secret' } } }));

    // Typing partial or full URLs must never trigger setup.models automatically.
    for (const partial of ['h', 'ht', 'http://192.168.1.9:8080', 'https://api.example.com/v1']) {
      fireEvent.change(endpointInput, { target: { value: partial } });
    }
    expect(modelCalls).toHaveLength(0);

    // Missing scheme or userinfo/query/fragment keeps List models disabled.
    fireEvent.change(endpointInput, { target: { value: 'https://user:pass@api.example.com/v1' } });
    expect(screen.getByRole('button', { name: 'List models' })).toBeDisabled();
    fireEvent.change(endpointInput, { target: { value: 'https://api.example.com/v1?key=1' } });
    expect(screen.getByRole('button', { name: 'List models' })).toBeDisabled();

    // LAN http:// endpoint requires consent before List models is enabled and never auto-fetches.
    fireEvent.change(endpointInput, { target: { value: 'http://192.168.1.9:8080' } });
    expect(screen.getByRole('button', { name: 'List models' })).toBeDisabled();
    expect(screen.getByText('Allow contacting this provider')).toBeInTheDocument();
    expect(modelCalls).toHaveLength(0);

    // Loopback http://localhost requires no remote consent and enables List models directly.
    fireEvent.change(endpointInput, { target: { value: 'http://localhost:8080/v1' } });
    expect(screen.getByRole('button', { name: 'List models' })).toBeEnabled();
    fireEvent.click(screen.getByRole('button', { name: 'List models' }));
    await waitFor(() => expect(modelCalls).toHaveLength(1));
    expect(modelCalls[0]).toEqual({ adapter: 'openai-compatible', endpoint: 'http://localhost:8080/v1', secret_ref: 'secret-1' });

    // Valid remote https URL keeps List models disabled with explanation until consent is ticked.
    fireEvent.change(endpointInput, { target: { value: 'https://api.example.com/v1' } });
    const listButton = screen.getByRole('button', { name: 'List models' });
    expect(listButton).toBeDisabled();
    expect(screen.getByText('Allow contacting this provider')).toBeInTheDocument();
    expect(modelCalls).toHaveLength(1);

    // Consent checkbox sits before the List models button in DOM order.
    const consentBox = screen.getByRole('checkbox', { name: /Send meeting data to api\.example\.com/i });
    expect(consentBox.compareDocumentPosition(listButton) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    fireEvent.click(consentBox);
    expect(listButton).toBeEnabled();
    fireEvent.click(listButton);
    await waitFor(() => expect(modelCalls).toHaveLength(2));
    expect(modelCalls[1]).toEqual({
      adapter: 'openai-compatible',
      endpoint: 'https://api.example.com/v1',
      secret_ref: 'secret-1',
      accepted_destination: true,
    });

    // Repeated click with the same payload refetches instead of being a no-op.
    fireEvent.click(listButton);
    await waitFor(() => expect(modelCalls).toHaveLength(3));
    expect(modelCalls[2]).toEqual({
      adapter: 'openai-compatible',
      endpoint: 'https://api.example.com/v1',
      secret_ref: 'secret-1',
      accepted_destination: true,
    });
  });

  it('clears retained note draft on meeting delete so a recreated meeting never resurrects stale text', async () => {
    const saveCalls: unknown[] = [];
    let notesBody = 'Original saved note';
    invoke.mockImplementation(async (_command: string, args: { command?: { operation_id?: string; payload?: unknown } }) => {
      const op = args?.command?.operation_id;
      if (op === 'notes.get') {
        return { item: { revision: 1, blocks: [{ id: 'b1', heading: 'Agenda', body: notesBody, order: 0 }] } };
      }
      if (op === 'notes.save') {
        saveCalls.push(args?.command?.payload);
        throw { code: 'unavailable', message: 'offline while editing' };
      }
      if (op === 'meetings.delete') {
        return { deleted: true };
      }
      return { items: [] };
    });

    const client = makeClient();
    const first = render(<QueryClientProvider client={client}><HumanNotes meetingId="m-del" /></QueryClientProvider>);
    const input = await screen.findByLabelText('Note');
    fireEvent.change(input, { target: { value: 'Stale unsaved draft' } });
    first.unmount();
    await waitFor(() => expect(saveCalls).toHaveLength(1));

    // Delete the meeting; retained draft must be cleared.
    await request('meetings.delete', { id: 'm-del', expected_revision: 1, confirm: true });

    notesBody = 'Fresh note after delete';
    const client2 = makeClient();
    render(<QueryClientProvider client={client2}><HumanNotes meetingId="m-del" /></QueryClientProvider>);
    expect(await screen.findByLabelText('Note')).toHaveValue('Fresh note after delete');
    await new Promise((resolve) => setTimeout(resolve, 600));
    expect(saveCalls).toHaveLength(1);
  });

  it('clears retained note drafts on backup.restore and restore resync (cursor_ahead) so stale drafts never overwrite restored notes', async () => {
    let listener: ((event: { payload: Record<string, unknown> }) => void) | undefined;
    listen.mockImplementation(async (_name: string, cb: (event: { payload: Record<string, unknown> }) => void) => {
      listener = cb;
      return () => { listener = undefined; };
    });

    const saveCalls: unknown[] = [];
    let notesBody = 'Before restore';
    invoke.mockImplementation(async (_command: string, args: { command?: { operation_id?: string; payload?: unknown } }) => {
      const op = args?.command?.operation_id;
      if (op === 'notes.get') {
        return { item: { revision: 1, blocks: [{ id: 'b1', heading: 'Agenda', body: notesBody, order: 0 }] } };
      }
      if (op === 'notes.save') {
        saveCalls.push(args?.command?.payload);
        throw { code: 'unavailable', message: 'save failed before restore' };
      }
      if (op === 'backup.restore') {
        return { activated: true };
      }
      if (op === 'events.snapshot') {
        return { sequence: 1 };
      }
      return { items: [] };
    });

    const client = makeClient();
    const cleanup = await subscribeEngine(client);
    try {
      // Case 1: backup.restore command clears retained draft.
      const mount1 = render(<QueryClientProvider client={client}><HumanNotes meetingId="m-restore" /></QueryClientProvider>);
      const input1 = await screen.findByLabelText('Note');
      fireEvent.change(input1, { target: { value: 'Stale pre-restore draft' } });
      mount1.unmount();
      await waitFor(() => expect(saveCalls).toHaveLength(1));

      await request('backup.restore', { file_grant: 'grant-1', confirm: true });

      notesBody = 'Restored backup note';
      const client2 = makeClient();
      const mount2 = render(<QueryClientProvider client={client2}><HumanNotes meetingId="m-restore" /></QueryClientProvider>);
      expect(await screen.findByLabelText('Note')).toHaveValue('Restored backup note');
      await new Promise((resolve) => setTimeout(resolve, 600));
      expect(saveCalls).toHaveLength(1);

      // Case 2: a restore-driven resync (cursor_ahead) clears the retained draft.
      fireEvent.change(screen.getByLabelText('Note'), { target: { value: 'Draft before resync' } });
      mount2.unmount();
      await waitFor(() => expect(saveCalls).toHaveLength(2));

      act(() => {
        listener?.({ payload: { protocol_version: 1, type: 'resync_required', watermark: 0, reason: 'cursor_ahead' } });
      });

      notesBody = 'Post-resync note';
      const client3 = makeClient();
      const mount3 = render(<QueryClientProvider client={client3}><HumanNotes meetingId="m-restore" /></QueryClientProvider>);
      expect(await screen.findByLabelText('Note')).toHaveValue('Post-resync note');
      await new Promise((resolve) => setTimeout(resolve, 600));
      expect(saveCalls).toHaveLength(2);

      // Case 3: slow_consumer and retention_gap with unchanged epoch preserve unsaved drafts.
      fireEvent.change(screen.getByLabelText('Note'), { target: { value: 'Draft surviving gap' } });
      mount3.unmount();
      await waitFor(() => expect(saveCalls).toHaveLength(3));

      act(() => {
        listener?.({ payload: { protocol_version: 1, type: 'resync_required', watermark: 10, reason: 'slow_consumer', workspace_epoch: 'epoch-a' } });
        listener?.({ payload: { protocol_version: 1, type: 'resync_required', watermark: 12, reason: 'retention_gap', workspace_epoch: 'epoch-a' } });
      });

      notesBody = 'Server note that must not wipe local draft';
      const client4 = makeClient();
      const mount4 = render(<QueryClientProvider client={client4}><HumanNotes meetingId="m-restore" /></QueryClientProvider>);
      expect(await screen.findByLabelText('Note')).toHaveValue('Draft surviving gap');
      mount4.unmount();

      // Case 4: workspace_replaced (and epoch change) clears retained drafts.
      act(() => {
        listener?.({ payload: { protocol_version: 1, type: 'resync_required', watermark: 2, reason: 'workspace_replaced', workspace_epoch: 'epoch-b' } });
      });

      notesBody = 'Replaced workspace note';
      const client5 = makeClient();
      render(<QueryClientProvider client={client5}><HumanNotes meetingId="m-restore" /></QueryClientProvider>);
      expect(await screen.findByLabelText('Note')).toHaveValue('Replaced workspace note');
    } finally {
      cleanup();
    }
  });

  it('CommandForm uses live fixed selection props after editing a field', async () => {
    const calls: unknown[] = [];
    invoke.mockImplementation(async (_command: string, args: { command?: { operation_id?: string; payload?: unknown } }) => {
      calls.push(args?.command);
      return { ok: true };
    });

    function Harness() {
      const [selectedIds, setSelectedIds] = useState<string[]>([]);
      return <>
        <button type="button" onClick={() => setSelectedIds(['u1', 'u2'])}>Select utterances</button>
        <CommandForm
          operation="meetings.split"
          fixed={{ meeting_id: 'm1', utterance_ids: selectedIds }}
          fields={[{ name: 'title', label: 'New title', required: true }]}
          submit="Split"
        />
      </>;
    }

    const client = makeClient();
    render(<QueryClientProvider client={client}><Harness /></QueryClientProvider>);

    fireEvent.change(screen.getByLabelText(/New title/i), { target: { value: 'Part 2' } });
    fireEvent.click(screen.getByRole('button', { name: 'Select utterances' }));
    fireEvent.click(screen.getByRole('button', { name: 'Split' }));

    await waitFor(() => expect(calls).toHaveLength(1));
    expect(calls[0]).toEqual({
      operation_id: 'meetings.split',
      payload: { meeting_id: 'm1', utterance_ids: ['u1', 'u2'], title: 'Part 2' },
    });
  });

  it('CommandForm seeds next base revision from save result so rapid follow-up edits do not conflict or flag own save as remote', async () => {
    const calls: unknown[] = [];
    invoke.mockImplementation(async (_command: string, args: { command?: { operation_id?: string; payload?: unknown } }) => {
      const op = args?.command?.operation_id;
      if (op === 'settings.save') {
        calls.push(args?.command?.payload);
        return { item: { revision: calls.length + 1 } };
      }
      return { items: [] };
    });

    const client = makeClient();
    const { rerender } = render(
      <QueryClientProvider client={client}>
        <CommandForm
          operation="settings.save"
          syncKey={JSON.stringify({ mode: 'keyword' })}
          fixed={{ expected_revision: 1 }}
          fields={[{ name: 'mode', label: 'Mode', value: 'keyword' }]}
          submit="Save"
        />
      </QueryClientProvider>,
    );

    const input = screen.getByLabelText('Mode');
    fireEvent.change(input, { target: { value: 'hybrid' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(calls).toHaveLength(1));
    expect(calls[0]).toEqual({ expected_revision: 1, mode: 'hybrid' });

    // User edits again before settings.get refetch completes (props still have expected_revision: 1).
    fireEvent.change(input, { target: { value: 'semantic' } });

    // Refetch from the first save arrives with revision 2 and mode 'hybrid'.
    rerender(
      <QueryClientProvider client={client}>
        <CommandForm
          operation="settings.save"
          syncKey={JSON.stringify({ mode: 'hybrid' })}
          fixed={{ expected_revision: 2 }}
          fields={[{ name: 'mode', label: 'Mode', value: 'hybrid' }]}
          submit="Save"
        />
      </QueryClientProvider>,
    );

    expect(screen.queryByText(/changed elsewhere/i)).not.toBeInTheDocument();

    // Submitting the second edit must use revision 2, not stale revision 1.
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(calls).toHaveLength(2));
    expect(calls[1]).toEqual({ expected_revision: 2, mode: 'semantic' });
  });

  it('CommandForm advances expected_revision when another group saves, but flags conflict when own group changes remotely', async () => {
    const calls: unknown[] = [];
    invoke.mockImplementation(async (_command: string, args: { command?: { operation_id?: string; payload?: unknown } }) => {
      if (args?.command?.operation_id === 'settings.save') {
        calls.push(args.command.payload);
        return { item: { revision: 4 } };
      }
      return { items: [] };
    });

    const client = makeClient();
    const { rerender } = render(
      <QueryClientProvider client={client}>
        <CommandForm
          operation="settings.save"
          syncKey={JSON.stringify({ mode: 'keyword' })}
          fixed={{ expected_revision: 1 }}
          fields={[{ name: 'mode', label: 'Mode', value: 'keyword' }]}
          submit="Save"
        />
      </QueryClientProvider>,
    );

    // Edit group A.
    fireEvent.change(screen.getByLabelText('Mode'), { target: { value: 'hybrid' } });

    // Group B saves: workspace revision advances to 3, but group A's syncKey is unchanged.
    rerender(
      <QueryClientProvider client={client}>
        <CommandForm
          operation="settings.save"
          syncKey={JSON.stringify({ mode: 'keyword' })}
          fixed={{ expected_revision: 3 }}
          fields={[{ name: 'mode', label: 'Mode', value: 'keyword' }]}
          submit="Save"
        />
      </QueryClientProvider>,
    );

    expect(screen.queryByText(/changed elsewhere/i)).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(calls).toHaveLength(1));
    expect(calls[0]).toEqual({ expected_revision: 3, mode: 'hybrid' });

    // Now edit group A again, and this time group A's own content changes remotely.
    fireEvent.change(screen.getByLabelText('Mode'), { target: { value: 'semantic' } });
    rerender(
      <QueryClientProvider client={client}>
        <CommandForm
          operation="settings.save"
          syncKey={JSON.stringify({ mode: 'remote-mode' })}
          fixed={{ expected_revision: 5 }}
          fields={[{ name: 'mode', label: 'Mode', value: 'remote-mode' }]}
          submit="Save"
        />
      </QueryClientProvider>,
    );
    expect(await screen.findByText(/changed elsewhere/i)).toBeInTheDocument();
  });

  it('selects the first newly available transcript find match once when it arrives on a later page', async () => {
    invoke.mockImplementation(async (_command: string, args: { command?: { operation_id?: string; payload?: { cursor?: string } } }) => {
      if (args?.command?.operation_id === 'transcript.list') {
        if (!args?.command?.payload?.cursor) {
          return {
            items: [{ id: 'u1', start_ms: 1000, end_ms: 2000, text: 'Opening remarks', speaker_assignments: [] }],
            next_cursor: 'cursor-2',
          };
        }
        return {
          items: [
            { id: 'u2', start_ms: 3000, end_ms: 4000, text: 'Final budget approval', speaker_assignments: [] },
            { id: 'u3', start_ms: 5000, end_ms: 6000, text: 'Second budget note', speaker_assignments: [] },
          ],
        };
      }
      return { items: [] };
    });

    const client = makeClient();
    render(<QueryClientProvider client={client}><Transcript meetingId="meeting-find-select" recording={false} /></QueryClientProvider>);

    await screen.findByRole('button', { name: 'Load more' });
    act(() => { window.dispatchEvent(new Event('transcript-find')); });

    const findInput = await screen.findByRole('textbox', { name: 'Find in transcript' });
    fireEvent.change(findInput, { target: { value: 'budget' } });

    await waitFor(() => expect(screen.getByText('1 of 2')).toBeInTheDocument());
    await waitFor(() => expect(useInterface.getState().selectedUtterance).toEqual({ meetingId: 'meeting-find-select', utteranceId: 'u2' }));

    // Stepping to the next match must not be overwritten back to the first match.
    fireEvent.click(screen.getByRole('button', { name: 'Next match' }));
    await waitFor(() => expect(useInterface.getState().selectedUtterance).toEqual({ meetingId: 'meeting-find-select', utteranceId: 'u3' }));
  });

  it('CommandForm disables inputs while save is pending so edits cannot be lost to in-flight completion', async () => {
    let resolveSave: ((value: unknown) => void) | undefined;
    invoke.mockImplementation((_command: string, args: { command?: { operation_id?: string } }) => {
      if (args?.command?.operation_id === 'settings.save') {
        return new Promise((resolve) => { resolveSave = resolve; });
      }
      return Promise.resolve({ items: [] });
    });

    const client = makeClient();
    render(
      <QueryClientProvider client={client}>
        <CommandForm
          operation="settings.save"
          syncKey={JSON.stringify({ mode: 'keyword' })}
          fixed={{ expected_revision: 1 }}
          fields={[{ name: 'mode', label: 'Mode', value: 'keyword' }]}
          submit="Save"
        />
      </QueryClientProvider>,
    );

    const input = screen.getByLabelText('Mode');
    fireEvent.change(input, { target: { value: 'hybrid' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));

    await waitFor(() => expect(input).toBeDisabled());
    expect(screen.getByRole('button', { name: 'Working…' })).toBeDisabled();

    await act(async () => {
      resolveSave?.({ item: { revision: 2 } });
    });
    await waitFor(() => expect(input).toBeEnabled());
  });

  it('CommandForm keeps original revision frozen on unresolved same-group conflict and offers Use saved / Replace saved actions', async () => {
    const calls: unknown[] = [];
    invoke.mockImplementation(async (_command: string, args: { command?: { operation_id?: string; payload?: unknown } }) => {
      if (args?.command?.operation_id === 'settings.save') {
        calls.push(args.command.payload);
        return { item: { revision: 7 } };
      }
      return { items: [] };
    });

    const client = makeClient();
    const { rerender } = render(
      <QueryClientProvider client={client}>
        <CommandForm
          operation="settings.save"
          syncKey={JSON.stringify({ mode: 'keyword' })}
          fixed={{ expected_revision: 1 }}
          fields={[{ name: 'mode', label: 'Mode', value: 'keyword' }]}
          submit="Save"
        />
      </QueryClientProvider>,
    );

    fireEvent.change(screen.getByLabelText('Mode'), { target: { value: 'local-edit' } });

    // Same group changes remotely to rev 5.
    rerender(
      <QueryClientProvider client={client}>
        <CommandForm
          operation="settings.save"
          syncKey={JSON.stringify({ mode: 'remote-v5' })}
          fixed={{ expected_revision: 5 }}
          fields={[{ name: 'mode', label: 'Mode', value: 'remote-v5' }]}
          submit="Save"
        />
      </QueryClientProvider>,
    );
    expect(await screen.findByText(/changed elsewhere/i)).toBeInTheDocument();

    // A subsequent rerender (e.g., another group advances workspace rev to 6 while syncKey stays remote-v5)
    // must NOT silently advance frozenRevision to 6 while conflict is unresolved.
    rerender(
      <QueryClientProvider client={client}>
        <CommandForm
          operation="settings.save"
          syncKey={JSON.stringify({ mode: 'remote-v5' })}
          fixed={{ expected_revision: 6 }}
          fields={[{ name: 'mode', label: 'Mode', value: 'remote-v5' }]}
          submit="Save"
        />
      </QueryClientProvider>,
    );

    // Clicking Save still submits the frozen revision 1 (so backend rejects stale write).
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(calls).toHaveLength(1));
    expect(calls[0]).toEqual({ expected_revision: 1, mode: 'local-edit' });

    // Trigger a fresh conflict to test both explicit resolution buttons.
    fireEvent.change(screen.getByLabelText('Mode'), { target: { value: 'second-edit' } });
    rerender(
      <QueryClientProvider client={client}>
        <CommandForm
          operation="settings.save"
          syncKey={JSON.stringify({ mode: 'remote-v8' })}
          fixed={{ expected_revision: 8 }}
          fields={[{ name: 'mode', label: 'Mode', value: 'remote-v8' }]}
          submit="Save"
        />
      </QueryClientProvider>,
    );
    expect(await screen.findByRole('button', { name: 'Use saved settings' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Replace saved settings' })).toBeInTheDocument();

    // 'Replace saved settings' saves with the new revision 8.
    fireEvent.click(screen.getByRole('button', { name: 'Replace saved settings' }));
    await waitFor(() => expect(calls).toHaveLength(2));
    expect(calls[1]).toEqual({ expected_revision: 8, mode: 'second-edit' });

    // Trigger another conflict and click 'Use saved settings' to reload saved values.
    fireEvent.change(screen.getByLabelText('Mode'), { target: { value: 'third-edit' } });
    rerender(
      <QueryClientProvider client={client}>
        <CommandForm
          operation="settings.save"
          syncKey={JSON.stringify({ mode: 'remote-v9' })}
          fixed={{ expected_revision: 9 }}
          fields={[{ name: 'mode', label: 'Mode', value: 'remote-v9' }]}
          submit="Save"
        />
      </QueryClientProvider>,
    );
    fireEvent.click(await screen.findByRole('button', { name: 'Use saved settings' }));
    expect(screen.getByLabelText('Mode')).toHaveValue('remote-v9');
    expect(screen.queryByText(/changed elsewhere/i)).not.toBeInTheDocument();
  });

  it('CommandForm Try again resubmits retained values on non-conflict errors and shows Reload saved values only on conflicts', async () => {
    const calls: unknown[] = [];
    let mode: 'fail-transient' | 'succeed' | 'fail-conflict' = 'fail-transient';
    invoke.mockImplementation(async (_command: string, args: { command?: { operation_id?: string; payload?: unknown } }) => {
      if (args?.command?.operation_id === 'settings.save') {
        calls.push(args.command.payload);
        if (mode === 'fail-transient') throw { code: 'unavailable', message: 'temporary failure' };
        if (mode === 'fail-conflict') throw { code: 'revision_conflict', message: 'Saved revision is now 3' };
        return { item: { revision: 2 } };
      }
      return { items: [] };
    });

    const client = makeClient();
    render(
      <QueryClientProvider client={client}>
        <CommandForm
          operation="settings.save"
          syncKey={JSON.stringify({ mode: 'keyword' })}
          fixed={{ expected_revision: 1 }}
          fields={[{ name: 'mode', label: 'Mode', value: 'keyword' }]}
          submit="Save"
        />
      </QueryClientProvider>,
    );

    const input = screen.getByLabelText('Mode');
    fireEvent.change(input, { target: { value: 'hybrid' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));

    const tryAgain = await screen.findByRole('button', { name: 'Try again' });
    expect(input).toHaveValue('hybrid');
    expect(screen.queryByRole('button', { name: 'Reload saved values' })).not.toBeInTheDocument();

    // Clicking Try again resubmits the retained edits without discarding them.
    mode = 'succeed';
    fireEvent.click(tryAgain);
    await waitFor(() => expect(calls).toHaveLength(2));
    expect(calls[1]).toEqual({ expected_revision: 1, mode: 'hybrid' });
    expect(input).toHaveValue('hybrid');

    // On a revision conflict error, Reload saved values is shown instead of Try again.
    mode = 'fail-conflict';
    fireEvent.change(input, { target: { value: 'semantic' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    const reloadBtn = await screen.findByRole('button', { name: 'Reload saved values' });
    expect(screen.queryByRole('button', { name: 'Try again' })).not.toBeInTheDocument();
    fireEvent.click(reloadBtn);
    expect(input).toHaveValue('keyword');
  });

  it('MeetingPicker places failure notice and Retry button outside the listbox for keyboard activation', async () => {
    const user = userEvent.setup();
    let failPage2 = true;
    invoke.mockImplementation(async (_command: string, args: { command?: { operation_id?: string; payload?: { cursor?: string } } }) => {
      if (args?.command?.operation_id === 'meetings.list') {
        if (!args.command.payload?.cursor) {
          return { items: [{ id: 'm1', title: 'First meeting' }], next_cursor: 'page-2' };
        }
        if (failPage2) throw { code: 'unavailable', message: 'page 2 failed' };
        return { items: [{ id: 'm2', title: 'Second meeting' }] };
      }
      return { items: [] };
    });

    const client = makeClient();
    render(<QueryClientProvider client={client}><MeetingPicker title="Meeting" values={[]} onChange={() => undefined} /></QueryClientProvider>);

    const retry = await screen.findByRole('button', { name: 'Retry' });
    expect(retry.closest('[role="listbox"]')).toBeNull();

    // Keyboard focus + Enter activates Retry even when the combobox is blurred/closed.
    failPage2 = false;
    retry.focus();
    expect(retry).toHaveFocus();
    await user.keyboard('{Enter}');

    await waitFor(() => expect(screen.queryByRole('button', { name: 'Retry' })).not.toBeInTheDocument());
  });

  it('Transcript shows loaded incomplete counter and only one error notice when next-page fetch fails', async () => {
    invoke.mockImplementation(async (_command: string, args: { command?: { operation_id?: string; payload?: { cursor?: string } } }) => {
      if (args?.command?.operation_id === 'transcript.list') {
        if (!args.command.payload?.cursor) {
          return {
            items: [
              { id: 'u1', start_ms: 1000, end_ms: 2000, text: 'Budget item one', speaker_assignments: [] },
              { id: 'u2', start_ms: 3000, end_ms: 4000, text: 'Budget item two', speaker_assignments: [] },
            ],
            next_cursor: 'cursor-2',
          };
        }
        throw { code: 'unavailable', message: 'next page failed' };
      }
      return { items: [] };
    });

    const client = makeClient();
    render(<QueryClientProvider client={client}><Transcript meetingId="meeting-page-err" recording={false} /></QueryClientProvider>);

    await screen.findByRole('button', { name: 'Load more' });
    act(() => { window.dispatchEvent(new Event('transcript-find')); });

    const findInput = await screen.findByRole('textbox', { name: 'Find in transcript' });
    fireEvent.change(findInput, { target: { value: 'budget' } });

    await waitFor(() => expect(screen.getByText('1 of 2 loaded. Search incomplete')).toBeInTheDocument());
    // Exactly one error alert (the dedicated page-retry notice), not duplicated by AsyncView.
    const alerts = screen.getAllByRole('alert');
    expect(alerts).toHaveLength(1);
    expect(alerts[0]).toHaveTextContent('next page failed');
  });

  it('LlmSetup shows the first actionable blocker beside List models in order', async () => {
    invoke.mockImplementation(async (_command: string, args: { command?: { operation_id?: string } }) => {
      const op = args?.command?.operation_id;
      if (op === 'providers.descriptors') return { items: [{ id: 'openai-compatible', roles: ['llm'] }] };
      if (op === 'setup.status') return { ollama: { available: false }, llm: {} };
      return { items: [] };
    });

    const client = makeClient();
    render(<QueryClientProvider client={client}><LlmSetup /></QueryClientProvider>);

    const endpointInput = await screen.findByLabelText(/Endpoint/i);
    const keyInput = screen.getByLabelText('API key');
    const listButton = screen.getByRole('button', { name: 'List models' });

    // 1. Missing/invalid endpoint URL is shown first.
    expect(listButton).toBeDisabled();
    expect(screen.getByText('Use a full http:// or https:// URL')).toBeInTheDocument();

    // 2. Valid endpoint, missing API key -> Enter an API key.
    fireEvent.change(endpointInput, { target: { value: 'https://api.example.com/v1' } });
    expect(screen.getByText('Enter an API key')).toBeInTheDocument();

    // 3. Valid endpoint + API key, missing destination consent -> Allow contacting this provider.
    fireEvent.change(keyInput, { target: { value: 'sk-123' } });
    expect(screen.getByText('Allow contacting this provider')).toBeInTheDocument();

    // 4. Consent checked -> blocker clears and List models enables.
    const consentBox = screen.getByRole('checkbox', { name: /Send meeting data to api\.example\.com/i });
    expect(consentBox.compareDocumentPosition(listButton) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    fireEvent.click(consentBox);
    expect(listButton).toBeEnabled();
    expect(screen.queryByText('Allow contacting this provider')).not.toBeInTheDocument();
  });

  it('CaptureAlert maps known capture reason codes to plain English naming the source and hides raw codes in Technical details', async () => {
    let listener: ((event: { payload: Record<string, unknown> }) => void) | undefined;
    listen.mockImplementation(async (_name: string, cb: (event: { payload: Record<string, unknown> }) => void) => {
      listener = cb;
      return () => { listener = undefined; };
    });
    invoke.mockImplementation(async (_command: string, args: { command?: { operation_id?: string; payload?: { collection?: string } } }) => {
      if (args?.command?.operation_id === 'entity.list' && args.command.payload?.collection === 'capture_sources') {
        return {
          items: [
            { id: 'src-mic', source_index: 0, source_kind: 'mic' },
            { id: 'src-sys', source_index: 1, source_kind: 'system' },
          ],
        };
      }
      return { items: [] };
    });

    const client = makeClient();
    render(<QueryClientProvider client={client}><CaptureAlert meeting={{ id: 'm-cap', state: 'recording' }} /></QueryClientProvider>);
    await waitFor(() => expect(listener).toBeDefined());

    // Known code on system source (source_index 1).
    act(() => {
      listener?.({
        payload: {
          type: 'native.capture.source_lost',
          meeting_id: 'm-cap',
          data: { source_index: 1, reason: 'endpoint_changed_or_bounded_ring_overflow' },
        },
      });
    });

    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('Computer audio stopped. Reconnect the device, then restart capture.');
    const summary = screen.getByText('Technical details');
    const details = summary.closest('details');
    expect(details).not.toBeNull();
    expect(details).toHaveTextContent('endpoint_changed_or_bounded_ring_overflow');
    // Raw code does not appear outside the Technical details disclosure.
    expect(alert.textContent?.replace(details?.textContent ?? '', '')).not.toContain('endpoint_changed_or_bounded_ring_overflow');

    // Unknown code gets a generic plain sentence; raw code stays in Technical details.
    act(() => {
      listener?.({
        payload: {
          type: 'native.capture.error',
          meeting_id: 'm-cap',
          data: { source_index: 0, reason: 'some_unmapped_internal_code' },
        },
      });
    });
    await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent('Capture stopped due to a problem.'));
    const details2 = screen.getByText('Technical details').closest('details');
    expect(details2).toHaveTextContent('some_unmapped_internal_code');
    expect(screen.getByRole('alert').textContent?.replace(details2?.textContent ?? '', '')).not.toContain('some_unmapped_internal_code');
  });

  it('CaptureAlert says when kept audio hits the storage limit, keeps the transcript going and offers no Restart capture', async () => {
    let listener: ((event: { payload: Record<string, unknown> }) => void) | undefined;
    listen.mockImplementation(async (_name: string, cb: (event: { payload: Record<string, unknown> }) => void) => {
      listener = cb;
      return () => { listener = undefined; };
    });
    invoke.mockImplementation(async (_command: string, args: { command?: { operation_id?: string; payload?: { collection?: string } } }) => {
      if (args?.command?.operation_id === 'entity.list' && args.command.payload?.collection === 'capture_sources') {
        return { items: [{ id: 'src-mic', source_index: 0, source_kind: 'mic' }] };
      }
      return { items: [] };
    });

    render(<QueryClientProvider client={makeClient()}><CaptureAlert meeting={{ id: 'm-cap', state: 'recording' }} /></QueryClientProvider>);
    await waitFor(() => expect(listener).toBeDefined());
    act(() => {
      listener?.({ payload: { type: 'native.media.cap', data: { meeting_id: 'm-other', source_index: 0, message: 'Media cap reached; new audio no longer retained' } } });
    });
    expect(screen.queryByText(/storage limit/)).not.toBeInTheDocument();

    act(() => {
      listener?.({ payload: { type: 'native.media.cap', data: { meeting_id: 'm-cap', source_index: 0, message: 'Media cap reached; new audio no longer retained' } } });
    });
    const notice = await screen.findByRole('status');
    expect(notice).toHaveTextContent(/audio is no longer saved since \d{1,2}:\d{2}/);
    expect(notice).toHaveTextContent('The transcript continues.');
    expect(screen.queryByRole('button', { name: 'Restart capture' })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Dismiss' }));
    expect(screen.queryByText(/storage limit/)).not.toBeInTheDocument();
  });
});
