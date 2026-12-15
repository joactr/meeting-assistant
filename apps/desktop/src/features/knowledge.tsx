import { useEffect, useMemo, useRef, useState, type KeyboardEvent } from 'react';
import { useMutation, useQueryClient } from '@tanstack/react-query';
import { ApplicationError, request } from '../lib/bridge';
import { useResource } from '../lib/queries';
import { useAllMeetings } from '../lib/paged-query';
import { array, clock, humanize, id, item, items, label, text, type Payload, type RecordData } from '../lib/data';
import { Bookmark } from 'lucide-react';
import { FilterDisclosure, MeetingPicker, Segmented } from '../components/controls';
import { AsyncView, Badge, buttonClass, CommandForm, Details, EditResource, Empty, ErrorNotice, FieldInput, Modal, Notice, PageHeader, Panel, Toolbar } from '../components/ui';
import { Link, useNavigate } from '@tanstack/react-router';
import { useInterface } from '../lib/ui-store';
import {
  ALL_SEARCH_SOURCES,
  SEARCH_MATCH_MODE_LABELS,
  SEARCH_SOURCE_LABELS,
  buildAskPreviewPayload,
  buildAskQueryPayload,
  buildResultMeetingSearch,
  buildSearchQueryPayload,
  buildSearchRouteState,
  extractHighlightTerms,
  isSemanticInterval,
  normalizeSources,
  readSearchCursorStack,
  readSearchScrollPosition,
  resultHeadingLabel,
  sameSources,
  saveSearchCursorStack,
  saveSearchScrollPosition,
  searchPositionKey,
  sourceDisplayLabel,
  type SearchMatchMode,
  type SearchRetrievalMode,
  type SearchRouteState,
  type SearchSource,
} from '../lib/search-state';
import { ActionRow, Citation, CitedResult } from './outcomes';
import { NeedsLlm } from './providers';
import { VirtualList } from '../components/virtual-list';
import styles from './workspace.module.css';

const PRIORITIES = ['low', 'normal', 'high', 'urgent'];
const DEFAULT_FOLLOWUP_FILTERS: Payload = { status: 'open', priority: '', assignee: '', meeting_id: '', project_id: '', from_date: '', to_date: '' };

