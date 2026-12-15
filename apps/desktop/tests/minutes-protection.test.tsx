import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRoute, createRouter, RouterProvider } from '@tanstack/react-router';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { resetWorkspaceDrafts } from '../src/lib/drafts';
import { useInterface } from '../src/lib/ui-store';
import { MinutesPanel } from '../src/features/minutes';
import type { RecordData } from '../src/lib/data';

const invoke = vi.hoisted(() => vi.fn());
const listen = vi.hoisted(() => vi.fn(async () => () => undefined));
vi.mock('@tauri-apps/api/core', () => ({ invoke }));
vi.mock('@tauri-apps/api/event', () => ({ listen }));

function renderMinutes(meeting: RecordData) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  const root = createRootRoute({ component: () => <MinutesPanel meeting={meeting} /> });
  const route = createRoute({ getParentRoute: () => root, path: '/meeting/$meetingId', component: () => null });
  const router = createRouter({ routeTree: root.addChildren([route]), history: createMemoryHistory({ initialEntries: ['/'] }) });
  return render(<QueryClientProvider client={client}><RouterProvider router={router} /></QueryClientProvider>);
}

const MEETING: RecordData = { id: 'm1', title: 'Weekly sync', state: 'complete', transcript_revision: 3 };

describe('minutes protection UX', () => {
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
    useInterface.setState({ activeMeeting: 'm1', selectedUtterance: null, playbackMedia: null, panel: 'Minutes' });
  });

  it('keeps one-click regeneration when there are no manual edits and offers Undo', async () => {
    const user = userEvent.setup();
    const calls: { op: string; payload: RecordData }[] = [];
    let currentMinutes: RecordData = {
      id: 'm1',
      revision: 1,
      sections: [{ id: 'summary', title: 'Summary', text: 'Summary v1', source: 'Human note', citations: [], note_ids: ['summary'] }],
    };
    let versions: RecordData[] = [];

    invoke.mockImplementation(async (_command: string, args: { command?: { operation_id?: string; payload?: RecordData } }) => {
      const op = args?.command?.operation_id ?? '';
      const payload = args?.command?.payload ?? {};
      calls.push({ op, payload });
      if (op === 'setup.status') return { llm_ready: true, asr_ready: true };
      if (op === 'notes.get') return { item: { revision: 2, blocks: [] } };
      if (op === 'analysis.status') return { items: [] };
      if (op === 'minutes.get') return { item: currentMinutes, candidates: [], pending_candidate: null, versions };
      if (op === 'minutes.prepare') {
        versions = [{ id: 'ver-1', approved_revision: 1, reason: 'before_replace', created_at: 1000, sections: currentMinutes.sections ?? [] }];
        currentMinutes = {
          ...currentMinutes,
          revision: 2,
          sections: [{ id: 'summary', title: 'Summary', text: 'Summary v2', source: 'Human note', citations: [], note_ids: ['summary'] }],
        };
        return { item: currentMinutes, previous_version_id: 'ver-1', requires_review: false, approved: true };
      }
      if (op === 'minutes.restore') {
        currentMinutes = {
          ...currentMinutes,
          revision: 3,
          sections: [{ id: 'summary', title: 'Summary', text: 'Summary v1', source: 'Human note', citations: [], note_ids: ['summary'] }],
        };
        return { item: currentMinutes, restored_version_id: 'ver-1', previous_version_id: 'ver-2' };
      }
      return { items: [] };
    });

    renderMinutes(MEETING);
    await user.click(await screen.findByRole('button', { name: 'Regenerate minutes' }));

    expect(await screen.findByText('Summary v2')).toBeInTheDocument();
    expect(screen.queryByRole('dialog', { name: 'Review regenerated minutes' })).not.toBeInTheDocument();
    expect(calls.find((c) => c.op === 'minutes.prepare')?.payload.expected_minutes_revision).toBe(1);

    await user.click(await screen.findByRole('button', { name: 'Undo' }));
    await waitFor(() => expect(calls.some((c) => c.op === 'minutes.restore' && c.payload.version_id === 'ver-1' && c.payload.expected_revision === 2)).toBe(true));
    expect(await screen.findByText('Summary v1')).toBeInTheDocument();
  });

  it('opens per-section review when manual edits exist, retains manual sections by default, and applies selection', async () => {
    const user = userEvent.setup();
    const calls: { op: string; payload: RecordData }[] = [];
    let currentMinutes: RecordData = {
      id: 'm1',
      revision: 2,
      manually_edited: true,
      sections: [
        { id: 'summary', title: 'Summary', text: 'Summary v1', source: 'Human note', citations: [], note_ids: ['summary'], manually_edited: false },
        { id: 'decisions', title: 'Decisions', text: 'El lunes', source: 'Human note', citations: [], note_ids: ['decisions'], manually_edited: true },
      ],
    };
    let pending: RecordData | null = null;

    invoke.mockImplementation(async (_command: string, args: { command?: { operation_id?: string; payload?: RecordData } }) => {
      const op = args?.command?.operation_id ?? '';
      const payload = args?.command?.payload ?? {};
      calls.push({ op, payload });
      if (op === 'setup.status') return { llm_ready: true, asr_ready: true };
      if (op === 'notes.get') return { item: { revision: 3, blocks: [] } };
      if (op === 'analysis.status') return { items: [] };
      if (op === 'minutes.get') return { item: currentMinutes, candidates: pending ? [pending] : [], pending_candidate: pending, versions: [] };
      if (op === 'minutes.prepare') {
        pending = {
          id: 'cand-2',
          state: 'candidate',
          requires_review: true,
          review_reason: 'manual_edits',
          approved_base_revision: 2,
          sections: [
            { id: 'summary', title: 'Summary', text: 'Summary v2' },
            { id: 'decisions', title: 'Decisions', text: 'El viernes' },
          ],
          section_diffs: [
            {
              id: 'summary',
              title: 'Summary',
              current_title: 'Summary',
              current_text: 'Summary v1',
              candidate_title: 'Summary',
              candidate_text: 'Summary v2',
              manually_edited: false,
              changed: true,
              default_choice: 'candidate',
            },
            {
              id: 'decisions',
              title: 'Decisions',
              current_title: 'Decisions',
              current_text: 'El lunes',
              candidate_title: 'Decisions',
              candidate_text: 'El viernes',
              manually_edited: true,
              changed: true,
              default_choice: 'keep',
            },
          ],
        };
        return { item: currentMinutes, candidate: pending, requires_review: true, review_reason: 'manual_edits', approved: false };
      }
      if (op === 'minutes.approve') {
        pending = null;
        currentMinutes = {
          ...currentMinutes,
          revision: 3,
          sections: [
            { id: 'summary', title: 'Summary', text: 'Summary v2', source: 'Human note', citations: [], note_ids: ['summary'], manually_edited: false },
            { id: 'decisions', title: 'Decisions', text: 'El lunes', source: 'Human note', citations: [], note_ids: ['decisions'], manually_edited: true },
          ],
        };
        return { item: currentMinutes, previous_version_id: 'ver-2', requires_review: false, approved: true };
      }
      return { items: [] };
    });

    renderMinutes(MEETING);
    await user.click(await screen.findByRole('button', { name: 'Regenerate minutes' }));

    expect(await screen.findByRole('dialog', { name: 'Review regenerated minutes' })).toBeInTheDocument();
    expect(screen.getByRole('region', { name: 'Current: Decisions' })).toHaveTextContent('El lunes');
    expect(screen.getByRole('region', { name: 'New draft: Decisions' })).toHaveTextContent('El viernes');

    await user.click(screen.getByRole('button', { name: 'Apply selection' }));

    await waitFor(() => {
      const approveCall = calls.find((c) => c.op === 'minutes.approve');
      expect(approveCall?.payload).toEqual({
        id: 'cand-2',
        expected_revision: 2,
        section_choices: { summary: 'candidate', decisions: 'keep' },
      });
    });
    expect(await screen.findByText('Summary v2')).toBeInTheDocument();
    expect(screen.getByText('El lunes')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Undo' })).toBeInTheDocument();
  });

  it('surfaces a pending candidate returned by minutes.get after navigating back', async () => {
    const user = userEvent.setup();
    const pending: RecordData = {
      id: 'cand-pending',
      state: 'candidate',
      requires_review: true,
      review_reason: 'manual_edits',
      approved_base_revision: 2,
      sections: [{ id: 'decisions', title: 'Decisions', text: 'El viernes' }],
      section_diffs: [
        {
          id: 'decisions',
          title: 'Decisions',
          current_title: 'Decisions',
          current_text: 'El lunes',
          candidate_title: 'Decisions',
          candidate_text: 'El viernes',
          manually_edited: true,
          changed: true,
          default_choice: 'keep',
        },
      ],
    };

    invoke.mockImplementation(async (_command: string, args: { command?: { operation_id?: string } }) => {
      const op = args?.command?.operation_id ?? '';
      if (op === 'setup.status') return { llm_ready: true, asr_ready: true };
      if (op === 'notes.get') return { item: { revision: 2, blocks: [] } };
      if (op === 'analysis.status') return { items: [] };
      if (op === 'minutes.get') {
        return {
          item: {
            id: 'm1',
            revision: 2,
            sections: [{ id: 'decisions', title: 'Decisions', text: 'El lunes', source: 'Human note', citations: [], note_ids: ['decisions'], manually_edited: true }],
          },
          candidates: [pending],
          pending_candidate: pending,
          versions: [],
        };
      }
      return { items: [] };
    });

    renderMinutes(MEETING);
    await user.click(await screen.findByRole('button', { name: 'Compare and apply' }));
    expect(await screen.findByRole('dialog', { name: 'Review regenerated minutes' })).toBeInTheDocument();
  });
});
