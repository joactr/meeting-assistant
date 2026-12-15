import { createContext, useContext } from 'react';

export interface MeetingLocation {
  utterance?: string;
  highlight?: string;
  intervalStart?: number;
  intervalEnd?: number;
  target?: 'note' | 'action' | 'minutes';
  section?: string;
}

export function meetingLocation(search: Record<string, unknown>): MeetingLocation {
  if (typeof search.utterance === 'string' && search.utterance) {
    const { intervalStart, intervalEnd } = search;
    if (typeof intervalStart === 'number' && typeof intervalEnd === 'number' &&
        Number.isFinite(intervalEnd) && intervalStart >= 0 && intervalEnd > intervalStart) {
      return { utterance: search.utterance, intervalStart, intervalEnd };
    }
    return {
      utterance: search.utterance,
      ...(typeof search.highlight === 'string' && search.highlight ? { highlight: search.highlight } : {}),
    };
  }
  const { target, section } = search;
  if ((target === 'note' || target === 'action' || target === 'minutes') && typeof section === 'string' && section) {
    return { target, section };
  }
  return {};
}

export const MeetingLocationContext = createContext<MeetingLocation>({});

// The data can arrive after the tab opens. A stable callback ref jumps on mount,
// not on every refetch or keystroke in the note editor.
function reveal(element: HTMLElement | null) {
  if (!element) return;
  element.focus({ preventScroll: true });
  element.scrollIntoView?.({ block: 'center' });
}

export function useMeetingTarget(kind: NonNullable<MeetingLocation['target']>) {
  const location = useContext(MeetingLocationContext);
  return location.target === kind ? location.section : undefined;
}

export const targetProps = { ref: reveal, tabIndex: -1, 'data-search-target': true } as const;
