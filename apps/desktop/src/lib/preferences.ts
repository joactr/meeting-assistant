import { useSyncExternalStore } from 'react';
import { nativeAvailable, nativeRequest } from './bridge';
import { object, type Payload, type RecordData } from './data';

/** `selected_tabs` key set once the user has chosen whether to check for updates. */
export const UPDATE_CHECKS_ANSWERED = 'update-checks';

let queue: Promise<unknown> = Promise.resolve();

export function updatePreferences(changes: Payload): Promise<RecordData> {
  const update = queue.catch(() => undefined).then(async () => {
    const result = await nativeRequest('native_preferences_get');
    const saved = object(result.preferences ?? result);
    const next: RecordData = { ...saved, ...changes, schema_version: 1 };
    if (changes.selected_tabs) next.selected_tabs = { ...object(saved.selected_tabs), ...object(changes.selected_tabs) };
    if (changes.updates) next.updates = { ...object(saved.updates), ...object(changes.updates) };
    return nativeRequest('native_preferences_set', { preferences: next });
  });
  queue = update;
  return update;
}

export interface PlaybackPreferences {
  speed: number;
  mutedSources: string[];
}

const VALID_SPEEDS = [0.75, 1, 1.25, 1.5, 2] as const;
const VALID_SOURCES = ['mic', 'system'] as const;
const PLAYBACK_SPEED_KEY = 'playback.speed';
const PLAYBACK_MUTED_KEY = 'playback.muted_sources';

let playbackPrefs: PlaybackPreferences = { speed: 1, mutedSources: [] };
let playbackHydrated = false;
const playbackListeners = new Set<() => void>();

function notifyPlayback(): void {
  for (const listener of playbackListeners) listener();
}

function normalizeSpeed(value: unknown): number {
  const numeric = typeof value === 'number' ? value : Number(value);
  return VALID_SPEEDS.includes(numeric as (typeof VALID_SPEEDS)[number]) ? numeric : 1;
}

function normalizeMuted(value: unknown): string[] {
  const raw = Array.isArray(value)
    ? value
    : typeof value === 'string' && value.trim()
      ? value.split(',').map((entry) => entry.trim())
      : [];
  const seen = new Set<string>();
  for (const entry of raw) {
    if (typeof entry === 'string' && VALID_SOURCES.includes(entry as (typeof VALID_SOURCES)[number])) {
      seen.add(entry);
    }
  }
  return Array.from(seen);
}

export function getPlaybackPreferences(): PlaybackPreferences {
  return playbackPrefs;
}

export function setPlaybackPreferences(patch: Partial<PlaybackPreferences>): PlaybackPreferences {
  const next: PlaybackPreferences = {
    speed: patch.speed !== undefined ? normalizeSpeed(patch.speed) : playbackPrefs.speed,
    mutedSources: patch.mutedSources !== undefined ? normalizeMuted(patch.mutedSources) : playbackPrefs.mutedSources,
  };
  playbackPrefs = next;
  playbackHydrated = true;
  notifyPlayback();
  if (nativeAvailable()) {
    void updatePreferences({
      selected_tabs: {
        [PLAYBACK_SPEED_KEY]: String(next.speed),
        [PLAYBACK_MUTED_KEY]: next.mutedSources.join(','),
      },
    }).catch(() => undefined);
  }
  return next;
}

export function hydratePlaybackPreferences(savedPreferences: RecordData): void {
  if (playbackHydrated) return;
  const tabs = object(savedPreferences.selected_tabs);
  const rawSpeed = tabs[PLAYBACK_SPEED_KEY];
  const rawMuted = tabs[PLAYBACK_MUTED_KEY];
  if (rawSpeed === undefined && rawMuted === undefined) return;
  playbackHydrated = true;
  const next: PlaybackPreferences = {
    speed: rawSpeed !== undefined ? normalizeSpeed(rawSpeed) : playbackPrefs.speed,
    mutedSources: rawMuted !== undefined ? normalizeMuted(rawMuted) : playbackPrefs.mutedSources,
  };
  if (next.speed !== playbackPrefs.speed || next.mutedSources.join(',') !== playbackPrefs.mutedSources.join(',')) {
    playbackPrefs = next;
    notifyPlayback();
  }
}

export function resetPlaybackPreferencesForTests(): void {
  playbackPrefs = { speed: 1, mutedSources: [] };
  playbackHydrated = false;
  notifyPlayback();
}

export function usePlaybackPreferences(): PlaybackPreferences {
  return useSyncExternalStore(
    (listener) => {
      playbackListeners.add(listener);
      return () => { playbackListeners.delete(listener); };
    },
    getPlaybackPreferences,
    getPlaybackPreferences,
  );
}
