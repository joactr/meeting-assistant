import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRoute, createRouter, Outlet, RouterProvider } from '@tanstack/react-router';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { LibraryPage } from '../src/features/library';
import { ResumeMeeting } from '../src/features/resume';
import type { RecordData } from '../src/lib/data';

const invoke = vi.hoisted(() => vi.fn());
const listen = vi.hoisted(() => vi.fn(async () => () => undefined));
vi.mock('@tauri-apps/api/core', () => ({ invoke }));
vi.mock('@tauri-apps/api/event', () => ({ listen }));

function makeClient() {
  return new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
}

function renderResume(meeting: RecordData) {
  const client = makeClient();
  const root = createRootRoute({ component: () => <Outlet /> });
  const home = createRoute({
    getParentRoute: () => root,
    path: '/',
    component: () => <ResumeMeeting meeting={meeting} />,
  });
  const meetingRoute = createRoute({
    getParentRoute: () => root,
    path: '/meeting/$meetingId',
    component: () => <div>Target meeting</div>,
  });
  const router = createRouter({
    routeTree: root.addChildren([home, meetingRoute]),
    history: createMemoryHistory({ initialEntries: ['/'] }),
  });
  return render(
    <QueryClientProvider client={client}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
}

function renderLibrary() {
  const client = makeClient();
  const root = createRootRoute({ component: () => <Outlet /> });
  const home = createRoute({ getParentRoute: () => root, path: '/', component: LibraryPage });
  const meetingRoute = createRoute({
    getParentRoute: () => root,
    path: '/meeting/$meetingId',
    component: () => <div>Target meeting</div>,
  });
  const router = createRouter({
    routeTree: root.addChildren([home, meetingRoute]),
    history: createMemoryHistory({ initialEntries: ['/'] }),
  });
  return render(
    <QueryClientProvider client={client}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
}

describe('ResumeMeeting and calendar series continuity', () => {
  beforeEach(() => {
    Object.defineProperty(window, '__TAURI_INTERNALS__', { value: {}, configurable: true });
    localStorage.clear();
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
  });

  it('shows open actions, changed decisions, open questions, closes original action and adds to agenda idempotently', async () => {
    const user = userEvent.setup();
    let actionClosed = false;
    let inAgenda = false;
    const calls: { op: string; payload: Record<string, unknown> }[] = [];

    invoke.mockImplementation(async (_command: string, args: { command?: { operation_id?: string; payload?: Record<string, unknown> } }) => {
      const op = args?.command?.operation_id ?? '';
      const payload = args?.command?.payload ?? {};
      calls.push({ op, payload });
      if (op === 'resume.get') {
        return {
          meeting_id: 'm-mon',
          mode: 'series',
          calendar_series_id: 'series-1',
          previous_meeting: { id: 'm-fri', title: 'Friday Sync', started_at: 1700000000000 },
          series_meetings: [{ id: 'm-fri', title: 'Friday Sync', started_at: 1700000000000 }],
          available_meetings: [{ id: 'm-fri', title: 'Friday Sync', started_at: 1700000000000 }],
          unresolved_actions: actionClosed ? [] : [{
            id: 'a-1',
            revision: 2,
            meeting_id: 'm-fri',
            meeting_title: 'Friday Sync',
            description: 'Ana revisa el contrato',
            assignee: 'Ana',
            due_date: '2026-12-14',
            priority: 'high',
            status: 'open',
            sources: [{ kind: 'utterance', meeting_id: 'm-fri', meeting_title: 'Friday Sync', utterance_id: 'u-9', start_ms: 90000, quote: 'Ana revisa el contrato' }],
            agenda_key: 'action:a-1',
            agenda_text: 'Ana revisa el contrato (Ana)',
            in_agenda: inAgenda,
          }],
          changed_decisions: [{
            id: 'diff:d1:d2',
            change_kind: 'updated',
            relation: 'updated',
            previous: { id: 'd1', meeting_id: 'm-prev', meeting_title: 'Earlier Sync', title: 'Contract signing', description: 'Friday', status: 'agreed', sources: [] },
            current: { id: 'd2', meeting_id: 'm-fri', meeting_title: 'Friday Sync', title: 'Contract signing', description: 'Monday', status: 'agreed', sources: [{ kind: 'utterance', meeting_id: 'm-fri', meeting_title: 'Friday Sync', utterance_id: 'u-10', start_ms: 120000 }] },
            agenda_key: 'decision:d2',
            agenda_text: 'Decision: Contract signing',
            in_agenda: false,
          }],
          recent_decisions: [],
          open_questions: [{
            id: 'q-1',
            revision: 1,
            meeting_id: 'm-fri',
            meeting_title: 'Friday Sync',
            text: 'Who owns the rollout?',
            status: 'open',
            sources: [{ kind: 'utterance', meeting_id: 'm-fri', meeting_title: 'Friday Sync', utterance_id: 'u-11', start_ms: 150000 }],
            agenda_key: 'question:q-1',
            agenda_text: 'Who owns the rollout?',
            in_agenda: false,
          }],
        };
      }
      if (op === 'actions.update') {
        actionClosed = true;
        return { item: { id: 'a-1', revision: 3, status: 'done' } };
      }
      if (op === 'resume.add_agenda') {
        inAgenda = true;
        return { added: true, duplicate: false, agenda_key: payload.agenda_key };
      }
      return { items: [] };
    });

    renderResume({ id: 'm-mon', title: 'Monday Sync', state: 'draft', calendar_series_id: 'series-1' });

    expect(await screen.findByText('Ana revisa el contrato')).toBeTruthy();
    expect(screen.getByText('Ana')).toBeTruthy();
    expect(screen.getByText('Friday Sync at 01:30')).toBeTruthy();
    expect(screen.getByText('Previous')).toBeTruthy();
    expect(screen.getByText('Current')).toBeTruthy();
    expect(screen.getByText('Who owns the rollout?')).toBeTruthy();

    // Add action to agenda -> button switches to "In agenda" and becomes disabled
    const addButtons = screen.getAllByRole('button', { name: 'Add to agenda' });
    await user.click(addButtons[0]!);
    await waitFor(() => {
      expect(calls.some((c) => c.op === 'resume.add_agenda' && c.payload.agenda_key === 'action:a-1')).toBe(true);
    });
    expect(await screen.findByRole('button', { name: 'In agenda' })).toHaveProperty('disabled', true);

    // Close the original action
    await user.click(screen.getByRole('checkbox', { name: 'Mark "Ana revisa el contrato" done' }));
    await waitFor(() => {
      expect(calls.some((c) => c.op === 'actions.update' && c.payload.id === 'a-1' && c.payload.status === 'done')).toBe(true);
    });
    await waitFor(() => {
      expect(screen.queryByText('Ana revisa el contrato')).toBeNull();
    });
  });

  it('lets the user manually choose a previous meeting when no calendar series is linked', async () => {
    const user = userEvent.setup();
    invoke.mockImplementation(async (_command: string, args: { command?: { operation_id?: string; payload?: Record<string, unknown> } }) => {
      const op = args?.command?.operation_id ?? '';
      const payload = args?.command?.payload ?? {};
      if (op === 'resume.get') {
        if (payload.previous_meeting_id === 'm-old') {
          return {
            meeting_id: 'm-new',
            mode: 'manual',
            calendar_series_id: null,
            previous_meeting: { id: 'm-old', title: 'Manual Previous', started_at: 1700000000000 },
            series_meetings: [{ id: 'm-old', title: 'Manual Previous', started_at: 1700000000000 }],
            available_meetings: [{ id: 'm-old', title: 'Manual Previous', started_at: 1700000000000 }],
            unresolved_actions: [],
            changed_decisions: [],
            recent_decisions: [{ id: 'd-solo', meeting_id: 'm-old', meeting_title: 'Manual Previous', title: 'Keep beta scope', sources: [] }],
            open_questions: [],
          };
        }
        return {
          meeting_id: 'm-new',
          mode: 'none',
          calendar_series_id: null,
          previous_meeting: null,
          series_meetings: [],
          available_meetings: [{ id: 'm-old', title: 'Manual Previous', started_at: 1700000000000 }],
          unresolved_actions: [],
          changed_decisions: [],
          recent_decisions: [],
          open_questions: [],
        };
      }
      return { items: [] };
    });

    renderResume({ id: 'm-new', title: 'Ad-hoc Sync', state: 'draft' });
    expect(await screen.findByText(/No calendar series linked/)).toBeTruthy();

    await user.selectOptions(screen.getByLabelText('Previous meeting'), 'm-old');
    expect(await screen.findByText('No known decision changes')).toBeTruthy();
    expect(screen.getByText('Decisions from last meeting (1)')).toBeTruthy();
  });

  it('links prior series meetings in Library Upcoming and preserves calendar_series_id in PrepareEvent', async () => {
    const user = userEvent.setup();
    const createdPayloads: Record<string, unknown>[] = [];
    invoke.mockImplementation(async (command: string, args: { command?: { operation_id?: string; payload?: Record<string, unknown> } }) => {
      if (command === 'native_preferences_get') return { preferences: {} };
      if (command === 'native_preferences_set') return { preferences: {} };
      const op = args?.command?.operation_id ?? '';
      const payload = args?.command?.payload ?? {};
      if (op === 'projects.list' || op === 'meetings.list' || op === 'jobs.attention') return { items: [] };
      if (op === 'calendar.events') {
        return {
          items: [{
            id: 'ev-2',
            title: 'Weekly Ops',
            start: '2035-01-08T10:00:00Z',
            end: '2035-01-08T11:00:00Z',
            original_timezone: 'UTC',
            series_id: 'weekly-ops',
            cancelled: false,
            prior_meetings: [{ id: 'm-fri', title: 'Weekly Ops - Friday' }],
          }],
        };
      }
      if (op === 'calendar.select') {
        return {
          draft: {
            title: 'Weekly Ops',
            calendar_event_id: 'ev-2',
            calendar_series_id: 'weekly-ops',
            project_id: null,
            state: 'draft',
          },
          prior_meeting_ids: ['m-fri'],
          prior_meetings: [{ id: 'm-fri', title: 'Weekly Ops - Friday' }],
          requires_explicit_start: true,
        };
      }
      if (op === 'meetings.create') {
        createdPayloads.push(payload);
        return { item: { id: 'm-mon', title: 'Weekly Ops', state: 'draft', calendar_series_id: 'weekly-ops' } };
      }
      return { items: [] };
    });

    renderLibrary();
    await user.click(await screen.findByRole('tab', { name: 'Upcoming' }));

    const seriesLink = await screen.findByRole('link', { name: 'Weekly Ops - Friday' });
    expect(seriesLink.getAttribute('href')).toContain('/meeting/m-fri');

    await user.click(screen.getByRole('button', { name: 'Prepare meeting' }));
    await user.click(await screen.findByRole('button', { name: 'Create' }));
    await waitFor(() => {
      expect(createdPayloads.length).toBe(1);
      expect(createdPayloads[0]?.calendar_series_id).toBe('weekly-ops');
      expect(createdPayloads[0]?.calendar_event_id).toBe('ev-2');
    });
  });
});