export function FollowupsPage() {
  const [filters, setFilters] = useState<Payload>(DEFAULT_FOLLOWUP_FILTERS);
  const [cursor, setCursor] = useState<string | null>(null);
  const [previous, setPrevious] = useState<(string | null)[]>([]);
  const query = useResource('followups.list', { ...Object.fromEntries(Object.entries(filters).filter(([, value]) => value !== '')), limit: 50, ...(cursor ? { cursor } : {}) });
  const projects = useResource('projects.list');
  const meetings = useAllMeetings();
  const titles = new Map(meetings.rows.map((meeting) => [id(meeting), label(meeting)]));
  const change = (key: string, value: Payload[string]): void => { setFilters((current) => ({ ...current, [key]: value })); setCursor(null); setPrevious([]); };
  const clearFilters = (): void => { setFilters(DEFAULT_FOLLOWUP_FILTERS); setCursor(null); setPrevious([]); };
  const hasNonDefaultFilters = Object.entries(DEFAULT_FOLLOWUP_FILTERS).some(([key, value]) => filters[key] !== value);
  const extra = ['priority', 'meeting_id', 'from_date', 'to_date'].filter((key) => filters[key] !== '').length;
  const page = previous.length + 1;
  return <><PageHeader title="Follow-ups" /><Panel>
    <FilterDisclosure title="More filters" count={extra} bar={<>
      <Segmented legend="Status" value={text(filters.status)} onChange={(value) => change('status', value)} options={[{ value: 'open', label: 'Open' }, { value: 'in_progress', label: 'In progress' }, { value: 'done', label: 'Done' }, { value: 'dismissed', label: 'Dismissed' }, { value: '', label: 'All' }]} />
      <FieldInput field={{ name: 'project', label: 'Project', type: 'select', options: [{ value: '', label: 'All projects' }, ...items(projects.data).filter((project) => !project.archived_at).map((project) => ({ value: id(project), label: label(project) }))] }} value={filters.project_id ?? ''} onChange={(value) => change('project_id', value)} />
      <FieldInput field={{ name: 'assignee', label: 'Assignee' }} value={filters.assignee ?? ''} onChange={(value) => change('assignee', value)} />
    </>}>
      <FieldInput field={{ name: 'priority', label: 'Priority', type: 'select', options: ['', ...PRIORITIES].map((value) => ({ value, label: humanize(value) || 'Any priority' })) }} value={filters.priority ?? ''} onChange={(value) => change('priority', value)} />
      <MeetingPicker title="Meeting" values={filters.meeting_id ? [text(filters.meeting_id)] : []} onChange={(values) => change('meeting_id', values[0] ?? '')} />
      <FieldInput field={{ name: 'from', label: 'From date', type: 'date' }} value={filters.from_date ?? ''} onChange={(value) => change('from_date', value)} />
      <FieldInput field={{ name: 'to', label: 'Through date', type: 'date' }} value={filters.to_date ?? ''} onChange={(value) => change('to_date', value)} />
    </FilterDisclosure>
    {meetings.isError && <ErrorNotice error={meetings.error} retry={meetings.retry} />}
    <AsyncView query={query}>{(data) => items(data).length === 0 ? <Empty title="No follow-ups match these filters">{hasNonDefaultFilters && <button type="button" onClick={clearFilters}>Clear filters</button>}</Empty> : <>
      <VirtualList rows={items(data)} label="Follow-up results" estimate={76} render={(row) => {
        const meetingTitle = text(row.meeting_title) || titles.get(text(row.meeting_id)) || '';
        return row.kind === 'moment' || row.entity_type === 'important_moment' ? <ImportantFollowup row={row} titles={titles} /> : <ActionRow row={row} meetingTitle={meetingTitle} />;
      }} />
      {(previous.length > 0 || Boolean(data.next_cursor)) && <Toolbar><small>Page {page}</small><button disabled={!previous.length} onClick={() => { setCursor(previous[previous.length - 1] ?? null); setPrevious((current) => current.slice(0, -1)); }}>Previous page</button><button disabled={!data.next_cursor} onClick={() => { setPrevious((current) => [...current, cursor]); setCursor(text(data.next_cursor)); }}>Next page</button></Toolbar>}
    </>}</AsyncView>
  </Panel></>;
}

function ImportantFollowup({ row, titles }: { row: RecordData; titles: Map<string, string> }) {
  const meetingId = text(row.meeting_id);
  const meetingTitle = text(row.meeting_title) || titles.get(meetingId) || '';
  return <article className={styles.taskRow}>
    <Bookmark size={18} aria-hidden="true" className={styles.taskMark} />
    <div className={styles.taskBody}>
      <strong>{text(row.note || row.quote_snapshot || row.source_quote || row.quote)}</strong>
      <div className={styles.taskMeta}><Badge>Important moment</Badge><span>{text(row.assignee, 'Unassigned')}</span><span>{humanize(text(row.priority, 'normal'))}</span><span>{humanize(text(row.status, 'open'))}</span>{meetingId && meetingTitle && <Link to="/meeting/$meetingId" params={{ meetingId }}>{meetingTitle}</Link>}<Citation source={row} /></div>
    </div>
    <EditResource operation="moments.update" row={row} label="Update follow-up" fields={[{ name: 'note', label: 'Note', type: 'textarea' }, { name: 'status', label: 'Status', type: 'select', options: ['open', 'done', 'dismissed'].map((value) => ({ value, label: humanize(value) })) }, { name: 'assignee', label: 'Assignee' }, { name: 'priority', label: 'Priority', type: 'select', options: PRIORITIES.map((value) => ({ value, label: humanize(value) })) }]} />
  </article>;
}

const escapeExpression = (value: string): string => value.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');

/** Trims an excerpt around its first match so long passages show the relevant sentence, not a wall of text. */
function excerpt(source: string, terms: string[], limit = 320): string {
  if (source.length <= limit) return source;
  const hit = terms.length ? source.search(new RegExp(terms.map(escapeExpression).join('|'), 'i')) : -1;
  const start = Math.max(0, (hit < 0 ? 0 : hit) - 110);
  const end = Math.min(source.length, start + limit);
  return `${start > 0 ? '… ' : ''}${source.slice(start, end).trim()}${end < source.length ? ' …' : ''}`;
}

