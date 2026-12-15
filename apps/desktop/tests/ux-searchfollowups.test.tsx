import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRoute, createRouter, Outlet, RouterProvider } from '@tanstack/react-router';
import { act, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { useState, type ReactNode } from 'react';
import { FollowupsPage, QuickFind, SearchPage } from '../src/features/knowledge';
import { MeetingPage } from '../src/features/meeting';
import { ProjectsPage } from '../src/features/projects';
import { useInterface } from '../src/lib/ui-store';
import { validateSearchParams } from '../src/lib/search-state';

const invoke = vi.hoisted(() => vi.fn());
const listen = vi.hoisted(() => vi.fn(async (_name: string, _cb: (event: { payload: Record<string, unknown> }) => void) => () => undefined));
vi.mock('@tauri-apps/api/core', () => ({ invoke }));
vi.mock('@tauri-apps/api/event', () => ({ listen }));

function makeClient() {
  return new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
}

function renderWithRoutes(initialPath: string, extraRoot?: () => ReactNode) {
  const client = makeClient();
  const root = createRootRoute({
    component: () => (
      <>
        {extraRoot?.()}
        <Outlet />
      </>
    ),
  });
  const meetingRoute = createRoute({
    getParentRoute: () => root,
    path: '/meeting/$meetingId',
    validateSearch: (search: Record<string, unknown>): { utterance?: string } => ({
      ...(typeof search.utterance === 'string' && search.utterance ? { utterance: search.utterance } : {}),
    }),
    component: () => {
      const { meetingId } = meetingRoute.useParams();
      const { utterance } = meetingRoute.useSearch();
      return <MeetingPage meetingId={meetingId} utteranceId={utterance} />;
    },
  });
  const projectsRoute = createRoute({
    getParentRoute: () => root,
    path: '/projects',
    validateSearch: (search: Record<string, unknown>): { projectId?: string } => ({
      ...(typeof search.projectId === 'string' && search.projectId ? { projectId: search.projectId } : {}),
    }),
    component: () => {
      const { projectId } = projectsRoute.useSearch();
      return <ProjectsPage initialProjectId={projectId} />;
    },
  });
  const followupsRoute = createRoute({ getParentRoute: () => root, path: '/followups', component: FollowupsPage });
  const searchRoute = createRoute({
    getParentRoute: () => root,
    path: '/search',
    validateSearch: validateSearchParams,
    component: () => <SearchPage routeSearch={searchRoute.useSearch()} />,
  });
  const homeRoute = createRoute({ getParentRoute: () => root, path: '/', component: () => <div>Home</div> });
  const history = createMemoryHistory({ initialEntries: [initialPath] });
  const router = createRouter({
    routeTree: root.addChildren([homeRoute, meetingRoute, projectsRoute, followupsRoute, searchRoute]),
    history,
  });
  const utils = render(
    <QueryClientProvider client={client}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  return { ...utils, client, router, history };
}

describe('Search & Follow-ups UX improvements', () => {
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
    useInterface.setState({ activeMeeting: null, selectedUtterance: null, playbackMedia: null, panel: 'Transcript' });
  });

  it('F3: paginates search results with Previous page / Next page and page indicator without misleading total', async () => {
    const user = userEvent.setup();
    invoke.mockImplementation(async (_command: string, args: { command?: { operation_id?: string; payload?: Record<string, unknown> } }) => {
      const op = args?.command?.operation_id;
      const payload = args?.command?.payload ?? {};
      if (op === 'projects.list' || op === 'meetings.list') return { items: [] };
      if (op === 'setup.status') return { llm_ready: true, asr_ready: true };
      if (op === 'search.query') {
        if (!payload.cursor) {
          return {
            items: [{ id: 'c1', meeting_id: 'm1', meeting_title: 'Alpha sync', start_utterance_id: 'u1', start_ms: 1000, excerpt: 'Budget approved on page one' }],
            next_cursor: 'cursor-page-2',
            retrieval_mode: 'keyword',
          };
        }
        return {
          items: [{ id: 'c2', meeting_id: 'm2', meeting_title: 'Beta sync', start_utterance_id: 'u2', start_ms: 2000, excerpt: 'Budget approved on page two' }],
          next_cursor: null,
          retrieval_mode: 'keyword',
        };
      }
      return { items: [] };
    });

    renderWithRoutes('/search');

    const input = await screen.findByLabelText('Query');
    await user.type(input, 'Budget');
    await user.click(screen.getByRole('button', { name: 'Search' }));

    expect(await screen.findByText(/Page 1 \(1 shown, more available\)/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Previous page' })).toBeDisabled();
    const nextButton = screen.getByRole('button', { name: 'Next page' });
    expect(nextButton).toBeEnabled();

    await user.click(nextButton);
    expect(await screen.findByText(/Page 2 \(1 shown\)/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Next page' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Previous page' })).toBeEnabled();

    await user.click(screen.getByRole('button', { name: 'Previous page' }));
    expect(await screen.findByText(/Page 1 \(1 shown, more available\)/)).toBeInTheDocument();
  });

  it('M1 & M2: follow-ups show source meeting link, support Dismissed status, and offer Clear filters in empty state', async () => {
    const user = userEvent.setup();
    invoke.mockImplementation(async (_command: string, args: { command?: { operation_id?: string; payload?: Record<string, unknown> } }) => {
      const op = args?.command?.operation_id;
      const payload = args?.command?.payload ?? {};
      if (op === 'projects.list') return { items: [] };
      if (op === 'meetings.list') {
        return { items: [{ id: 'm-1', title: 'Weekly Product Review' }], next_cursor: null };
      }
      if (op === 'followups.list') {
        if (payload.assignee === 'nobody') return { items: [], next_cursor: null };
        if (payload.status === 'dismissed') {
          return {
            items: [{ id: 'a-dismissed', kind: 'action', meeting_id: 'm-1', description: 'Old task', status: 'dismissed', assignee_text: 'Sam', revision: 1 }],
            next_cursor: null,
          };
        }
        return {
          items: [{ id: 'a-open', kind: 'action', meeting_id: 'm-1', description: 'Send recap', status: 'open', assignee_text: 'Alice', revision: 1 }],
          next_cursor: null,
        };
      }
      return { items: [] };
    });

    renderWithRoutes('/followups');

    // M1: global action row shows a subtle link to its source meeting.
    const meetingLink = await screen.findByRole('link', { name: 'Weekly Product Review' });
    expect(meetingLink).toHaveAttribute('href', '/meeting/m-1');

    // M2: Dismissed status is selectable and shows dismissed items.
    await user.click(screen.getByLabelText('Dismissed'));
    expect(await screen.findByText('Old task')).toBeInTheDocument();

    // M2: Empty state with active filter offers "Clear filters" which resets back to default open view.
    await user.type(screen.getByLabelText('Assignee'), 'nobody');
    expect(await screen.findByText('No follow-ups match these filters')).toBeInTheDocument();
    const clearButton = screen.getByRole('button', { name: 'Clear filters' });
    await user.click(clearButton);
    expect(await screen.findByText('Send recap')).toBeInTheDocument();
    expect(screen.getByLabelText('Assignee')).toHaveValue('');
  });

  it('M3: search-focus event on SearchPage refocuses and selects the query input', async () => {
    const user = userEvent.setup();
    invoke.mockResolvedValue({ items: [] });

    renderWithRoutes('/search');

    const input = await screen.findByLabelText('Query');
    if (!(input instanceof HTMLInputElement)) throw new Error('Expected input');
    await user.type(input, 'quarterly plan');
    input.blur();
    expect(document.activeElement).not.toBe(input);

    act(() => {
      window.dispatchEvent(new Event('search-focus'));
    });

    expect(document.activeElement).toBe(input);
    expect(input.selectionStart).toBe(0);
    expect(input.selectionEnd).toBe('quarterly plan'.length);
  });

  it('M6: Ask citations display meeting title and navigate with utterance URL search param', async () => {
    const user = userEvent.setup();
    invoke.mockImplementation(async (_command: string, args: { command?: { operation_id?: string } }) => {
      const op = args?.command?.operation_id;
      if (op === 'setup.status') return { llm_ready: true, asr_ready: true };
      if (op === 'projects.list' || op === 'meetings.list') return { items: [] };
      if (op === 'ask.preview') {
        return {
          query: 'When is launch?',
          destination: 'openai:https://api.openai.com/v1',
          model: 'gpt-4o-mini',
          execution: 'remote',
          fallbacks: [],
          excerpts: [
            {
              source_id: 'utt-42',
              meeting_id: 'm-launch',
              meeting_title: 'Launch Sync',
              start_ms: 65000,
              end_ms: 70000,
              source_revision: 1,
              text: 'Launch is set for Friday.',
            },
          ],
          excerpt_count: 1,
          review_fingerprint: 'fp-launch-1',
          retrieval_mode: 'keyword',
        };
      }
      if (op === 'ask.query') {
        return {
          item: { id: 'ask-1', answer: 'Launch is set for Friday.', insufficient_evidence: 0, destination: 'openai:https://api.openai.com/v1' },
          citations: [
            {
              id: 'cit-1',
              meeting_id: 'm-launch',
              meeting_title: 'Launch Sync',
              source_utterance_id: 'utt-42',
              start_ms: 65000,
              quote_snapshot: 'Launch is set for Friday.',
            },
          ],
          retrieval_mode: 'keyword',
        };
      }
      if (op === 'meetings.get') return { item: { id: 'm-launch', title: 'Launch Sync', state: 'ended' } };
      return { items: [] };
    });

    const { router } = renderWithRoutes('/search');

    await user.type(await screen.findByLabelText('Query'), 'When is launch?');
    await user.click(screen.getByRole('button', { name: 'Ask AI…' }));
    expect(await screen.findByText('openai:https://api.openai.com/v1 (gpt-4o-mini)')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Send to AI' }));

    const citationLink = await screen.findByRole('link', { name: /Launch Sync at 01:05/ });
    expect(citationLink).toBeInTheDocument();

    await user.click(citationLink);
    await waitFor(() => {
      expect(router.state.location.pathname).toBe('/meeting/m-launch');
      expect(router.state.location.search).toEqual({ utterance: 'utt-42' });
    });
    expect(useInterface.getState().selectedUtterance).toEqual({ meetingId: 'm-launch', utteranceId: 'utt-42' });
  });

  it('M7: changing project on SearchPage prunes meetings from other projects and never renders UUID chips', async () => {
    const user = userEvent.setup();
    invoke.mockImplementation(async (_command: string, args: { command?: { operation_id?: string; payload?: Record<string, unknown> } }) => {
      const op = args?.command?.operation_id;
      const payload = args?.command?.payload ?? {};
      if (op === 'setup.status') return { llm_ready: true, asr_ready: true };
      if (op === 'projects.list') {
        return {
          items: [
            { id: 'proj-a', name: 'Project Alpha' },
            { id: 'proj-b', name: 'Project Beta' },
          ],
        };
      }
      if (op === 'meetings.list') {
        const all = [
          { id: '11111111-1111-4111-8111-111111111111', title: 'Alpha Kickoff', project_id: 'proj-a', project_name: 'Project Alpha' },
          { id: '22222222-2222-4222-8222-222222222222', title: 'Beta Planning', project_id: 'proj-b', project_name: 'Project Beta' },
        ];
        if (payload.project_id) {
          return { items: all.filter((m) => m.project_id === payload.project_id), next_cursor: null };
        }
        return { items: all, next_cursor: null };
      }
      return { items: [] };
    });

    renderWithRoutes('/search');

    await user.click(await screen.findByRole('button', { name: /Filters/ }));
    const meetingInput = screen.getByRole('combobox', { name: 'Meetings' });
    await user.click(meetingInput);
    await user.click(await screen.findByRole('option', { name: /Alpha Kickoff/ }));
    expect(screen.getByText('Alpha Kickoff')).toBeInTheDocument();

    // Switch to Project Beta: Alpha Kickoff must be pruned and its UUID must never appear.
    await user.selectOptions(screen.getByLabelText('Project'), 'proj-b');
    await waitFor(() => {
      expect(screen.queryByText('Alpha Kickoff')).not.toBeInTheDocument();
      expect(screen.queryByText('11111111-1111-4111-8111-111111111111')).not.toBeInTheDocument();
    });
  });

  it('Big bet 3: QuickFind searches meetings, projects, and passages and encodes selected passage in URL for back/forward', async () => {
    const user = userEvent.setup();
    invoke.mockImplementation(async (_command: string, args: { command?: { operation_id?: string; payload?: Record<string, unknown> } }) => {
      const op = args?.command?.operation_id;
      const payload = args?.command?.payload ?? {};
      if (op === 'meetings.list') {
        return { items: [{ id: 'm-design', title: 'Design Sprint', project_id: 'p-1', project_name: 'Core' }], next_cursor: null };
      }
      if (op === 'projects.list') {
        return { items: [{ id: 'p-1', name: 'Core Design' }] };
      }
      if (op === 'search.query') {
        return {
          items: [
            {
              id: 'chunk-1',
              meeting_id: 'm-design',
              meeting_title: 'Design Sprint',
              start_utterance_id: 'utt-99',
              start_ms: 15000,
              excerpt: 'Design tokens must come from tokens.css',
            },
          ],
          next_cursor: null,
          retrieval_mode: 'keyword',
        };
      }
      if (op === 'meetings.get') {
        return { item: { id: payload.id ?? 'm-design', title: 'Design Sprint', state: 'ended' } };
      }
      return { items: [] };
    });

    function QuickFindHost() {
      const [open, setOpen] = useState(true);
      return <QuickFind open={open} onOpenChange={setOpen} />;
    }

    const { router, history } = renderWithRoutes('/', () => <QuickFindHost />);

    const quickInput = await screen.findByRole('searchbox', { name: 'Quick find' });
    await user.type(quickInput, 'Design');

    // All three groups appear: Meetings, Projects, Passages.
    expect(await screen.findByRole('option', { name: /^Design Sprint\s*Core$/ })).toBeInTheDocument();
    expect(screen.getByRole('option', { name: /Core Design/ })).toBeInTheDocument();
    const passageOption = await screen.findByRole('option', { name: /Design Sprint at 00:15/ });
    expect(passageOption).toBeInTheDocument();

    // Selecting a passage navigates to the meeting with ?utterance= in the URL.
    await user.click(passageOption);
    await waitFor(() => {
      expect(router.state.location.pathname).toBe('/meeting/m-design');
      expect(router.state.location.search).toEqual({ utterance: 'utt-99' });
    });
    expect(useInterface.getState().selectedUtterance).toEqual({ meetingId: 'm-design', utteranceId: 'utt-99' });

    // Back/forward history restores URL and selectedUtterance.
    await act(async () => {
      history.back();
    });
    await waitFor(() => {
      expect(router.state.location.pathname).toBe('/');
    });
    await act(async () => {
      history.forward();
    });
    await waitFor(() => {
      expect(router.state.location.pathname).toBe('/meeting/m-design');
      expect(router.state.location.search).toEqual({ utterance: 'utt-99' });
      expect(useInterface.getState().selectedUtterance).toEqual({ meetingId: 'm-design', utteranceId: 'utt-99' });
    });
  });
});
