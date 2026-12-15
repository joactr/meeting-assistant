import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRoute, createRouter, RouterProvider } from '@tanstack/react-router';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { resetWorkspaceDrafts } from '../src/lib/drafts';
import { useInterface } from '../src/lib/ui-store';
import { HumanNotes } from '../src/features/notes';
import { ClosingSummary, ExportControls, FinalizationPanel, ProcessingStatus } from '../src/features/meeting';
import { MinutesPanel } from '../src/features/minutes';
import { Citation, CitedResult, QuestionsPanel } from '../src/features/outcomes';
import type { RecordData } from '../src/lib/data';

const invoke = vi.hoisted(() => vi.fn());
const listen = vi.hoisted(() => vi.fn(async (_name: string, _cb: (event: { payload: Record<string, unknown> }) => void) => () => undefined));
vi.mock('@tauri-apps/api/core', () => ({ invoke }));
vi.mock('@tauri-apps/api/event', () => ({ listen }));

function makeClient() {
  return new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
}

function renderWithRouter(element: React.ReactElement, client = makeClient()) {
  const root = createRootRoute({ component: () => element });
  const meeting = createRoute({ getParentRoute: () => root, path: '/meeting/$meetingId', component: () => null });
  const router = createRouter({ routeTree: root.addChildren([meeting]), history: createMemoryHistory({ initialEntries: ['/'] }) });
  return {
    client,
    ...render(<QueryClientProvider client={client}><RouterProvider router={router} /></QueryClientProvider>),
  };
}