function Highlight({ value, terms }: { value: string; terms: string[] }) {
  if (!terms.length) return <>{value}</>;
  const parts = value.split(new RegExp(`(${terms.map(escapeExpression).join('|')})`, 'i'));
  return <>{parts.map((part, index) => index % 2 === 1 ? <mark key={index}>{part}</mark> : part)}</>;
}

/** The title links to the exact transcript utterance, semantic interval, or note/action/minutes target. */
function SearchResult({ row, fallbackTerms, onNavigate }: { row: RecordData; fallbackTerms: string[]; onNavigate?: () => void }) {
  const select = useInterface((state) => state.selectUtterance);
  const target = buildResultMeetingSearch(row);
  const semanticInterval = isSemanticInterval(row);
  const highlightTerms = semanticInterval ? [] : (target.highlight ? [target.highlight] : fallbackTerms);
  const heading = resultHeadingLabel(row);
  const sourceBadge = sourceDisplayLabel(target.sourceType);
  const handleClick = (): void => {
    onNavigate?.();
    if (target.sourceType === 'transcript' && target.meetingId && target.utteranceId) {
      select({ meetingId: target.meetingId, utteranceId: target.utteranceId });
    }
  };
  return <article className={styles.searchResult}>
    <div className={styles.searchResultHeader}>
      <h3>{target.search ? <Link to="/meeting/$meetingId" params={{ meetingId: target.meetingId }} search={target.search} onClick={handleClick}>{heading}</Link> : heading}</h3>
      {target.sourceType !== 'transcript' && <Badge>{sourceBadge}</Badge>}
      {semanticInterval && <Badge>Approximate passage</Badge>}
    </div>
    <p><Highlight value={excerpt(text(row.excerpt ?? row.text), highlightTerms)} terms={highlightTerms} /></p>
    {target.search ? (row.stale === true || row.stale === 1) && <Badge tone="warning">Out of date</Badge> : <Citation source={row} />}
  </article>;
}

export function SearchPage({ routeSearch }: { routeSearch: SearchRouteState }) {
  const routeKey = searchPositionKey(routeSearch);
  return <SearchForm key={routeKey} routeKey={routeKey} submitted={routeSearch} />;
}

