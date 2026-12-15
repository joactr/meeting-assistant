import { create } from 'zustand';
import type { Json, Payload } from './data';
import { onDraftInvalidate } from './drafts';

export interface UtteranceSelection {
  meetingId: string;
  utteranceId: string;
}

export interface PlaybackSelection {
  meetingId: string;
  mediaId: string;
}

export interface SettingsDraft {
  values: Payload;
  baseSyncKey?: string;
  baseRevision?: Json;
  remoteChanged?: boolean;
}

interface InterfaceState {
  activeMeeting: string | null;
  selectedUtterance: UtteranceSelection | null;
  playbackMedia: PlaybackSelection | null;
  panel: string;
  shortcutsOpen: boolean;
  /** Meeting created by "Start meeting now": its page starts capture as soon as it can. */
  autoStart: string | null;
  setAutoStart: (id: string | null) => void;
  setActiveMeeting: (id: string | null) => void;
  selectUtterance: (selection: UtteranceSelection | null) => void;
  setPlaybackMedia: (selection: PlaybackSelection | null) => void;
  setPanel: (panel: string) => void;
  setShortcutsOpen: (open: boolean) => void;
  settingsDrafts: Record<string, SettingsDraft>;
  setSettingsDraft: (key: string, draft: SettingsDraft) => void;
  clearSettingsDraft: (key: string) => void;
  clearAllSettingsDrafts: () => void;
}

// Persisted domain and native preference state belong to Query, never this store.
export const useInterface = create<InterfaceState>((set) => ({
  activeMeeting: null,
  selectedUtterance: null,
  playbackMedia: null,
  panel: 'Transcript',
  shortcutsOpen: false,
  autoStart: null,
  setAutoStart: (autoStart) => set({ autoStart }),
  setActiveMeeting: (activeMeeting) => set({ activeMeeting }),
  selectUtterance: (selectedUtterance) => set(selectedUtterance ? { selectedUtterance, panel: 'Transcript' } : { selectedUtterance }),
  setPlaybackMedia: (playbackMedia) => set({ playbackMedia }),
  setPanel: (panel) => set({ panel }),
  setShortcutsOpen: (shortcutsOpen) => set({ shortcutsOpen }),
  settingsDrafts: {},
  setSettingsDraft: (key, draft) => set((state) => ({ settingsDrafts: { ...state.settingsDrafts, [key]: draft } })),
  clearSettingsDraft: (key) => set((state) => {
    if (!(key in state.settingsDrafts)) return state;
    const next = { ...state.settingsDrafts };
    delete next[key];
    return { settingsDrafts: next };
  }),
  clearAllSettingsDrafts: () => set((state) => Object.keys(state.settingsDrafts).length === 0 ? state : { settingsDrafts: {} }),
}));

onDraftInvalidate((meetingId) => {
  if (meetingId === undefined) useInterface.getState().clearAllSettingsDrafts();
});
