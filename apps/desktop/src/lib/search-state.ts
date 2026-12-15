import type { MeetingLocation } from '../features/meeting-location';
import { onDraftInvalidate } from './drafts';
import { clock, number, text, type Payload, type RecordData } from './data';

export type SearchRetrievalMode = 'keyword' | 'semantic' | 'hybrid';
export type SearchMatchMode = 'any' | 'all' | 'phrase';
export type SearchSource = 'transcript' | 'note' | 'action' | 'minutes';

export const ALL_SEARCH_SOURCES: SearchSource[] = ['transcript', 'note', 'action', 'minutes'];

export const SEARCH_SOURCE_LABELS: Record<SearchSource, string> = {
  transcript: 'Transcript',
  note: 'Notes',
  action: 'Actions',
  minutes: 'Minutes',
};

export const SEARCH_MATCH_MODE_LABELS: Record<SearchMatchMode, string> = {
  any: 'Any word',
  all: 'All words',
  phrase: 'Exact phrase',
};

export interface SearchRouteState {
  q?: string;
  mode?: SearchRetrievalMode;
  match?: SearchMatchMode;
  sources?: SearchSource[];
  project?: string;
  meetings?: string[];
  from?: string;
  to?: string;
  page?: number;
  cursor?: string;
}

const VALID_MODES: Record<SearchRetrievalMode, true> = { keyword: true, semantic: true, hybrid: true };
const VALID_MATCH_MODES: Record<SearchMatchMode, true> = { any: true, all: true, phrase: true };
const VALID_SOURCES: Record<SearchSource, true> = { transcript: true, note: true, action: true, minutes: true };

function parseStringList(value: unknown): string[] {
  if (Array.isArray(value)) {
    return value.filter((entry): entry is string => typeof entry === 'string' && entry.trim().length > 0);
  }
  if (typeof value === 'string' && value.trim()) {
    return value
      .split(',')
      .map((entry) => entry.trim())
      .filter(Boolean);
  }
  return [];
}

export function normalizeSources(value: unknown): SearchSource[] {
  const parsed = parseStringList(value).filter((entry): entry is SearchSource => entry in VALID_SOURCES);
  if (!parsed.length) return [...ALL_SEARCH_SOURCES];
  const unique = Array.from(new Set(parsed));
  return ALL_SEARCH_SOURCES.filter((source) => unique.includes(source));
}

export function sameSources(left: readonly SearchSource[], right: readonly SearchSource[]): boolean {
  return left.length === right.length && left.every((value, index) => value === right[index]);
}

export function validateSearchParams(search: Record<string, unknown>): SearchRouteState {
  const result: SearchRouteState = {};
  if (typeof search.q === 'string' && search.q.trim()) result.q = search.q;
  if (typeof search.mode === 'string' && search.mode in VALID_MODES && search.mode !== 'keyword') {
    result.mode = search.mode as SearchRetrievalMode;
  }
  if (typeof search.match === 'string' && search.match in VALID_MATCH_MODES && search.match !== 'any') {
    result.match = search.match as SearchMatchMode;
  }
  if (search.sources !== undefined) {
    const sources = normalizeSources(search.sources);
    if (!sameSources(sources, ALL_SEARCH_SOURCES)) result.sources = sources;
  }
  if (typeof search.project === 'string' && search.project) result.project = search.project;
  const meetings = parseStringList(search.meetings);
  if (meetings.length) result.meetings = meetings;
  if (typeof search.from === 'string' && search.from) result.from = search.from;
  if (typeof search.to === 'string' && search.to) result.to = search.to;
  const rawPage = typeof search.page === 'number' ? search.page : typeof search.page === 'string' ? Number(search.page) : NaN;
  if (Number.isInteger(rawPage) && rawPage > 1) result.page = rawPage;
  if (typeof search.cursor === 'string' && search.cursor) result.cursor = search.cursor;
  return result;
}

export function buildSearchRouteState(input: {
  query: string;
  mode: SearchRetrievalMode;
  matchMode: SearchMatchMode;
  sources: SearchSource[];
  projectId: string;
  meetingIds: string[];
  fromDate: string;
  toDate: string;
  page?: number;
  cursor?: string | null;
}): SearchRouteState {
  const trimmed = input.query.trim();
  const normalizedSources = normalizeSources(input.sources);
  const next: SearchRouteState = {};
  if (trimmed) next.q = trimmed;
  if (input.mode !== 'keyword') next.mode = input.mode;
  if (input.matchMode !== 'any') next.match = input.matchMode;
  if (!sameSources(normalizedSources, ALL_SEARCH_SOURCES)) next.sources = normalizedSources;
  if (input.projectId) next.project = input.projectId;
  if (input.meetingIds.length) next.meetings = input.meetingIds;
  if (input.fromDate) next.from = input.fromDate;
  if (input.toDate) next.to = input.toDate;
  if (input.page && input.page > 1) next.page = input.page;
  if (input.cursor) next.cursor = input.cursor;
  return next;
}