function SearchForm({ submitted, routeKey }: { submitted: SearchRouteState; routeKey: string }) {
  const navigate = useNavigate();
  const [queryText, setQueryText] = useState(submitted.q ?? '');
  const [mode, setMode] = useState<SearchRetrievalMode>(submitted.mode ?? 'keyword');
  const [matchMode, setMatchMode] = useState<SearchMatchMode>(submitted.match ?? 'any');
  const [sources, setSources] = useState(() => normalizeSources(submitted.sources));
  const [projectId, setProjectId] = useState(submitted.project ?? '');
  const [meetingIds, setMeetingIds] = useState(submitted.meetings ?? []);
  const [fromDate, setFromDate] = useState(submitted.from ?? '');
  const [toDate, setToDate] = useState(submitted.to ?? '');
  // Only submitted filters belong to a cursor. Editing the form cannot change the current page.
  const [currentQuery] = useState(() => submitted.q ? buildSearchQueryPayload({
    query: submitted.q, mode, matchMode, sources, projectId, meetingIds, fromDate, toDate, cursor: submitted.cursor,
  }) : null);
  const [ask, setAsk] = useState(false);
  const [askReviewOpen, setAskReviewOpen] = useState(false);
  const [askReviewInput, setAskReviewInput] = useState<{
    query: string;
    mode: SearchRetrievalMode;
    projectId: string;
    meetingIds: string[];
    fromDate: string;
    toDate: string;
  } | null>(null);
  const previous = readSearchCursorStack(routeKey) ?? [];
  const cursor = submitted.cursor ?? null;
  const queryInput = useRef<HTMLInputElement>(null);
  const client = useQueryClient();
  const projects = useResource('projects.list');
  const allMeetings = useAllMeetings();
  const results = useResource('search.query', currentQuery ?? {}, !!currentQuery && !ask);
  const askPreviewRequest = useMutation({ mutationFn: (payload: Payload) => request('ask.preview', payload), retry: false });
  const askRequest = useMutation({
    mutationFn: (payload: Payload) => request('ask.query', payload),
    retry: false,
    onSuccess: () => {
      void client.invalidateQueries({ queryKey: ['engine', 'consents.list'] });
    },
  });
  const fallbackTerms = useMemo(
    () => extractHighlightTerms(text(currentQuery?.query), (currentQuery?.match_mode as SearchMatchMode | undefined) ?? matchMode),
    [currentQuery?.query, currentQuery?.match_mode, matchMode],
  );
  const sourcesNonDefault = !sameSources(sources, ALL_SEARCH_SOURCES);
  const activeFilters = [mode !== 'keyword', matchMode !== 'any', sourcesNonDefault, projectId, meetingIds.length, fromDate, toDate].filter(Boolean).length;
  const page = submitted.page ?? 1;

  useEffect(() => {
    if (!currentQuery || ask || !results.isSuccess) return;
    const remember = (): void => saveSearchScrollPosition(routeKey, window.scrollY);
    const savedY = readSearchScrollPosition(routeKey);
    const frame = window.requestAnimationFrame(() => {
      if (savedY) window.scrollTo(0, savedY);
      window.addEventListener('scroll', remember, { passive: true });
    });
    return () => {
      window.cancelAnimationFrame(frame);
      window.removeEventListener('scroll', remember);
    };
  }, [routeKey, currentQuery, ask, results.isSuccess]);

  useEffect(() => {
    const focusSearch = (): void => {
      queryInput.current?.focus();
      queryInput.current?.select();
    };
    window.addEventListener('search-focus', focusSearch);
    return () => window.removeEventListener('search-focus', focusSearch);
  }, []);

  const changeProject = (nextProjectId: string): void => {
    setProjectId(nextProjectId);
    if (!nextProjectId) return;
    const allowed = new Set(allMeetings.rows.filter((meeting) => text(meeting.project_id) === nextProjectId).map((meeting) => id(meeting)));
    setMeetingIds((current) => current.filter((meetingId) => allowed.has(meetingId)));
  };

  const toggleSource = (source: SearchSource): void => {
    setSources((current) => {
      if (current.includes(source)) {
        if (current.length === 1) return current;
        return current.filter((entry) => entry !== source);
      }
      return ALL_SEARCH_SOURCES.filter((entry) => entry === source || current.includes(entry));
    });
  };

  const commitRouteSearch = (nextState: SearchRouteState, cursorStack: (string | null)[]): void => {
    saveSearchCursorStack(searchPositionKey(nextState), cursorStack);
    void navigate({ to: '/search', search: nextState as Record<string, unknown> });
  };

  const openAskReview = (): void => {
    const trimmed = queryText.trim();
    if (!trimmed) return;
    const snapshot = {
      query: trimmed,
      mode,
      projectId,
      meetingIds: [...meetingIds],
      fromDate,
      toDate,
    };
    setAskReviewInput(snapshot);
    setAskReviewOpen(true);
    askRequest.reset();
    askPreviewRequest.mutate(buildAskPreviewPayload(snapshot));
  };

  const refreshAskReview = (): void => {
    if (!askReviewInput) return;
    askRequest.reset();
    askPreviewRequest.mutate(buildAskPreviewPayload(askReviewInput));
  };

  const confirmAskSend = (): void => {
    if (!askReviewInput || !askPreviewRequest.data) return;
    const reviewFingerprint = text(askPreviewRequest.data.review_fingerprint);
    const excerpts = array(askPreviewRequest.data.excerpts);
    if (!reviewFingerprint || excerpts.length === 0) return;
    const askPayload = buildAskQueryPayload({
      ...askReviewInput,
      historicalConsent: true,
      idempotencyKey: crypto.randomUUID(),
      reviewFingerprint,
    });
    askRequest.mutate(askPayload, {
      onSuccess: () => {
        setAskReviewOpen(false);
        setAsk(true);
      },
      onError: (error) => {
        if (error instanceof ApplicationError && error.code === 'ask_review_changed') {
          askPreviewRequest.mutate(buildAskPreviewPayload(askReviewInput));
        }
      },
    });
  };

  const submitLocalSearch = (): void => {
    const trimmed = queryText.trim();
    if (!trimmed) return;
    const nextRouteState = buildSearchRouteState({
      query: trimmed,
      mode,
      matchMode,
      sources,
      projectId,
      meetingIds,
      fromDate,
      toDate,
      page: 1,
      cursor: null,
    });
    setAsk(false);
    commitRouteSearch(nextRouteState, []);
  };

  const goToPage = (nextCursor: string | null, nextPrevious: (string | null)[]): void => {
    const nextRouteState = { ...submitted, page: nextPrevious.length ? nextPrevious.length + 1 : undefined, cursor: nextCursor ?? undefined };
    commitRouteSearch(nextRouteState, nextPrevious);
  };

  return <>
    <PageHeader title="Search & Ask" />
    <Panel>
    <form id="meeting-search" onSubmit={(event) => { event.preventDefault(); submitLocalSearch(); }}>
      <label className={styles.searchInput}>Query<input ref={queryInput} name="query" value={queryText} onChange={(event) => setQueryText(event.target.value)} placeholder="A phrase, decision, or question…" required autoFocus /></label>
    </form>
    {/* Outside the form: portal dialogs bubble React submit events to their ancestor form. */}
    <AskReviewDialog
      open={askReviewOpen}
      onOpenChange={(open) => {
        if (askRequest.isPending) return;
        setAskReviewOpen(open);
        if (!open) {
          askPreviewRequest.reset();
        }
      }}
      question={askReviewInput?.query ?? ''}
      preview={askPreviewRequest}
      send={askRequest}
      onConfirm={confirmAskSend}
      onRefresh={refreshAskReview}
    />
      <FilterDisclosure title="Filters" count={activeFilters} bar={<>
        <button type="submit" form="meeting-search" className={buttonClass.primary} disabled={!queryText.trim()}>Search</button>
        <NeedsLlm><button type="button" disabled={!queryText.trim() || askRequest.isPending} onClick={openAskReview}>{askRequest.isPending ? 'Asking…' : 'Ask AI…'}</button></NeedsLlm>
      </>}>
        <FieldInput field={{ name: 'mode', label: 'Match by', type: 'select', options: [{ value: 'keyword', label: 'Exact words' }, { value: 'semantic', label: 'Meaning' }, { value: 'hybrid', label: 'Both' }] }} value={mode} onChange={(value) => setMode(text(value) as SearchRetrievalMode)} />
        <Segmented legend="Word matching" value={matchMode} onChange={(value) => setMatchMode(value as SearchMatchMode)} options={(['any', 'all', 'phrase'] as const).map((value) => ({ value, label: SEARCH_MATCH_MODE_LABELS[value] }))} />
        <fieldset className={styles.searchSources}>
          <legend>Sources</legend>
          {ALL_SEARCH_SOURCES.map((source) => (
            <label key={source} className={styles.check}>
              <input
                type="checkbox"
                checked={mode === 'keyword' ? sources.includes(source) : source === 'transcript'}
                disabled={mode !== 'keyword' || (sources.includes(source) && sources.length === 1)}
                onChange={() => toggleSource(source)}
              />
              {SEARCH_SOURCE_LABELS[source]}
            </label>
          ))}
        </fieldset>
        <FieldInput field={{ name: 'project', label: 'Project', type: 'select', options: [{ value: '', label: 'All projects' }, ...items(projects.data).filter((project) => !project.archived_at).map((project) => ({ value: id(project), label: label(project) }))] }} value={projectId} onChange={(value) => changeProject(text(value))} />
        <MeetingPicker title="Meetings" multiple values={meetingIds} onChange={setMeetingIds} projectId={projectId} placeholder="All meetings" />
        <FieldInput field={{ name: 'from', label: 'From date', type: 'date' }} value={fromDate} onChange={(value) => setFromDate(text(value))} />
        <FieldInput field={{ name: 'to', label: 'Through date', type: 'date' }} value={toDate} onChange={(value) => setToDate(text(value))} />
        <SemanticIndex meetingIds={meetingIds} />
      </FilterDisclosure>
    </Panel>
    {!currentQuery && !ask && <Empty title="Search across your meetings" />}
    {currentQuery && !ask && <Panel title="Results"><AsyncView query={results}>{(data) => {
      const submittedMode = text(currentQuery.mode, 'keyword');
      return <>
      {data.retrieval_mode === 'keyword' && submittedMode !== 'keyword' && !data.fallback_reason && <Notice>Showing exact matches because meaning search is unavailable.</Notice>}
      {submittedMode !== 'keyword' && <Notice>Meaning search and Ask use transcript passages only.</Notice>}
      {(Boolean(data.destination) || Boolean(data.fallback_reason ?? data.warning)) && <Toolbar>{Boolean(data.destination) && <Badge>Sent to: {text(data.destination)}</Badge>}{Boolean(data.fallback_reason ?? data.warning) && <Notice>{text(data.fallback_reason ?? data.warning)}</Notice>}</Toolbar>}
      {items(data).length === 0 ? <Empty title="No matches" /> : <>
        <small>Page {page} ({items(data).length} shown{data.next_cursor ? ', more available' : ''})</small>
        <VirtualList label="Search results" rows={items(data)} estimate={130} render={(row) => <SearchResult row={row} fallbackTerms={fallbackTerms} onNavigate={() => saveSearchScrollPosition(routeKey, window.scrollY)} />} />
      </>}
      {(previous.length > 0 || Boolean(data.next_cursor)) && <Toolbar>
        <small>Page {page}</small>
        <button disabled={!previous.length} onClick={() => goToPage(previous[previous.length - 1] ?? null, previous.slice(0, -1))}>Previous page</button>
        <button disabled={!data.next_cursor} onClick={() => goToPage(text(data.next_cursor), [...previous, cursor])}>Next page</button>
      </Toolbar>}
      </>;
    }}</AsyncView></Panel>}
    {ask && <Panel title="Answer">{askRequest.isPending && <Notice>Asking…</Notice>}{askRequest.error && <ErrorNotice error={askRequest.error} retry={openAskReview} />}{askRequest.data && <AskAnswer answer={askRequest.data} />}</Panel>}
  </>;
}

