import { useCallback, useEffect, useRef, useState, type KeyboardEvent } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { ApplicationError, nativeAvailable, request } from '../lib/bridge';
import { useResource } from '../lib/queries';
import { getWorkspaceGeneration, onDraftInvalidate, registerDraft, setDraftDirty } from '../lib/drafts';
import { array, clock, id, item, object, revision, text, type RecordData } from '../lib/data';
import { ActionMenu } from '../components/controls';
import { AsyncView, Badge, ErrorNotice, Notice, Panel, Toolbar } from '../components/ui';
import { targetProps, useMeetingTarget } from './meeting-location';
import styles from './workspace.module.css';

function isConflictError(error: unknown): boolean {
  const failure = error instanceof ApplicationError ? error : new ApplicationError(error);
  return failure.code.includes('conflict') || failure.code.includes('revision');
}

function readableBlocks(blocks: RecordData[]): { key: string; heading: string; body: string }[] {
  return blocks.map((block, index) => ({
    key: id(block) || String(index),
    heading: text(block.heading).trim(),
    body: text(block.body).trim(),
  }));
}

interface DraftSnapshot {
  blocks: RecordData[];
  revision: number;
  dirty: boolean;
  generation: number;
  workspaceGeneration: number;
}

// Keeps unsaved drafts recoverable across unexpected unmounts until saved.
const retainedDrafts = new Map<string, DraftSnapshot>();
onDraftInvalidate((meetingId) => {
  if (meetingId) retainedDrafts.delete(meetingId);
  else retainedDrafts.clear();
});

export function HumanNotes({ meetingId }: { meetingId: string }) {
  const query = useResource('notes.get', { meeting_id: meetingId });
  return <Panel title="Your notes"><AsyncView query={query}>{(data) => <NotesEditor key={meetingId} meetingId={meetingId} saved={item(data)} />}</AsyncView></Panel>;
}