/** Local search payload: keyword searches selected sources (all four by default); semantic/hybrid stays transcript-only. */
export function buildSearchQueryPayload(input: {
  query: string;
  mode: SearchRetrievalMode;
  matchMode: SearchMatchMode;
  sources: SearchSource[];
  projectId: string;
  meetingIds: string[];
  fromDate: string;
  toDate: string;
  limit?: number;
  cursor?: string | null;
}): Payload {
  const normalizedSources = normalizeSources(input.sources);
  const sources: SearchSource[] = input.mode === 'keyword' ? normalizedSources : ['transcript'];
  return {
    query: input.query,
    mode: input.mode,
    ...(input.mode !== 'keyword' ? { local_only: true } : {}),
    match_mode: input.matchMode,
    sources,
    ...(input.projectId ? { project_id: input.projectId } : {}),
    ...(input.meetingIds.length ? { meeting_ids: input.meetingIds } : {}),
    ...(input.fromDate ? { from_date: input.fromDate } : {}),
    ...(input.toDate ? { to_date: input.toDate } : {}),
    limit: input.limit ?? 50,
    ...(input.cursor ? { cursor: input.cursor } : {}),
  };
}

/** Ask preview payload: strictly transcript-only, matches the exact scope that Ask will send. */
export function buildAskPreviewPayload(input: {
  query: string;
  mode: SearchRetrievalMode;
  projectId: string;
  meetingIds: string[];
  fromDate: string;
  toDate: string;
}): Payload {
  return {
    query: input.query,
    mode: input.mode,
    ...(input.projectId ? { project_id: input.projectId } : {}),
    ...(input.meetingIds.length ? { meeting_ids: input.meetingIds } : {}),
    ...(input.fromDate ? { from_date: input.fromDate } : {}),
    ...(input.toDate ? { to_date: input.toDate } : {}),
  };
}

/** Ask payload: NEVER sends note/action/minutes sources — Ask stays strictly transcript-only. */
export function buildAskQueryPayload(input: {
  query: string;
  mode: SearchRetrievalMode;
  projectId: string;
  meetingIds: string[];
  fromDate: string;
  toDate: string;
  historicalConsent: boolean;
  idempotencyKey: string;
  reviewFingerprint?: string;
}): Payload {
  return {
    query: input.query,
    mode: input.mode,
    ...(input.projectId ? { project_id: input.projectId } : {}),
    ...(input.meetingIds.length ? { meeting_ids: input.meetingIds } : {}),
    ...(input.fromDate ? { from_date: input.fromDate } : {}),
    ...(input.toDate ? { to_date: input.toDate } : {}),
    limit: 50,
    historical_excerpt_consent: input.historicalConsent,
    idempotency_key: input.idempotencyKey,
    ...(input.reviewFingerprint ? { review_fingerprint: input.reviewFingerprint } : {}),
  };
}

/** Parse terms for excerpt/highlight display, keeping quoted phrases intact. */
export function extractHighlightTerms(query: string, matchMode: SearchMatchMode, matchText?: string): string[] {
  const trimmedMatch = (matchText ?? '').trim();
  if (trimmedMatch) return [trimmedMatch];
  const trimmedQuery = query.trim();
  if (!trimmedQuery) return [];
  if (matchMode === 'phrase') return [trimmedQuery.replace(/^"+|"+$/g, '').trim()].filter(Boolean);
  const terms: string[] = [];
  const pattern = /"([^"]+)"|(\S+)/g;
  for (const match of trimmedQuery.matchAll(pattern)) {
    const phrase = match[1]?.trim();
    const word = match[2]?.trim();
    if (phrase) terms.push(phrase);
    else if (word && word.length > 1) terms.push(word);
  }
  return terms;
}

export function resultSourceType(row: RecordData): SearchSource {
  const raw = text(row.type);
  if (raw === 'note' || raw === 'human_note' || row.provenance === 'Human note') return 'note';
  if (raw === 'action') return 'action';
  if (raw === 'minutes') return 'minutes';
  return 'transcript';
}