interface QuickFindEntry {
  key: string;
  group: 'Meetings' | 'Projects' | 'Passages';
  title: string;
  detail?: string;
  select: () => void;
}

const QUICK_FIND_DEBOUNCE_MS = 180;

export function QuickFind({ open, onOpenChange }: { open: boolean; onOpenChange: (open: boolean) => void }) {
  const navigate = useNavigate();
  const selectUtterance = useInterface((state) => state.selectUtterance);
  const [query, setQuery] = useState('');
  const [debouncedQuery, setDebouncedQuery] = useState('');
  const [active, setActive] = useState(0);
  const input = useRef<HTMLInputElement>(null);
  const trimmed = query.trim();
  const debouncedTrimmed = debouncedQuery.trim();
  const needle = trimmed.toLowerCase();
  const meetings = useAllMeetings({}, open);
  const projects = useResource('projects.list', {}, open);
  const passages = useResource(
    'search.query',
    { query: debouncedTrimmed, mode: 'keyword', match_mode: 'any', sources: ALL_SEARCH_SOURCES, limit: 8 },
    open && debouncedTrimmed.length >= 2,
  );

  useEffect(() => {
    if (!open || trimmed.length < 2) {
      setDebouncedQuery('');
      return;
    }
    const timer = window.setTimeout(() => setDebouncedQuery(trimmed), QUICK_FIND_DEBOUNCE_MS);
    return () => window.clearTimeout(timer);
  }, [open, trimmed]);

  useEffect(() => {
    if (!open) return;
    setActive(0);
    const frame = window.requestAnimationFrame(() => {
      input.current?.focus();
      input.current?.select();
    });
    return () => window.cancelAnimationFrame(frame);
  }, [open]);

  const entries = useMemo<QuickFindEntry[]>(() => {
    const matchedMeetings: QuickFindEntry[] = meetings.rows
      .filter((meeting) => !needle || label(meeting).toLowerCase().includes(needle))
      .slice(0, 6)
      .map((meeting) => {
        const meetingId = id(meeting);
        return {
          key: `meeting:${meetingId}`,
          group: 'Meetings',
          title: label(meeting),
          detail: text(meeting.project_name) || undefined,
          select: () => {
            onOpenChange(false);
            void navigate({ to: '/meeting/$meetingId', params: { meetingId }, search: {} });
          },
        };
      });
    const matchedProjects: QuickFindEntry[] = items(projects.data)
      .filter((project) => !project.archived_at && (!needle || label(project).toLowerCase().includes(needle)))
      .slice(0, 5)
      .map((project) => {
        const projectId = id(project);
        return {
          key: `project:${projectId}`,
          group: 'Projects',
          title: label(project),
          select: () => {
            onOpenChange(false);
            void navigate({ to: '/projects', search: { projectId } });
          },
        };
      });
    const matchedPassages: QuickFindEntry[] = debouncedTrimmed.length >= 2
      ? items(passages.data).slice(0, 6).map((row) => {
        const target = buildResultMeetingSearch(row);
        const highlightTerms = target.highlight
          ? [target.highlight]
          : extractHighlightTerms(debouncedTrimmed, 'any');
        return {
          key: `passage:${target.sourceType}:${id(row) || target.utteranceId || target.targetId}`,
          group: 'Passages',
          title: resultHeadingLabel(row),
          detail: excerpt(text(row.excerpt ?? row.text), highlightTerms, 140),
          select: () => {
            onOpenChange(false);
            if (target.meetingId && target.search) {
              if (target.sourceType === 'transcript' && target.utteranceId) {
                selectUtterance({ meetingId: target.meetingId, utteranceId: target.utteranceId });
              }
              void navigate({ to: '/meeting/$meetingId', params: { meetingId: target.meetingId }, search: target.search });
            }
          },
        };
      })
      : [];
    return [...matchedMeetings, ...matchedProjects, ...matchedPassages];
  }, [meetings.rows, projects.data, passages.data, needle, debouncedTrimmed, navigate, onOpenChange, selectUtterance]);

  useEffect(() => {
    setActive(0);
  }, [query]);

  const openFullSearch = (): void => {
    onOpenChange(false);
    void navigate({ to: '/search', search: trimmed ? { q: trimmed } : {} });
  };

  const onKeyDown = (event: KeyboardEvent<HTMLInputElement>): void => {
    if (event.key === 'ArrowDown') {
      event.preventDefault();
      setActive((current) => (entries.length ? Math.min(current + 1, entries.length - 1) : 0));
    } else if (event.key === 'ArrowUp') {
      event.preventDefault();
      setActive((current) => Math.max(current - 1, 0));
    } else if (event.key === 'Enter') {
      event.preventDefault();
      if (entries[active]) entries[active].select();
      else if (trimmed) openFullSearch();
    }
  };

  const groups = (['Meetings', 'Projects', 'Passages'] as const)
    .map((name) => ({ name, items: entries.map((entry, index) => ({ entry, index })).filter(({ entry }) => entry.group === name) }))
    .filter((group) => group.items.length > 0);

  return <Modal open={open} onOpenChange={onOpenChange} title="Quick find">
    <div className={styles.quickFind}>
      <input
        ref={input}
        type="search"
        aria-label="Quick find"
        placeholder="Find a meeting, project, or passage…"
        value={query}
        onChange={(event) => setQuery(event.target.value)}
        onKeyDown={onKeyDown}
      />
      {groups.length === 0 ? (
        <Empty title={trimmed ? 'No matches' : 'No meetings or projects yet'} />
      ) : (
        <div className={styles.quickFindResults} role="listbox" aria-label="Quick find results">
          {groups.map((group) => (
            <section key={group.name} className={styles.quickFindGroup}>
              <h3>{group.name}</h3>
              {group.items.map(({ entry, index }) => (
                <button
                  key={entry.key}
                  type="button"
                  role="option"
                  aria-selected={index === active}
                  className={`${styles.quickFindItem} ${index === active ? styles.quickFindActive : ''}`}
                  onMouseEnter={() => setActive(index)}
                  onClick={entry.select}
                >
                  <strong>{entry.title}</strong>
                  {entry.detail && <span>{entry.detail}</span>}
                </button>
              ))}
            </section>
          ))}
        </div>
      )}
      <Toolbar>
        <button type="button" onClick={openFullSearch}>{trimmed ? `Search all results for "${trimmed}"` : 'Open full search'}</button>
      </Toolbar>
    </div>
  </Modal>;
}

