import { useEffect } from 'react';
import { useInfiniteQuery } from '@tanstack/react-query';
import { nativeAvailable, request } from './bridge';
import { items, text, type Payload, type RecordData } from './data';

export function useCursorResource(operationId: string, payload: Payload, enabled = true) {
  return useInfiniteQuery({
    // Own key: an infinite query must never share cache data with a plain useResource of the same payload.
    queryKey: ['engine', operationId, payload, 'pages'],
    initialPageParam: '',
    queryFn: ({ pageParam }) => request(operationId, { ...payload, ...(pageParam ? { cursor: pageParam } : {}) }),
    getNextPageParam: (lastPage) => text(lastPage.next_cursor) || undefined,
    enabled: enabled && nativeAvailable(),
    staleTime: 10_000,
  });
}

/** Every meeting, fetched page by page, so pickers and title lookups never stop at the first page. */
export function useAllMeetings(payload: Payload = {}, enabled = true): {
  rows: RecordData[];
  isPending: boolean;
  isError: boolean;
  error: unknown;
  retry: () => void;
} {
  const query = useCursorResource('meetings.list', { limit: 100, ...payload }, enabled);
  useEffect(() => {
    if (enabled && query.hasNextPage && !query.isFetchingNextPage && !query.isFetchNextPageError && !query.isError) {
      void query.fetchNextPage();
    }
  }, [enabled, query.hasNextPage, query.isFetchingNextPage, query.isFetchNextPageError, query.isError, query.data?.pages.length]);
  const failed = query.isError || query.isFetchNextPageError;
  return {
    rows: query.data?.pages.flatMap((page) => items(page)) ?? [],
    isPending: query.isPending || (query.hasNextPage && !failed),
    isError: failed,
    error: query.error,
    retry: () => {
      if (query.data) void query.fetchNextPage();
      else void query.refetch();
    },
  };
}