function NotesEditor({ meetingId, saved }: { meetingId: string; saved: RecordData }) {
  const client = useQueryClient();
  const target = useMeetingTarget('note');
  const draftKey = `notes:${meetingId}`;
  const currentWorkspaceGen = getWorkspaceGeneration();
  const rawRestored = retainedDrafts.get(meetingId);
  const restored = rawRestored && rawRestored.workspaceGeneration === currentWorkspaceGen ? rawRestored : undefined;
  if (rawRestored && !restored) retainedDrafts.delete(meetingId);
  const [blocks, setBlocks] = useState<RecordData[]>(() => restored?.dirty ? restored.blocks : array(saved.blocks));
  const [state, setState] = useState<'saved' | 'dirty' | 'saving' | 'error'>(() => restored?.dirty ? 'dirty' : 'saved');
  const [error, setError] = useState<unknown>();
  const [pendingRemote, setPendingRemote] = useState(() => Boolean(restored?.dirty && revision(saved) > restored.revision));
  const [lastRemoved, setLastRemoved] = useState<{ block: RecordData; index: number } | null>(null);
  const current = useRef<DraftSnapshot>(restored?.dirty ? { ...restored } : { blocks: array(saved.blocks), revision: revision(saved), dirty: false, generation: 0, workspaceGeneration: currentWorkspaceGen });
  const inFlight = useRef<Promise<void> | null>(null);
  const mounted = useRef(true);
  const discarded = useRef(false);
  const latestSaved = useRef(saved);
  latestSaved.current = saved;
  const blockRefs = useRef(new Map<string, HTMLElement>());

  const flush = useCallback(async (): Promise<void> => {
    while (inFlight.current) await inFlight.current;
    if (discarded.current || current.current.workspaceGeneration !== getWorkspaceGeneration()) {
      retainedDrafts.delete(meetingId);
      setDraftDirty(draftKey, false);
      return;
    }
    if (!current.current.dirty || !nativeAvailable()) return;
    const snapshot = { ...current.current };
    if (mounted.current) setState('saving');
    const saving = request('notes.save', { meeting_id: meetingId, expected_revision: snapshot.revision, blocks: snapshot.blocks }).then(async (result) => {
      if (discarded.current || snapshot.workspaceGeneration !== getWorkspaceGeneration()) {
        retainedDrafts.delete(meetingId);
        setDraftDirty(draftKey, false);
        return;
      }
      const persisted = item(result);
      current.current.revision = revision(persisted);
      current.current.dirty = current.current.generation !== snapshot.generation;
      setDraftDirty(draftKey, current.current.dirty);
      if (current.current.dirty) retainedDrafts.set(meetingId, { ...current.current });
      else retainedDrafts.delete(meetingId);
      if (mounted.current) { setState(current.current.dirty ? 'dirty' : 'saved'); setError(undefined); setPendingRemote(false); }
      await client.invalidateQueries({ queryKey: ['engine', 'notes.get', { meeting_id: meetingId }] });
    }).catch((failure: unknown) => {
      if (!discarded.current && snapshot.workspaceGeneration === getWorkspaceGeneration()) {
        retainedDrafts.set(meetingId, { ...current.current });
      }
      if (isConflictError(failure)) {
        if (mounted.current) {
          setPendingRemote(true);
          setError(undefined);
          setState('error');
        }
        void client.invalidateQueries({ queryKey: ['engine', 'notes.get', { meeting_id: meetingId }] });
      } else if (mounted.current) {
        setError(failure);
        setState('error');
      }
      throw failure;
    }).finally(() => { inFlight.current = null; });
    inFlight.current = saving;
    await saving;
  }, [client, draftKey, meetingId]);

  useEffect(() => {
    mounted.current = true;
    discarded.current = false;
    setDraftDirty(draftKey, current.current.dirty);
    const unregister = registerDraft(flush);
    const unlistenInvalidate = onDraftInvalidate((invalidatedId) => {
      if (invalidatedId && invalidatedId !== meetingId) return;
      discarded.current = true;
      const base = latestSaved.current;
      current.current = { blocks: array(base.blocks), revision: revision(base), dirty: false, generation: current.current.generation + 1, workspaceGeneration: getWorkspaceGeneration() };
      retainedDrafts.delete(meetingId);
      setDraftDirty(draftKey, false);
      if (mounted.current) {
        setBlocks(array(base.blocks));
        setState('saved');
        setError(undefined);
        setPendingRemote(false);
        setLastRemoved(null);
      }
    });
    return () => {
      mounted.current = false;
      unlistenInvalidate();
      unregister();
      if (discarded.current || current.current.workspaceGeneration !== getWorkspaceGeneration()) {
        retainedDrafts.delete(meetingId);
        setDraftDirty(draftKey, false);
        return;
      }
      if (current.current.dirty) retainedDrafts.set(meetingId, { ...current.current });
      else retainedDrafts.delete(meetingId);
      void flush().catch(() => undefined);
    };
  }, [draftKey, flush, meetingId]);

  useEffect(() => {
    if (pendingRemote) return;
    const timer = window.setTimeout(() => { void flush().catch(() => undefined); }, 500);
    return () => window.clearTimeout(timer);
  }, [blocks, flush, pendingRemote]);

  useEffect(() => {
    const beforeUnload = (event: BeforeUnloadEvent): void => { if (current.current.dirty) { event.preventDefault(); event.returnValue = ''; } };
    window.addEventListener('beforeunload', beforeUnload);
    return () => window.removeEventListener('beforeunload', beforeUnload);
  }, []);

  useEffect(() => {
    if (discarded.current || current.current.workspaceGeneration !== getWorkspaceGeneration()) {
      discarded.current = false;
      current.current = { blocks: array(saved.blocks), revision: revision(saved), dirty: false, generation: current.current.generation + 1, workspaceGeneration: getWorkspaceGeneration() };
      setDraftDirty(draftKey, false);
      setBlocks(array(saved.blocks));
      setState('saved');
      setError(undefined);
      setPendingRemote(false);
      return;
    }
    if (revision(saved) > current.current.revision) {
      if (current.current.dirty) setPendingRemote(true);
      else { current.current = { blocks: array(saved.blocks), revision: revision(saved), dirty: false, generation: current.current.generation, workspaceGeneration: current.current.workspaceGeneration }; setBlocks(array(saved.blocks)); }
    }
  }, [draftKey, saved]);

  const edit = (next: RecordData[]): void => {
    discarded.current = false;
    const ordered = next.map((block, order) => ({ ...block, order }));
    current.current = { ...current.current, blocks: ordered, dirty: true, generation: current.current.generation + 1, workspaceGeneration: getWorkspaceGeneration() };
    retainedDrafts.set(meetingId, { ...current.current });
    setDraftDirty(draftKey, true);
    setBlocks(ordered);
    setState('dirty');
  };

  const changeBlock = (blockId: string, field: string, value: string): void => edit(blocks.map((block) => id(block) === blockId ? { ...block, [field]: value } : block));

  const move = (index: number, direction: number): void => {
    const target = index + direction;
    const next = [...blocks];
    const other = next[target];
    const block = next[index];
    if (!other || !block) return;
    next[index] = other;
    next[target] = block;
    edit(next);
  };

  const removeBlock = (index: number): void => {
    const block = blocks[index];
    if (!block) return;
    setLastRemoved({ block, index });
    edit(blocks.filter((_, candidateIndex) => candidateIndex !== index));
  };

  const undoRemove = (): void => {
    if (!lastRemoved) return;
    const next = [...blocks];
    const insertAt = Math.min(lastRemoved.index, next.length);
    next.splice(insertAt, 0, lastRemoved.block);
    setLastRemoved(null);
    edit(next);
  };

  const useNewerNotes = (): void => {
    const base = latestSaved.current;
    const serverBlocks = array(base.blocks);
    current.current = { blocks: serverBlocks, revision: revision(base), dirty: false, generation: current.current.generation + 1, workspaceGeneration: getWorkspaceGeneration() };
    retainedDrafts.delete(meetingId);
    setDraftDirty(draftKey, false);
    setBlocks(serverBlocks);
    setPendingRemote(false);
    setError(undefined);
    setState('saved');
  };

  const saveMyNotesInstead = (): void => {
    const serverRevision = Math.max(revision(latestSaved.current), current.current.revision);
    current.current = { ...current.current, revision: serverRevision, dirty: true, generation: current.current.generation + 1, workspaceGeneration: getWorkspaceGeneration() };
    retainedDrafts.set(meetingId, { ...current.current });
    setDraftDirty(draftKey, true);
    setPendingRemote(false);
    setError(undefined);
    void flush().catch(() => undefined);
  };

  const handleReorderKey = (index: number, blockId: string, field: 'heading' | 'body', event: KeyboardEvent<HTMLElement>): void => {
    if (!event.altKey || (event.key !== 'ArrowUp' && event.key !== 'ArrowDown')) return;
    const direction = event.key === 'ArrowUp' ? -1 : 1;
    if (index + direction < 0 || index + direction >= blocks.length) return;
    event.preventDefault();
    move(index, direction);
    const refKey = `${blockId}:${field}`;
    window.requestAnimationFrame(() => { blockRefs.current.get(refKey)?.focus(); });
  };

  const newerBlocks = readableBlocks(array(saved.blocks));
  const draftBlocks = readableBlocks(blocks);

  return <div>
    <div role="status" aria-live="polite">
      {state !== 'saved' ? <Badge tone={state === 'error' ? 'danger' : 'warning'}>{state === 'dirty' ? 'Unsaved changes' : state === 'saving' ? 'Saving…' : pendingRemote ? 'Newer notes exist on the server.' : 'Save failed. Your draft is kept here.'}</Badge> : null}
    </div>
    {pendingRemote && <Notice danger>
      <strong>These notes were changed elsewhere.</strong>
      <div className={styles.conflictCompare}>
        <section aria-label="Newer saved notes">
          <h4>Newer saved notes</h4>
          {newerBlocks.length === 0 ? <p>No notes.</p> : newerBlocks.map((entry) => <article key={entry.key} className={styles.conflictBlock}>
            {entry.heading && <strong>{entry.heading}</strong>}
            <p className={styles.preWrap}>{entry.body || 'Empty note'}</p>
          </article>)}
        </section>
        <section aria-label="Your notes">
          <h4>Your notes</h4>
          {draftBlocks.length === 0 ? <p>No notes.</p> : draftBlocks.map((entry) => <article key={entry.key} className={styles.conflictBlock}>
            {entry.heading && <strong>{entry.heading}</strong>}
            <p className={styles.preWrap}>{entry.body || 'Empty note'}</p>
          </article>)}
        </section>
      </div>
      <Toolbar>
        <button type="button" onClick={useNewerNotes}>Use newer notes</button>
        <button type="button" onClick={saveMyNotesInstead}>Save my notes instead</button>
      </Toolbar>
    </Notice>}
    {Boolean(error) && !pendingRemote && <ErrorNotice error={error} retry={() => { void flush().catch(() => undefined); }} />}
    {lastRemoved && <Notice>
      <span>Note removed.</span>
      <Toolbar>
        <button type="button" onClick={undoRemove}>Undo</button>
        <button type="button" onClick={() => setLastRemoved(null)}>Dismiss</button>
      </Toolbar>
    </Notice>}
    {blocks.map((block, index) => {
      const blockId = id(block);
      const headingLabel = blocks.length > 1 ? `Note ${index + 1} heading` : 'Heading';
      const bodyLabel = blocks.length > 1 ? `Note ${index + 1}` : 'Note';
      return <section className={styles.noteBlock} key={blockId} {...(target === blockId ? targetProps : {})}>
        <div className={styles.noteHeader}>
          <input
            ref={(el) => { if (el) blockRefs.current.set(`${blockId}:heading`, el); else blockRefs.current.delete(`${blockId}:heading`); }}
            aria-label={headingLabel}
            placeholder="Heading"
            value={text(block.heading)}
            onChange={(event) => changeBlock(blockId, 'heading', event.target.value)}
            onKeyDown={(event) => handleReorderKey(index, blockId, 'heading', event)}
            onBlur={() => { if (!pendingRemote) void flush().catch(() => undefined); }}
          />
          <ActionMenu
            label={`Actions for note ${index + 1}`}
            actions={[
              { label: 'Move up', disabled: index === 0, onSelect: () => move(index, -1) },
              { label: 'Move down', disabled: index === blocks.length - 1, onSelect: () => move(index, 1) },
              { label: 'Remove', danger: true, onSelect: () => removeBlock(index) },
            ]}
          />
        </div>
        <textarea
          ref={(el) => { if (el) blockRefs.current.set(`${blockId}:body`, el); else blockRefs.current.delete(`${blockId}:body`); }}
          aria-label={bodyLabel}
          placeholder="Write a note"
          rows={4}
          value={text(block.body)}
          onChange={(event) => changeBlock(blockId, 'body', event.target.value)}
          onKeyDown={(event) => handleReorderKey(index, blockId, 'body', event)}
          onBlur={() => { if (!pendingRemote) void flush().catch(() => undefined); }}
        />
        {block.anchor && <small>Linked to transcript at {clock(object(block.anchor).start_ms)}</small>}
      </section>;
    })}
    <Toolbar>
      <button type="button" onClick={() => edit([...blocks, { id: crypto.randomUUID(), heading: '', body: '', order: blocks.length }])}>Add note</button>
      {state !== 'saved' && !pendingRemote && <button type="button" disabled={state === 'saving'} onClick={() => { void flush().catch(() => undefined); }}>Save now</button>}
    </Toolbar>
  </div>;
}