describe('meeting completion UX improvements', () => {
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

  it('F4: flushes pending notes draft before calling minutes.prepare with updated revision and shows Saving notes then Making minutes', async () => {
    const order: string[] = [];
    let currentRevision = 1;
    let resolveSave: ((value: unknown) => void) | null = null;
    let resolvePrepare: ((value: unknown) => void) | null = null;

    invoke.mockImplementation(async (_command: string, args: { command?: { operation_id?: string; payload?: RecordData } }) => {
      const op = args?.command?.operation_id;
      const payload = args?.command?.payload ?? {};
      if (op === 'setup.status') return { llm_ready: true, asr_ready: true };
      if (op === 'notes.get') return { item: { revision: currentRevision, blocks: [{ id: 'b1', heading: 'Agenda', body: 'Initial', order: 0 }] } };
      if (op === 'minutes.get') return { item: null };
      if (op === 'analysis.status') return { items: [] };
      if (op === 'notes.save') {
        order.push(`notes.save:rev=${payload.expected_revision}`);
        return new Promise((resolve) => {
          resolveSave = (val) => { currentRevision = 2; resolve(val); };
        });
      }
      if (op === 'minutes.prepare') {
        order.push(`minutes.prepare:note_rev=${payload.note_revision}`);
        return new Promise((resolve) => { resolvePrepare = resolve; });
      }
      return { items: [] };
    });

    const meeting: RecordData = { id: 'm-f4', title: 'Sync', state: 'complete', revision: 1, transcript_revision: 3 };
    const client = makeClient();
    render(
      <QueryClientProvider client={client}>
        <HumanNotes meetingId="m-f4" />
        <MinutesPanel meeting={meeting} />
      </QueryClientProvider>,
    );

    const noteInput = await screen.findByLabelText('Note');
    fireEvent.change(noteInput, { target: { value: 'Updated before minutes' } });

    const makeBtn = await screen.findByRole('button', { name: 'Make minutes' });
    fireEvent.click(makeBtn);

    expect(await screen.findByText('Saving notes')).toBeInTheDocument();
    expect(order).toEqual(['notes.save:rev=1']);

    await act(async () => {
      resolveSave?.({ item: { revision: 2, blocks: [{ id: 'b1', heading: 'Agenda', body: 'Updated before minutes', order: 0 }] } });
    });

    expect(await screen.findByText('Making minutes')).toBeInTheDocument();
    await waitFor(() => expect(order).toEqual(['notes.save:rev=1', 'minutes.prepare:note_rev=2']));

    await act(async () => {
      resolvePrepare?.({ item: { id: 'min-1', revision: 1, sections: [] } });
    });
  });

  it('F4: stops on notes save conflict and does not call minutes.prepare', async () => {
    const ops: string[] = [];
    invoke.mockImplementation(async (_command: string, args: { command?: { operation_id?: string } }) => {
      const op = args?.command?.operation_id;
      if (op) ops.push(op);
      if (op === 'setup.status') return { llm_ready: true, asr_ready: true };
      if (op === 'notes.get') return { item: { revision: 1, blocks: [{ id: 'b1', heading: 'Agenda', body: 'Initial', order: 0 }] } };
      if (op === 'minutes.get') return { item: null };
      if (op === 'analysis.status') return { items: [] };
      if (op === 'notes.save') throw { code: 'revision_conflict', message: 'Notes changed on server' };
      if (op === 'minutes.prepare') return { item: { id: 'min-1' } };
      return { items: [] };
    });

    const meeting: RecordData = { id: 'm-f4-conflict', title: 'Sync', state: 'complete', revision: 1, transcript_revision: 1 };
    const client = makeClient();
    render(
      <QueryClientProvider client={client}>
        <HumanNotes meetingId="m-f4-conflict" />
        <MinutesPanel meeting={meeting} />
      </QueryClientProvider>,
    );

    const noteInput = await screen.findByLabelText('Note');
    fireEvent.change(noteInput, { target: { value: 'Conflicting draft' } });

    const makeBtn = await screen.findByRole('button', { name: 'Make minutes' });
    fireEvent.click(makeBtn);

    expect(await screen.findByText(/Notes conflict/i)).toBeInTheDocument();
    expect(ops).not.toContain('minutes.prepare');
  });

  it('F7: shows readable comparison on conflict and supports both Use newer notes and Save my notes instead', async () => {
    let serverRevision = 1;
    let serverBlocks = [{ id: 'b1', heading: 'Agenda', body: 'Original body', order: 0 }];
    const savedPayloads: RecordData[] = [];

    invoke.mockImplementation(async (_command: string, args: { command?: { operation_id?: string; payload?: RecordData } }) => {
      const op = args?.command?.operation_id;
      const payload = args?.command?.payload ?? {};
      if (op === 'notes.get') return { item: { revision: serverRevision, blocks: serverBlocks } };
      if (op === 'notes.save') {
        savedPayloads.push(payload);
        if (payload.expected_revision !== serverRevision) {
          throw { code: 'revision_conflict', message: 'Revision mismatch' };
        }
        serverRevision += 1;
        serverBlocks = payload.blocks as typeof serverBlocks;
        return { item: { revision: serverRevision, blocks: serverBlocks } };
      }
      return { items: [] };
    });

    const client = makeClient();
    render(<QueryClientProvider client={client}><HumanNotes meetingId="m-f7" /></QueryClientProvider>);

    const body = await screen.findByLabelText('Note');
    fireEvent.change(body, { target: { value: 'My local edit' } });

    // Server advances while local draft is dirty.
    serverRevision = 2;
    serverBlocks = [{ id: 'b1', heading: 'Remote heading', body: 'Newer server text', order: 0 }];
    await act(async () => {
      await client.refetchQueries({ queryKey: ['engine', 'notes.get', { meeting_id: 'm-f7' }] });
    });

    // Readable comparison (no raw JSON keys like "order": 0).
    expect(await screen.findByText('Newer server text')).toBeInTheDocument();
    expect(screen.getByText('Remote heading')).toBeInTheDocument();
    expect(screen.queryByText(/"order":/)).not.toBeInTheDocument();

    // Action 1: Save my notes instead resubmits against revision 2.
    fireEvent.click(screen.getByRole('button', { name: 'Save my notes instead' }));
    await waitFor(() => expect(savedPayloads.some((p) => p.expected_revision === 2)).toBe(true));
    expect(screen.getByLabelText('Note')).toHaveValue('My local edit');

    // Trigger a second conflict and choose Use newer notes.
    fireEvent.change(screen.getByLabelText('Note'), { target: { value: 'Discard this edit' } });
    serverRevision = 4;
    serverBlocks = [{ id: 'b1', heading: 'Server wins', body: 'Accepted server body', order: 0 }];
    await act(async () => {
      await client.refetchQueries({ queryKey: ['engine', 'notes.get', { meeting_id: 'm-f7' }] });
    });

    const useNewerBtn = await screen.findByRole('button', { name: 'Use newer notes' });
    fireEvent.click(useNewerBtn);
    await waitFor(() => expect(screen.getByLabelText('Note')).toHaveValue('Accepted server body'));
    expect(screen.getByLabelText('Heading')).toHaveValue('Server wins');
  });

  it('F9: shows real processing stage, View processing, and retry recovery on failure', async () => {
    let jobs: RecordData[] = [
      { id: 'j1', stage: 'drain', status: 'succeeded', revision: 1, updated_at: Date.now() },
      { id: 'j2', stage: 'final_diarization', status: 'running', revision: 1, updated_at: Date.now() },
      { id: 'j3', stage: 'final_analysis', status: 'queued', revision: 1, updated_at: Date.now() },
    ];
    const retried: RecordData[] = [];
    invoke.mockImplementation(async (_command: string, args: { command?: { operation_id?: string; payload?: RecordData } }) => {
      const op = args?.command?.operation_id;
      if (op === 'meetings.finalization') return { items: jobs };
      if (op === 'analysis.status') return { items: [] };
      if (op === 'minutes.get') return { item: null };
      if (op === 'setup.status') return { llm_ready: true };
      if (op === 'meetings.retry') {
        retried.push(args?.command?.payload ?? {});
        return { ok: true };
      }
      return { items: [] };
    });

    const meeting: RecordData = { id: 'm-f9', title: 'Retro', state: 'processing', revision: 1 };
    const { client } = renderWithRouter(
      <>
        <ProcessingStatus meeting={meeting} />
        <ClosingSummary meeting={meeting} />
      </>,
    );

    await waitFor(() => expect(screen.getByTestId('processing-status')).toHaveTextContent('Identifying speakers'));
    const viewButtons = screen.getAllByRole('button', { name: 'View processing' });
    fireEvent.click(viewButtons[0]!);
    expect(useInterface.getState().panel).toBe('Minutes');

    // Stage fails -> recovery action is shown and triggers meetings.retry.
    jobs = [
      { id: 'j1', stage: 'drain', status: 'succeeded', revision: 1, updated_at: Date.now() },
      { id: 'j2', stage: 'final_diarization', status: 'failed', revision: 2, error: { message: 'Diarization failed' }, updated_at: Date.now() },
    ];
    await act(async () => {
      await client.invalidateQueries({ queryKey: ['engine', 'meetings.finalization'] });
    });

    const retryBtn = await screen.findByRole('button', { name: /Retry tell speakers apart/i });
    fireEvent.click(retryBtn);
    await waitFor(() => expect(retried).toEqual([{ meeting_id: 'm-f9', stage: 'final_diarization' }]));
  });

  it('M4: Copy email works without recipients with Copied feedback, and shortened mailto draft shows visible notice', async () => {
    const shareCalls: RecordData[] = [];
    invoke.mockImplementation(async (command: string, args: RecordData) => {
      if (command === 'engine_request') {
        const cmd = args.command as { operation_id?: string };
        if (cmd.operation_id === 'export.create') return { text: 'Full meeting summary text' };
        return { items: [] };
      }
      if (command === 'clipboard_share') {
        const req = args.request as RecordData;
        shareCalls.push(req);
        if (req.operation === 'copy') return { copied: true };
        return { copied: true, opened: true, shortened: true, warning: 'Full minutes are on the clipboard' };
      }
      return {};
    });

    const meeting: RecordData = { id: 'm-m4', title: 'Planning', state: 'complete', revision: 2 };
    const client = makeClient();
    render(<QueryClientProvider client={client}><ExportControls meeting={meeting} open onOpenChange={() => undefined} /></QueryClientProvider>);

    // Copy email enabled even with empty recipients.
    const copyBtn = screen.getByRole('button', { name: 'Copy email' });
    expect(copyBtn).toBeEnabled();
    expect(screen.getByRole('button', { name: 'Open mail draft' })).toBeDisabled();

    fireEvent.click(copyBtn);
    expect(await screen.findByRole('button', { name: 'Copied' })).toBeInTheDocument();
    expect(screen.getByText('Copied email text to clipboard.')).toBeInTheDocument();
    expect(shareCalls[0]?.operation).toBe('copy');
    expect(shareCalls[0]?.recipients).toEqual([]);

    // Fill recipient and open mail draft -> visible truncation notice.
    fireEvent.change(screen.getByLabelText('Recipients, separated by commas'), { target: { value: 'alice@example.com' } });
    fireEvent.click(screen.getByRole('button', { name: 'Open mail draft' }));
    expect(await screen.findByText(/shortened for your mail app/i)).toBeInTheDocument();
  });

  it('Minutes: does not show Not processed yet when minutes already exist', async () => {
    invoke.mockImplementation(async (_command: string, args: { command?: { operation_id?: string } }) => {
      const op = args?.command?.operation_id;
      if (op === 'meetings.finalization') return { items: [] };
      if (op === 'analysis.status') return { items: [] };
      if (op === 'minutes.get') return { item: { id: 'min-existing', revision: 1, sections: [] } };
      return { items: [] };
    });

    const client = makeClient();
    render(<QueryClientProvider client={client}><FinalizationPanel meetingId="m-min" /></QueryClientProvider>);

    expect(await screen.findByText('Minutes generated manually')).toBeInTheDocument();
    expect(screen.queryByText('Not processed yet')).not.toBeInTheDocument();
  });

  it('Copy: uses Your note and Questions and reminders / Generate suggestions', async () => {
    invoke.mockImplementation(async (_command: string, args: { command?: { operation_id?: string } }) => {
      const op = args?.command?.operation_id;
      if (op === 'setup.status') return { llm_ready: true };
      if (op === 'meetings.get') return { item: { id: 'm-copy', state: 'complete' } };
      return { items: [] };
    });

    renderWithRouter(
      <>
        <Citation source={{ type: 'human_note' }} />
        <CitedResult result={{ sections: [{ id: 's1', heading: 'Key point', body: 'Summary', human_note: 'Remember this' }] }} />
        <QuestionsPanel meetingId="m-copy" />
      </>,
    );

    expect(await screen.findByText('Your note')).toBeInTheDocument();
    expect(screen.getByText('Your note: Remember this')).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: 'Questions and reminders' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Generate suggestions' })).toBeInTheDocument();
    expect(screen.queryByText(/Human note/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/Cues/i)).not.toBeInTheDocument();
  });

  it('Notes density: keyboard Alt+Up/Down reorder, per-block menu remove, and Undo after remove', async () => {
    const user = userEvent.setup();
    invoke.mockImplementation(async (_command: string, args: { command?: { operation_id?: string } }) => {
      const op = args?.command?.operation_id;
      if (op === 'notes.get') {
        return {
          item: {
            revision: 1,
            blocks: [
              { id: 'b1', heading: 'First', body: 'One', order: 0 },
              { id: 'b2', heading: 'Second', body: 'Two', order: 1 },
            ],
          },
        };
      }
      if (op === 'notes.save') return { item: { revision: 2, blocks: [] } };
      return { items: [] };
    });

    const client = makeClient();
    render(<QueryClientProvider client={client}><HumanNotes meetingId="m-density" /></QueryClientProvider>);

    const firstHeading = await screen.findByLabelText('Note 1 heading');
    expect(firstHeading).toHaveValue('First');
    expect(screen.getByLabelText('Note 2 heading')).toHaveValue('Second');
    // Always-visible Move up / Move down / Remove buttons are gone.
    expect(screen.queryByRole('button', { name: 'Move up' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Remove' })).not.toBeInTheDocument();

    // Alt+ArrowDown moves first block down.
    fireEvent.keyDown(firstHeading, { key: 'ArrowDown', altKey: true });
    expect(screen.getByLabelText('Note 1 heading')).toHaveValue('Second');
    expect(screen.getByLabelText('Note 2 heading')).toHaveValue('First');

    // Alt+ArrowUp moves it back up.
    fireEvent.keyDown(screen.getByLabelText('Note 2 heading'), { key: 'ArrowUp', altKey: true });
    expect(screen.getByLabelText('Note 1 heading')).toHaveValue('First');

    // Open per-block actions menu and remove first note, then Undo.
    await user.click(screen.getByRole('button', { name: 'Actions for note 1' }));
    await user.click(await screen.findByRole('menuitem', { name: 'Remove' }));

    expect(screen.getByLabelText('Heading')).toHaveValue('Second');
    expect(screen.getByText('Note removed.')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Undo' }));
    expect(screen.getByLabelText('Note 1 heading')).toHaveValue('First');
    expect(screen.getByLabelText('Note 2 heading')).toHaveValue('Second');
  });
});