export function isSemanticInterval(row: RecordData): boolean {
  return resultSourceType(row) === 'transcript' && row.match_kind === 'semantic_interval';
}

export function buildResultMeetingSearch(row: RecordData): {
  meetingId: string;
  sourceType: SearchSource;
  utteranceId: string;
  targetId: string;
  highlight: string;
  search: MeetingLocation | null;
} {
  const meetingId = text(row.meeting_id);
  const sourceType = resultSourceType(row);
  const matchText = text(row.match_text).trim();
  const semanticInterval = isSemanticInterval(row);
  if (sourceType === 'transcript') {
    const utteranceId = text(row.utterance_id ?? row.source_utterance_id ?? row.start_utterance_id ?? row.source_id);
    if (!meetingId || !utteranceId) {
      return { meetingId, sourceType, utteranceId, targetId: '', highlight: '', search: null };
    }
    if (semanticInterval) {
      const startMs = number(row.start_ms, -1);
      const endMs = number(row.end_ms, -1);
      const search: MeetingLocation = endMs > startMs && startMs >= 0
        ? { utterance: utteranceId, intervalStart: startMs, intervalEnd: endMs }
        : { utterance: utteranceId };
      return { meetingId, sourceType, utteranceId, targetId: '', highlight: '', search };
    }
    return {
      meetingId,
      sourceType,
      utteranceId,
      targetId: '',
      highlight: matchText,
      search: matchText ? { utterance: utteranceId, highlight: matchText } : { utterance: utteranceId },
    };
  }
  const targetId = text(row.target_id);
  if (!meetingId || !targetId) {
    return { meetingId, sourceType, utteranceId: '', targetId, highlight: matchText, search: null };
  }
  return {
    meetingId,
    sourceType,
    utteranceId: '',
    targetId,
    highlight: matchText,
    search: { target: sourceType, section: targetId },
  };
}

export function sourceDisplayLabel(source: SearchSource): string {
  if (source === 'note') return 'Note';
  if (source === 'action') return 'Action';
  if (source === 'minutes') return 'Minutes';
  return 'Transcript';
}

export function resultHeadingLabel(row: RecordData): string {
  const title = text(row.meeting_title, 'Meeting passage');
  const sourceType = resultSourceType(row);
  if (sourceType === 'transcript') {
    const startMs = number(row.start_ms, -1);
    const endMs = number(row.end_ms, -1);
    if (isSemanticInterval(row) && endMs > startMs) {
      return `${title} from ${clock(startMs)} to ${clock(endMs)}`;
    }
    return `${title} at ${clock(row.start_ms)}`;
  }
  const sectionLabel = text(row.section_label);
  if (sectionLabel) return `${title} (${sectionLabel})`;
  return `${title} (${sourceDisplayLabel(sourceType)})`;
}

export function searchPositionKey(state: SearchRouteState): string {
  return JSON.stringify({
    q: state.q ?? '',
    mode: state.mode ?? 'keyword',
    match: state.match ?? 'any',
    sources: state.sources ?? ALL_SEARCH_SOURCES,
    project: state.project ?? '',
    meetings: state.meetings ?? [],
    from: state.from ?? '',
    to: state.to ?? '',
    page: state.page ?? 1,
    cursor: state.cursor ?? '',
  });
}

const searchScrollPositions = new Map<string, number>();
const searchCursorStacks = new Map<string, (string | null)[]>();

export function saveSearchScrollPosition(key: string, y: number): void {
  if (searchScrollPositions.size > 50) {
    const first = searchScrollPositions.keys().next().value;
    if (first !== undefined) searchScrollPositions.delete(first);
  }
  searchScrollPositions.set(key, Math.max(0, Math.round(y)));
}

export function readSearchScrollPosition(key: string): number | undefined {
  return searchScrollPositions.get(key);
}

export function saveSearchCursorStack(key: string, stack: (string | null)[]): void {
  if (searchCursorStacks.size > 50) {
    const first = searchCursorStacks.keys().next().value;
    if (first !== undefined) searchCursorStacks.delete(first);
  }
  searchCursorStacks.set(key, [...stack]);
}

export function readSearchCursorStack(key: string): (string | null)[] | undefined {
  return searchCursorStacks.get(key);
}

export function clearSearchMemory(): void {
  searchScrollPositions.clear();
  searchCursorStacks.clear();
}

onDraftInvalidate((meetingId) => {
  if (meetingId === undefined) clearSearchMemory();
});