function SemanticIndex({ meetingIds }: { meetingIds: string[] }) {
  return <Modal trigger={<button type="button">Rebuild search index…</button>} title="Rebuild search index">
    <Notice>{meetingIds.length ? `${meetingIds.length} selected meeting${meetingIds.length === 1 ? '' : 's'}` : 'All meetings'}</Notice>
    <CommandForm operation="search.reindex" fixed={{ ...(meetingIds.length ? { meeting_ids: meetingIds } : {}), idempotency_key: crypto.randomUUID() }} fields={[]} submit="Rebuild" confirm="I reviewed the scope and provider cost." />
  </Modal>;
}

function AskAnswer({ answer }: { answer: RecordData }) {
  const result: RecordData = { ...item(answer), citations: answer.citations ?? [] };
  const insufficient = result.insufficient_evidence === true || result.insufficient_evidence === 1;
  return <>
    <Toolbar>
      {Boolean(result.destination) && <Badge>Sent to: {text(result.destination)}</Badge>}
      {insufficient && <Badge tone="warning">Not enough information in the transcript</Badge>}
    </Toolbar>
    <CitedResult result={result} />
    {array(result.citations).length === 0 && !insufficient && <Notice>This answer has no sources. Check it against the transcript.</Notice>}
    <Details value={answer} title="Details" />
  </>;
}

