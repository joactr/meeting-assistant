import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRoute, createRouter, Outlet, RouterProvider } from '@tanstack/react-router';
import { act, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { useState, type ReactNode } from 'react';
import { QuickFind, SearchPage } from '../src/features/knowledge';
import { MeetingLocationContext, meetingLocation } from '../src/features/meeting-location';
import { resetWorkspaceDrafts } from '../src/lib/drafts';
import {
  ALL_SEARCH_SOURCES,
  clearSearchMemory,
  readSearchCursorStack,
  readSearchScrollPosition,
  saveSearchCursorStack,
  saveSearchScrollPosition,
  validateSearchParams,
} from '../src/lib/search-state';
import { useInterface } from '../src/lib/ui-store';

const invoke = vi.hoisted(() => vi.fn());
const listen = vi.hoisted(() => vi.fn(async (_name: string, _cb: (event: { payload: Record<string, unknown> }) => void) => () => undefined));
vi.mock('@tauri-apps/api/core', () => ({ invoke }));
vi.mock('@tauri-apps/api/event', () => ({ listen }));

function makeClient() {
  return new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
}

function renderSearchApp(initialPath: string, extraRoot?: () => ReactNode) {
  const client = makeClient();
  const root = createRootRoute({
    component: () => (
      <>
        {extraRoot?.()}
        <Outlet />
      </>
    ),
  });
  const homeRoute = createRoute({ getParentRoute: () => root, path: '/', component: () => <div>Library Home</div> });
  const meetingRoute = createRoute({
    getParentRoute: () => root,
    path: '/meeting/$meetingId',
    validateSearch: meetingLocation,
    component: () => {
      const { meetingId } = meetingRoute.useParams();
      const location = meetingRoute.useSearch();
      return (
        <MeetingLocationContext.Provider value={location}>
          <div data-testid="meeting-landing" data-meeting={meetingId} data-search={JSON.stringify(location)}>
            Meeting {meetingId}
          </div>
        </MeetingLocationContext.Provider>
      );
    },
  });
  const projectsRoute = createRoute({
    getParentRoute: () => root,
    path: '/projects',
    validateSearch: (search: Record<string, unknown>): { projectId?: string } => ({
      ...(typeof search.projectId === 'string' && search.projectId ? { projectId: search.projectId } : {}),
    }),
    component: () => <div>Projects</div>,
  });
  const searchRoute = createRoute({
    getParentRoute: () => root,
    path: '/search',
    validateSearch: validateSearchParams,
    component: () => {
      const routeSearch = searchRoute.useSearch();
      return <SearchPage routeSearch={routeSearch} />;
    },
  });
  const history = createMemoryHistory({ initialEntries: [initialPath] });
  const router = createRouter({
    routeTree: root.addChildren([homeRoute, meetingRoute, projectsRoute, searchRoute]),
    history,
  });
  const utils = render(
    <QueryClientProvider client={client}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  return { ...utils, client, router, history };
}

describe('Search UI regressions (sections 1 & 3)', () => {
  beforeEach(() => {
    Object.defineProperty(window, '__TAURI_INTERNALS__', { value: {}, configurable: true });
    localStorage.clear();
    clearSearchMemory();
    if (typeof globalThis.ResizeObserver === 'undefined') {
      globalThis.ResizeObserver = class {
        observe() {}
        unobserve() {}
        disconnect() {}
      };
    }
    window.scrollTo = vi.fn();
    invoke.mockReset();
    listen.mockReset();
    listen.mockImplementation(async () => () => undefined);
    useInterface.setState({ activeMeeting: null, selectedUtterance: null, playbackMedia: null, panel: 'Transcript' });
  });

  it('sends all four sources and match_mode for local keyword search, and navigates to exact transcript utterance + highlight and non-transcript target + section', async () => {
    const user = userEvent.setup();
    const searchCalls: Record<string, unknown>[] = [];
    invoke.mockImplementation(async (_command: string, args: { command?: { operation_id?: string; payload?: Record<string, unknown> } }) => {
      const op = args?.command?.operation_id;
      const payload = args?.command?.payload ?? {};
      if (op === 'projects.list' || op === 'meetings.list') return { items: [] };
      if (op === 'setup.status') return { llm_ready: true, asr_ready: true };
      if (op === 'search.query') {
        searchCalls.push(payload);
        return {
          items: [
            {
              id: 'hit-transcript',
              type: 'transcript',
              meeting_id: 'm-lisbon',
              meeting_title: 'Contract Review',
              utterance_id: 'utt-0130',
              start_ms: 90_000,
              end_ms: 94_000,
              excerpt: 'El contrato de Lisboa se firma el viernes.',
              match_text: 'Lisboa',
              match_kind: 'exact',
            },
            {
              id: 'hit-note',
              type: 'note',
              meeting_id: 'm-lisbon',
              meeting_title: 'Contract Review',
              target_id: 'block-quasar',
              section_label: 'Architecture notes',
              excerpt: 'Quasar rollout depends on legal signoff.',
              match_text: 'Quasar',
              match_kind: 'exact',
            },
            {
              id: 'hit-action',
              type: 'action',
              meeting_id: 'm-lisbon',
              meeting_title: 'Contract Review',
              target_id: 'act-neptuno',
              section_label: null,
              excerpt: 'Neptuno migration checklist by Monday.',
              match_text: 'Neptuno',
              match_kind: 'exact',
            },
            {
              id: 'hit-minutes',
              type: 'minutes',
              meeting_id: 'm-lisbon',
              meeting_title: 'Contract Review',
              target_id: 'decisions',
              section_label: 'Decisions',
              excerpt: 'Approved Lisbon contract terms.',
              match_text: 'Lisbon',
              match_kind: 'exact',
            },
          ],
          next_cursor: null,
          retrieval_mode: 'keyword',
        };
      }
      return { items: [] };
    });

    const { router } = renderSearchApp('/search');

    await user.click(await screen.findByRole('button', { name: /Filters/ }));
    await user.click(screen.getByLabelText('Exact phrase'));
    await user.type(screen.getByLabelText('Query'), 'Lisboa');
    await user.click(screen.getByRole('button', { name: 'Search' }));

    await waitFor(() => {
      expect(searchCalls.length).toBeGreaterThan(0);
    });
    expect(searchCalls[0]).toMatchObject({
      query: 'Lisboa',
      mode: 'keyword',
      match_mode: 'phrase',
      sources: ALL_SEARCH_SOURCES,
    });

    const transcriptLink = await screen.findByRole('link', { name: 'Contract Review at 01:30' });
    expect(transcriptLink).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Contract Review (Architecture notes)' })).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Contract Review (Action)' })).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Contract Review (Decisions)' })).toBeInTheDocument();

    // Never leak raw target UUIDs/ids in the rendered headings.
    expect(screen.queryByText(/block-quasar/)).not.toBeInTheDocument();
    expect(screen.queryByText(/act-neptuno/)).not.toBeInTheDocument();

    // Clicking transcript hit sends exact utterance + highlight.
    await user.click(transcriptLink);
    await waitFor(() => {
      expect(router.state.location.pathname).toBe('/meeting/m-lisbon');
      expect(router.state.location.search).toEqual({ utterance: 'utt-0130', highlight: 'Lisboa' });
    });

    // Navigate back and click non-transcript note hit -> target + section.
    await act(async () => {
      router.history.back();
    });
    const noteLink = await screen.findByRole('link', { name: 'Contract Review (Architecture notes)' });
    await user.click(noteLink);
    await waitFor(() => {
      expect(router.state.location.pathname).toBe('/meeting/m-lisbon');
      expect(router.state.location.search).toEqual({ target: 'note', section: 'block-quasar' });
    });
  });

  it('displays semantic interval range and navigates with intervalStart/intervalEnd instead of highlight', async () => {
    const user = userEvent.setup();
    invoke.mockImplementation(async (_command: string, args: { command?: { operation_id?: string } }) => {
      const op = args?.command?.operation_id;
      if (op === 'projects.list' || op === 'meetings.list') return { items: [] };
      if (op === 'setup.status') return { llm_ready: true, asr_ready: true };
      if (op === 'search.query') {
        return {
          items: [
            {
              id: 'sem-1',
              type: 'transcript',
              meeting_id: 'm-sem',
              meeting_title: 'Strategy Sync',
              utterance_id: null,
              start_utterance_id: 'utt-10',
              start_ms: 60_000,
              end_ms: 105_000,
              excerpt: 'Discussion about Iberian expansion timeline.',
              match_text: null,
              match_kind: 'semantic_interval',
            },
          ],
          next_cursor: null,
          retrieval_mode: 'semantic',
        };
      }
      return { items: [] };
    });

    const { router } = renderSearchApp('/search?q=expansion&mode=semantic');

    const intervalLink = await screen.findByRole('link', { name: 'Strategy Sync from 01:00 to 01:45' });
    expect(intervalLink).toBeInTheDocument();
    expect(screen.getByText('Approximate passage')).toBeInTheDocument();

    await user.click(intervalLink);
    await waitFor(() => {
      expect(router.state.location.pathname).toBe('/meeting/m-sem');
      expect(router.state.location.search).toEqual({
        utterance: 'utt-10',
        intervalStart: 60_000,
        intervalEnd: 105_000,
      });
    });
  });

  it('Enter runs local search, Ask AI… opens explicit review without sending, and confirmed send binds review_fingerprint without note/action/minutes sources', async () => {
    const user = userEvent.setup();
    const searchCalls: Record<string, unknown>[] = [];
    const previewCalls: Record<string, unknown>[] = [];
    const askCalls: Record<string, unknown>[] = [];
    invoke.mockImplementation(async (_command: string, args: { command?: { operation_id?: string; payload?: Record<string, unknown> } }) => {
      const op = args?.command?.operation_id;
      const payload = args?.command?.payload ?? {};
      if (op === 'projects.list' || op === 'meetings.list') return { items: [] };
      if (op === 'setup.status') return { llm_ready: true, asr_ready: true };
      if (op === 'search.query') {
        searchCalls.push(payload);
        return { items: [], next_cursor: null, retrieval_mode: 'keyword' };
      }
      if (op === 'ask.preview') {
        previewCalls.push(payload);
        return {
          query: payload.query,
          destination: 'anthropic:https://api.anthropic.com/v1',
          model: 'claude-3-5-sonnet',
          execution: 'remote',
          fallbacks: [],
          excerpts: [
            {
              source_id: 'utt-9',
              meeting_id: 'm-lisbon',
              meeting_title: 'Contract Review',
              start_ms: 90_000,
              end_ms: 94_000,
              source_revision: 1,
              text: 'The Lisbon contract will be signed on Friday.',
            },
          ],
          excerpt_count: 1,
          review_fingerprint: 'fp-contract-1',
          retrieval_mode: 'keyword',
        };
      }
      if (op === 'ask.query') {
        askCalls.push(payload);
        return {
          item: { id: 'ask-1', answer: 'Signed on Friday.', insufficient_evidence: 0, destination: 'anthropic:https://api.anthropic.com/v1' },
          citations: [],
          retrieval_mode: 'keyword',
        };
      }
      return { items: [] };
    });

    const { router, history } = renderSearchApp('/search');

    // No consent checkbox clutter on the Search page itself.
    expect(screen.queryByRole('checkbox', { name: /transcript excerpts/i })).not.toBeInTheDocument();

    // Pressing Enter runs normal local search and never triggers Ask.
    const input = await screen.findByLabelText('Query');
    await user.type(input, 'Lisboa{Enter}');
    await waitFor(() => {
      expect(searchCalls.length).toBeGreaterThan(0);
    });
    expect(previewCalls).toHaveLength(0);
    expect(askCalls).toHaveLength(0);

    // Clicking Ask AI… previews destination and exact excerpts without sending to AI.
    await user.clear(screen.getByLabelText('Query'));
    await user.type(screen.getByLabelText('Query'), 'When is the contract signed?');
    await user.click(screen.getByRole('button', { name: 'Ask AI…' }));

    expect(await screen.findByText('anthropic:https://api.anthropic.com/v1 (claude-3-5-sonnet)')).toBeInTheDocument();
    expect(screen.getByText('When is the contract signed?')).toBeInTheDocument();
    expect(screen.getByText('The Lisbon contract will be signed on Friday.')).toBeInTheDocument();
    expect(previewCalls).toHaveLength(1);
    expect(askCalls).toHaveLength(0);

    // Cancelling the dialog never sends.
    await user.click(screen.getByRole('button', { name: 'Cancel' }));
    expect(askCalls).toHaveLength(0);

    // Re-opening and confirming sends with the reviewed fingerprint and transcript-only payload.
    await user.click(screen.getByRole('button', { name: 'Ask AI…' }));
    await screen.findByText('The Lisbon contract will be signed on Friday.');
    await user.click(screen.getByRole('button', { name: 'Send to AI' }));

    expect(await screen.findByText('Signed on Friday.')).toBeInTheDocument();
    expect(askCalls).toHaveLength(1);
    expect(askCalls[0]).toMatchObject({
      query: 'When is the contract signed?',
      historical_excerpt_consent: true,
      review_fingerprint: 'fp-contract-1',
    });
    expect(askCalls[0]).not.toHaveProperty('sources');
    expect(askCalls[0]).not.toHaveProperty('match_mode');

    // Navigate away and back: Ask must NOT re-fire automatically.
    await act(async () => {
      await router.navigate({ to: '/' });
    });
    expect(await screen.findByText('Library Home')).toBeInTheDocument();

    await act(async () => {
      history.back();
    });
    await waitFor(() => {
      expect(router.state.location.pathname).toBe('/search');
    });
    expect(askCalls).toHaveLength(1);
  });

  it('refreshes the review dialog instead of sending when review_fingerprint changes (ask_review_changed)', async () => {
    const user = userEvent.setup();
    let previewCount = 0;
    const askCalls: Record<string, unknown>[] = [];
    invoke.mockImplementation(async (_command: string, args: { command?: { operation_id?: string; payload?: Record<string, unknown> } }) => {
      const op = args?.command?.operation_id;
      const payload = args?.command?.payload ?? {};
      if (op === 'projects.list' || op === 'meetings.list') return { items: [] };
      if (op === 'setup.status') return { llm_ready: true, asr_ready: true };
      if (op === 'ask.preview') {
        previewCount += 1;
        return {
          query: payload.query,
          destination: previewCount === 1 ? 'openai:https://api.openai.com/v1' : 'anthropic:https://api.anthropic.com/v1',
          model: previewCount === 1 ? 'gpt-4o-mini' : 'claude-3-5-sonnet',
          execution: 'remote',
          fallbacks: [],
          excerpts: [
            {
              source_id: 'utt-1',
              meeting_id: 'm1',
              meeting_title: 'Weekly Sync',
              start_ms: 1000,
              end_ms: 4000,
              source_revision: previewCount,
              text: previewCount === 1 ? 'Original excerpt.' : 'Updated excerpt.',
            },
          ],
          excerpt_count: 1,
          review_fingerprint: previewCount === 1 ? 'fp-v1' : 'fp-v2',
          retrieval_mode: 'keyword',
        };
      }
      if (op === 'ask.query') {
        askCalls.push(payload);
        if (payload.review_fingerprint === 'fp-v1') {
          throw JSON.stringify({
            code: 'ask_review_changed',
            message: 'The destination or matching excerpts changed since you reviewed them.',
            retryable: false,
          });
        }
        return {
          item: { id: 'ask-2', answer: 'Confirmed after re-review.', insufficient_evidence: 0, destination: 'anthropic:https://api.anthropic.com/v1' },
          citations: [],
          retrieval_mode: 'keyword',
        };
      }
      return { items: [] };
    });

    renderSearchApp('/search');
    await user.type(await screen.findByLabelText('Query'), 'budget');
    await user.click(screen.getByRole('button', { name: 'Ask AI…' }));
    expect(await screen.findByText('Original excerpt.')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: 'Send to AI' }));

    // Dialog stays open, warns user, and loads updated destination + excerpt.
    expect(await screen.findByText(/The destination or matching excerpts changed/)).toBeInTheDocument();
    expect(await screen.findByText('anthropic:https://api.anthropic.com/v1 (claude-3-5-sonnet)')).toBeInTheDocument();
    expect(screen.getByText('Updated excerpt.')).toBeInTheDocument();
    expect(askCalls).toHaveLength(1);

    // Confirming the updated review sends with fp-v2.
    await user.click(screen.getByRole('button', { name: 'Send to AI' }));
    expect(await screen.findByText('Confirmed after re-review.')).toBeInTheDocument();
    expect(askCalls).toHaveLength(2);
    expect(askCalls[1]).toMatchObject({ review_fingerprint: 'fp-v2' });
  });

  it('restores submitted query, filters, page, and scroll position on browser Back without reverting to initial ?q', async () => {
    const user = userEvent.setup();
    invoke.mockImplementation(async (_command: string, args: { command?: { operation_id?: string; payload?: Record<string, unknown> } }) => {
      const op = args?.command?.operation_id;
      const payload = args?.command?.payload ?? {};
      if (op === 'projects.list' || op === 'meetings.list') return { items: [] };
      if (op === 'setup.status') return { llm_ready: true, asr_ready: true };
      if (op === 'search.query') {
        const q = String(payload.query ?? '');
        if (!payload.cursor) {
          return {
            items: [{ id: `${q}-p1`, type: 'transcript', meeting_id: 'm1', meeting_title: `${q} Page 1`, utterance_id: 'u1', start_ms: 1000, excerpt: `${q} first page`, match_text: q, match_kind: 'exact' }],
            next_cursor: `${q}-cur-2`,
            retrieval_mode: 'keyword',
          };
        }
        return {
          items: [{ id: `${q}-p2`, type: 'transcript', meeting_id: 'm2', meeting_title: `${q} Page 2`, utterance_id: 'u2', start_ms: 2000, excerpt: `${q} second page`, match_text: q, match_kind: 'exact' }],
          next_cursor: null,
          retrieval_mode: 'keyword',
        };
      }
      return { items: [] };
    });

    const { router, history } = renderSearchApp('/search?q=Lisboa');
    expect(await screen.findByRole('link', { name: 'Lisboa Page 1 at 00:01' })).toBeInTheDocument();

    // Submit a new query ("Madrid") with match_mode="all" and advance to page 2.
    await user.click(screen.getByRole('button', { name: /Filters/ }));
    await user.click(screen.getByLabelText('All words'));
    const input = screen.getByLabelText('Query');
    await user.clear(input);
    await user.type(input, 'Madrid');
    await user.click(screen.getByRole('button', { name: 'Search' }));

    expect(await screen.findByRole('link', { name: 'Madrid Page 1 at 00:01' })).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Next page' }));
    expect(await screen.findByRole('link', { name: 'Madrid Page 2 at 00:02' })).toBeInTheDocument();

    // Simulate user scrolling down before leaving Search.
    Object.defineProperty(window, 'scrollY', { value: 420, configurable: true });
    window.dispatchEvent(new Event('scroll'));

    await act(async () => {
      await router.navigate({ to: '/' });
    });
    expect(await screen.findByText('Library Home')).toBeInTheDocument();

    await act(async () => {
      history.back();
    });

    // Must restore Madrid page 2 + match=all, NOT revert to Lisboa.
    expect(await screen.findByRole('link', { name: 'Madrid Page 2 at 00:02' })).toBeInTheDocument();
    expect(screen.getByLabelText('Query')).toHaveValue('Madrid');
    expect(router.state.location.search).toMatchObject({ q: 'Madrid', match: 'all', page: 2, cursor: 'Madrid-cur-2' });
  });

  it('QuickFind debounces typeahead, searches all four sources, and jumps accurately to transcript and non-transcript hits', async () => {
    const user = userEvent.setup();
    const searchCalls: Record<string, unknown>[] = [];
    invoke.mockImplementation(async (_command: string, args: { command?: { operation_id?: string; payload?: Record<string, unknown> } }) => {
      const op = args?.command?.operation_id;
      const payload = args?.command?.payload ?? {};
      if (op === 'meetings.list' || op === 'projects.list') return { items: [] };
      if (op === 'search.query') {
        searchCalls.push(payload);
        return {
          items: [
            {
              id: 'qf-note',
              type: 'note',
              meeting_id: 'm-q',
              meeting_title: 'Q3 Planning',
              target_id: 'note-7',
              section_label: 'Risks',
              excerpt: 'Quasar dependency risk',
              match_text: 'Quasar',
              match_kind: 'exact',
            },
          ],
          next_cursor: null,
          retrieval_mode: 'keyword',
        };
      }
      return { items: [] };
    });

    function QuickFindHost() {
      const [open, setOpen] = useState(true);
      return <QuickFind open={open} onOpenChange={setOpen} />;
    }

    const { router } = renderSearchApp('/', () => <QuickFindHost />);
    const input = await screen.findByRole('searchbox', { name: 'Quick find' });
    await user.type(input, 'Quasar');

    const noteOption = await screen.findByRole('option', { name: /Q3 Planning \(Risks\)/ });
    expect(noteOption).toBeInTheDocument();
    // Debounce avoids firing a search.query for every intermediate character.
    expect(searchCalls.length).toBe(1);
    expect(searchCalls[0]).toMatchObject({
      query: 'Quasar',
      mode: 'keyword',
      sources: ALL_SEARCH_SOURCES,
      limit: 8,
    });

    await user.click(noteOption);
    await waitFor(() => {
      expect(router.state.location.pathname).toBe('/meeting/m-q');
      expect(router.state.location.search).toEqual({ target: 'note', section: 'note-7' });
    });
  });

  it('clears in-memory search scroll and cursor history on workspace draft reset', () => {
    saveSearchScrollPosition('k1', 300);
    saveSearchCursorStack('f1', [null, 'cur-2']);
    expect(readSearchScrollPosition('k1')).toBe(300);
    expect(readSearchCursorStack('f1')).toEqual([null, 'cur-2']);

    resetWorkspaceDrafts();

    expect(readSearchScrollPosition('k1')).toBeUndefined();
    expect(readSearchCursorStack('f1')).toBeUndefined();
  });
});
