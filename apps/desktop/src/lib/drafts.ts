type Flush = () => Promise<void>;
type StateListener = () => void;
type InvalidateListener = (meetingId?: string) => void;

const flushers = new Set<Flush>();
const invalidationListeners = new Set<InvalidateListener>();
const dirtySources = new Set<string>();
const stateListeners = new Set<StateListener>();

function notifyState(): void {
  for (const listener of stateListeners) listener();
}
let workspaceGeneration = 0;

export function registerDraft(flush: Flush): () => void {
  flushers.add(flush);
  return () => { flushers.delete(flush); };
}

export async function flushDrafts(): Promise<void> {
  await Promise.all([...flushers].map((flush) => flush()));
}

export function setDraftDirty(key: string, dirty: boolean): void {
  const changed = dirty ? !dirtySources.has(key) : dirtySources.has(key);
  if (!changed) return;
  if (dirty) dirtySources.add(key);
  else dirtySources.delete(key);
  notifyState();
}

export function hasPendingDrafts(key?: string): boolean {
  return key ? dirtySources.has(key) : dirtySources.size > 0;
}

export function subscribeDraftState(listener: StateListener): () => void {
  stateListeners.add(listener);
  return () => { stateListeners.delete(listener); };
}

export function getWorkspaceGeneration(): number {
  return workspaceGeneration;
}

export function onDraftInvalidate(listener: InvalidateListener): () => void {
  invalidationListeners.add(listener);
  return () => { invalidationListeners.delete(listener); };
}

export function clearMeetingDraft(meetingId: string): void {
  setDraftDirty(`notes:${meetingId}`, false);
  if (!meetingId) return;
  for (const listener of invalidationListeners) listener(meetingId);
}

export function resetWorkspaceDrafts(): void {
  if (dirtySources.size > 0) {
    dirtySources.clear();
    notifyState();
  }
  workspaceGeneration += 1;
  for (const listener of invalidationListeners) listener(undefined);
}