function AskReviewDialog({
  open,
  onOpenChange,
  question,
  preview,
  send,
  onConfirm,
  onRefresh,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  question: string;
  preview: {
    isPending: boolean;
    error: unknown;
    data: RecordData | undefined;
  };
  send: {
    isPending: boolean;
    error: unknown;
  };
  onConfirm: () => void;
  onRefresh: () => void;
}) {
  const data = preview.data;
  const excerpts = array(data?.excerpts);
  const fallbacks = array(data?.fallbacks);
  const destination = text(data?.destination);
  const model = text(data?.model);
  const execution = text(data?.execution);
  const isLocal = execution === 'local';
  const displayQuestion = text(data?.query) || question;
  const reviewChanged = send.error instanceof ApplicationError && send.error.code === 'ask_review_changed';
  const canSend = !preview.isPending && !preview.error && Boolean(destination) && excerpts.length > 0 && Boolean(text(data?.review_fingerprint)) && !send.isPending;

  return <Modal open={open} onOpenChange={onOpenChange} title="Review before sending">
    {displayQuestion && (
      <div className={styles.aiRow}>
        <div>
          <strong>Question</strong>
          <span>{displayQuestion}</span>
        </div>
      </div>
    )}
    {preview.isPending && <Notice>Loading matching excerpts…</Notice>}
    {Boolean(preview.error) && <ErrorNotice error={preview.error} retry={onRefresh} />}
    {reviewChanged && <Notice danger>The destination or matching excerpts changed. Check the updated list below before sending.</Notice>}
    {Boolean(send.error) && !reviewChanged && <ErrorNotice error={send.error} />}
    {data && !preview.isPending && <>
      <div className={styles.aiRow}>
        <div>
          <strong>Destination</strong>
          <span>{destination || 'No destination available'}{model ? ` (${model})` : ''}</span>
          {fallbacks.length > 0 && <span>If unavailable, try: {fallbacks.map((fb) => `${text(fb.destination)}${text(fb.model) ? ` (${text(fb.model)})` : ''}`).join(', ')}</span>}
        </div>
        <Badge>{isLocal ? 'Local' : 'External'}</Badge>
      </div>
      {Boolean(data.fallback_reason) && <Notice>{text(data.fallback_reason)}</Notice>}
      {excerpts.length === 0 ? (
        <Empty title="No matching transcript excerpts in this scope" />
      ) : <>
        <small>{excerpts.length} transcript {excerpts.length === 1 ? 'excerpt' : 'excerpts'} selected</small>
        {excerpts.map((entry, index) => (
          <article key={text(entry.source_id) || index} className={styles.searchResult}>
            <div className={styles.searchResultHeader}>
              <h3>{text(entry.meeting_title, 'Meeting')} at {clock(entry.start_ms)}</h3>
            </div>
            <p>{text(entry.text)}</p>
          </article>
        ))}
        {!isLocal && data.consent_granted !== true && <small>Sending saves permission to share excerpts with this provider. You can revoke it in Settings under Privacy &amp; data.</small>}
      </>}
    </>}
    <Toolbar>
      <button type="button" disabled={send.isPending} onClick={() => onOpenChange(false)}>Cancel</button>
      <button type="button" className={buttonClass.primary} disabled={!canSend} onClick={onConfirm}>
        {send.isPending ? 'Sending…' : 'Send to AI'}
      </button>
    </Toolbar>
  </Modal>;
}
