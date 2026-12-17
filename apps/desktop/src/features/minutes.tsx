import { useRef, useState } from 'react';
import { useMutation, useQueryClient } from '@tanstack/react-query';
import { ApplicationError, nativeAvailable, request } from '../lib/bridge';
import { flushDrafts } from '../lib/drafts';
import { useResource } from '../lib/queries';
import { array, date, id, item, object, revision, text, type Payload, type RecordData } from '../lib/data';
import { AsyncView, Badge, buttonClass, CommandButton, CommandForm, Empty, ErrorNotice, Modal, Notice, Panel, Toolbar } from '../components/ui';
import { CitedResult, FailureNote, NO_TRANSCRIPT, useTask } from './outcomes';
import { NeedsLlm } from './providers';
import styles from './workspace.module.css';

interface SectionDiff {
  id: string;
  title: string;
  currentTitle: string;
  currentText: string;
  candidateTitle: string;
  candidateText: string;
  manuallyEdited: boolean;
  changed: boolean;
  defaultChoice: 'keep' | 'candidate';
}

function parseSectionDiffs(candidate: RecordData): SectionDiff[] {
  return array(candidate.section_diffs).map((entry, index) => ({
    id: id(entry),
    title: text(entry.title, `Section ${index + 1}`),
    currentTitle: text(entry.current_title),
    currentText: text(entry.current_text),
    candidateTitle: text(entry.candidate_title),
    candidateText: text(entry.candidate_text),
    manuallyEdited: Boolean(entry.manually_edited),
    changed: entry.changed !== false,
    defaultChoice: entry.default_choice === 'keep' ? 'keep' : 'candidate',
  }));
}

function versionReasonLabel(reason: unknown): string {
  switch (text(reason)) {
    case 'before_replace': return 'Before replacement';
    case 'before_edit': return 'Before edit';
    case 'before_restore': return 'Before restore';
    default: return 'Saved version';
  }
}

/** True when at least one section has text; minutes made without AI or notes are all empty. */
export const hasMinutesContent = (minutes: RecordData): boolean => array(minutes.sections).some((section) => text(section.text ?? section.body).trim() !== '');

/** One heading and one text box per section. The engine keeps the section set fixed (ids and sources), so sections can be edited but not added or removed. */
export function MinutesEditor({ meetingId, current, onEdited }: { meetingId: string; current: RecordData; onEdited?: (result: RecordData) => void }) {
  const [open, setOpen] = useState(false);
  const revisionAtOpen = useRef(current.revision ?? 1);
  if (!open) revisionAtOpen.current = current.revision ?? 1;
  const sections = array(current.sections);
  const fields = sections.flatMap((section, index) => [{ name: `title_${index}`, label: `Section ${index + 1} heading`, required: true, value: text(section.title) }, { name: `text_${index}`, label: `Section ${index + 1} text`, type: 'textarea' as const, required: true, value: text(section.text) }]);
  const mapPayload = (payload: Payload): Payload => ({ ...Object.fromEntries(Object.entries(payload).filter(([key]) => !/^(title|text)_\d+$/.test(key))), sections: sections.map((section, index) => ({ ...section, title: payload[`title_${index}`] ?? null, text: payload[`text_${index}`] ?? null })) });
  return <Modal open={open} onOpenChange={setOpen} trigger={<button type="button">Edit minutes</button>} title="Edit minutes">
    <CommandForm
      operation="minutes.edit"
      fixed={{ id: current.id ?? '', expected_revision: revisionAtOpen.current, meeting_id: meetingId }}
      fields={fields}
      mapPayload={mapPayload}
      onSuccess={(result) => {
        setOpen(false);
        onEdited?.(result);
      }}
    />
  </Modal>;
}

/** F4: flush pending notes draft before generating minutes, reporting "Saving notes" then "Making minutes", stopping on save conflict. */
export function MakeMinutesButton({ meeting, onPrepared }: { meeting: RecordData; onPrepared?: (result: RecordData) => void }) {
  const meetingId = id(meeting);
  const client = useQueryClient();
  const notes = useResource('notes.get', { meeting_id: meetingId });
  const minutes = useResource('minutes.get', { meeting_id: meetingId });
  const task = useTask(meetingId, 'minutes');
  const currentMinutes = object(minutes.data?.item);
  const hasMinutes = Boolean(id(currentMinutes));
  const failed = task.failed && !hasMinutes;
  const empty = text(meeting.state) === 'draft';
  const [phase, setPhase] = useState<'idle' | 'saving' | 'making'>('idle');
  const [conflict, setConflict] = useState(false);

  const prepare = useMutation({
    mutationFn: async () => {
      setConflict(false);
      setPhase('saving');
      try {
        await flushDrafts();
      } catch (saveError) {
        const failure = saveError instanceof ApplicationError ? saveError : new ApplicationError(saveError);
        if (failure.code.includes('conflict') || failure.code.includes('revision')) setConflict(true);
        throw saveError;
      }
      const freshNotes = await client.fetchQuery({
        queryKey: ['engine', 'notes.get', { meeting_id: meetingId }],
        queryFn: () => request('notes.get', { meeting_id: meetingId }),
        staleTime: 0,
      });
      const noteRevision = item(freshNotes).revision ?? item(notes.data).revision ?? 0;
      const approved = await client.fetchQuery({
        queryKey: ['engine', 'minutes.get', { meeting_id: meetingId }],
        queryFn: () => request('minutes.get', { meeting_id: meetingId }),
        staleTime: 0,
      });
      const expectedMinutesRevision = object(approved.item).revision ?? 0;
      setPhase('making');
      return request('minutes.prepare', {
        meeting_id: meetingId,
        note_revision: noteRevision,
        transcript_revision: meeting.transcript_revision ?? 0,
        expected_minutes_revision: expectedMinutesRevision,
      });
    },
    onSuccess: (result) => {
      onPrepared?.(result);
    },
    onSettled: () => {
      setPhase('idle');
      void client.invalidateQueries({ queryKey: ['engine'] });
    },
  });

  const labelText = phase === 'saving'
    ? 'Saving notes…'
    : phase === 'making'
      ? 'Making minutes…'
      : failed ? 'Retry' : hasMinutes ? 'Regenerate minutes' : 'Make minutes';

  return <>
    <NeedsLlm>
      <span data-testid="prepare-minutes" title={empty ? NO_TRANSCRIPT : undefined}>
        <button
          type="button"
          disabled={empty || !nativeAvailable() || prepare.isPending}
          onClick={() => prepare.mutate()}
        >{labelText}</button>
      </span>
    </NeedsLlm>
    {phase !== 'idle' && <small role="status">{phase === 'saving' ? 'Saving notes' : 'Making minutes'}</small>}
    {conflict && <Notice danger>Notes conflict. Resolve the conflict in Your notes before making minutes.</Notice>}
    {prepare.error && !conflict && <ErrorNotice error={prepare.error} />}
  </>;
}

function MinutesReviewModal({
  candidate,
  onOpenChange,
  onApplied,
}: {
  candidate: RecordData;
  onOpenChange: (open: boolean) => void;
  onApplied: (result: RecordData) => void;
}) {
  const client = useQueryClient();
  const diffs = parseSectionDiffs(candidate);
  const candidateId = id(candidate);
  const [choices, setChoices] = useState<Record<string, 'keep' | 'candidate'>>(
    () => Object.fromEntries(diffs.map((diff) => [diff.id, diff.defaultChoice])),
  );

  const apply = useMutation({
    mutationFn: () => request('minutes.approve', {
      id: candidateId,
      expected_revision: candidate.approved_base_revision ?? null,
      section_choices: choices,
    }),
    onSuccess: (result) => {
      onOpenChange(false);
      onApplied(result);
      void client.invalidateQueries({ queryKey: ['engine'] });
    },
  });

  const discard = useMutation({
    mutationFn: () => request('minutes.discard', { id: candidateId }),
    onSuccess: () => {
      onOpenChange(false);
      void client.invalidateQueries({ queryKey: ['engine'] });
    },
  });

  const reasonText = text(candidate.review_reason) === 'in_flight_edit'
    ? 'Minutes changed while the new draft was generated. Choose which version to keep for each section.'
    : 'Your manual edits are kept by default. Choose which version to keep for each section.';

  return <Modal
    open
    onOpenChange={onOpenChange}
    title="Review regenerated minutes"
    description={reasonText}
  >
    <div className={styles.minutesCompare}>
      {diffs.map((diff) => {
        const selected = choices[diff.id] ?? diff.defaultChoice;
        const canKeep = Boolean(diff.currentTitle || diff.currentText);
        const canUseCandidate = Boolean(diff.candidateTitle || diff.candidateText);
        return <article key={diff.id} className={styles.minutesCompareSection}>
          <header className={styles.minutesCompareHeader}>
            <h3>{diff.title}</h3>
            <Toolbar>
              {diff.manuallyEdited && <Badge tone="warning">Edited</Badge>}
              {!diff.changed && <Badge>Unchanged</Badge>}
            </Toolbar>
          </header>
          <div className={styles.conflictCompare}>
            <section aria-label={`Current: ${diff.title}`}>
              <h4>Current</h4>
              {diff.currentTitle && diff.currentTitle !== diff.title && <strong>{diff.currentTitle}</strong>}
              <p className={styles.preWrap}>{diff.currentText || 'Empty section'}</p>
            </section>
            <section aria-label={`New draft: ${diff.title}`}>
              <h4>New draft</h4>
              {diff.candidateTitle && diff.candidateTitle !== diff.title && <strong>{diff.candidateTitle}</strong>}
              <p className={styles.preWrap}>{diff.candidateText || 'Empty section'}</p>
            </section>
          </div>
          {diff.changed && canKeep && canUseCandidate && (
            <div className={styles.minutesChoiceRow} role="radiogroup" aria-label={`Choice for ${diff.title}`}>
              <label className={styles.minutesChoice}>
                <input
                  type="radio"
                  name={`minutes-choice-${diff.id}`}
                  checked={selected === 'keep'}
                  onChange={() => setChoices((prev) => ({ ...prev, [diff.id]: 'keep' }))}
                />
                <span>Keep current</span>
              </label>
              <label className={styles.minutesChoice}>
                <input
                  type="radio"
                  name={`minutes-choice-${diff.id}`}
                  checked={selected === 'candidate'}
                  onChange={() => setChoices((prev) => ({ ...prev, [diff.id]: 'candidate' }))}
                />
                <span>Use new draft</span>
              </label>
            </div>
          )}
        </article>;
      })}
      {apply.error && <ErrorNotice error={apply.error} />}
      {discard.error && <ErrorNotice error={discard.error} />}
      <Toolbar>
        <button
          type="button"
          className={buttonClass.primary}
          disabled={apply.isPending || discard.isPending || !nativeAvailable()}
          onClick={() => apply.mutate()}
        >{apply.isPending ? 'Applying…' : 'Apply selection'}</button>
        <button
          type="button"
          disabled={apply.isPending || discard.isPending || !nativeAvailable()}
          onClick={() => discard.mutate()}
        >{discard.isPending ? 'Discarding…' : 'Discard new draft'}</button>
      </Toolbar>
    </div>
  </Modal>;
}

function MinutesVersionsModal({
  meetingId,
  current,
  versions,
  open,
  onOpenChange,
  onRestored,
}: {
  meetingId: string;
  current: RecordData;
  versions: RecordData[];
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onRestored: (result: RecordData) => void;
}) {
  return <Modal open={open} onOpenChange={onOpenChange} title="Minutes history">
    {versions.length === 0 ? <Empty title="No previous versions" /> : <div className={styles.minutesVersions}>
      {versions.map((version) => {
        const versionId = id(version);
        const sections = array(version.sections);
        return <article key={versionId} className={styles.minutesVersionRow}>
          <header className={styles.minutesCompareHeader}>
            <div className={styles.minutesVersionMeta}>
              <strong>{versionReasonLabel(version.reason)}</strong>
              <small>Revision {text(version.approved_revision)}</small>
              <small>{date(version.created_at)}</small>
            </div>
            <Toolbar>
              {Boolean(version.manually_edited) && <Badge tone="warning">Edited</Badge>}
              <CommandButton
                operation="minutes.restore"
                payload={{ meeting_id: meetingId, version_id: versionId, expected_revision: revision(current) }}
                onSuccess={(result) => {
                  onOpenChange(false);
                  onRestored(result);
                }}
              >Restore version</CommandButton>
            </Toolbar>
          </header>
          <div className={styles.minutesVersionPreview}>
            {sections.map((section, index) => <div key={id(section) || index} className={styles.conflictBlock}>
              <strong>{text(section.title)}</strong>
              <p className={styles.preWrap}>{text(section.text)}</p>
            </div>)}
          </div>
        </article>;
      })}
    </div>}
  </Modal>;
}

export function MinutesPanel({ meeting }: { meeting: RecordData }) {
  const meetingId = id(meeting);
  const minutes = useResource('minutes.get', { meeting_id: meetingId });
  const task = useTask(meetingId, 'minutes');
  const current = object(minutes.data?.item);
  const hasMinutes = Boolean(id(current));
  const failed = task.failed && !hasMinutes;
  const pendingCandidate = object(minutes.data?.pending_candidate);
  const versions = array(minutes.data?.versions);

  const [reviewCandidate, setReviewCandidate] = useState<RecordData | null>(null);
  const [historyOpen, setHistoryOpen] = useState(false);
  const [undoVersionId, setUndoVersionId] = useState<string | null>(null);
  const [undoMessage, setUndoMessage] = useState<string | null>(null);

  const handlePrepared = (result: RecordData): void => {
    if (result.requires_review && id(object(result.candidate))) {
      setReviewCandidate(object(result.candidate));
      return;
    }
    const previousId = text(result.previous_version_id);
    if (previousId) {
      setUndoVersionId(previousId);
      setUndoMessage('Minutes replaced.');
    }
  };

  const handleApplied = (result: RecordData): void => {
    const previousId = text(result.previous_version_id);
    if (previousId) {
      setUndoVersionId(previousId);
      setUndoMessage('Minutes updated.');
    }
  };

  const handleRestored = (result: RecordData): void => {
    const previousId = text(result.previous_version_id);
    setUndoVersionId(previousId || null);
    setUndoMessage(previousId ? 'Previous version restored.' : null);
  };

  // The tab already says "Minutes", so the panel carries no title of its own.
  return <Panel>
    <Toolbar>
      <MakeMinutesButton meeting={meeting} onPrepared={handlePrepared} />
      {hasMinutes && versions.length > 0 && (
        <button type="button" onClick={() => setHistoryOpen(true)}>
          Version history ({versions.length})
        </button>
      )}
    </Toolbar>
    {failed && <FailureNote error={task.row?.error} code={task.row?.error_code} />}
    {id(pendingCandidate) && !reviewCandidate && (
      <Notice>
        <span>A regenerated draft is waiting for review so your manual edits are not overwritten.</span>
        <Toolbar>
          <button type="button" onClick={() => setReviewCandidate(pendingCandidate)}>Compare and apply</button>
        </Toolbar>
      </Notice>
    )}
    {undoVersionId && hasMinutes && (
      <Notice>
        <span>{undoMessage ?? 'Minutes updated.'}</span>
        <Toolbar>
          <CommandButton
            operation="minutes.restore"
            payload={{ meeting_id: meetingId, version_id: undoVersionId, expected_revision: revision(current) }}
            onSuccess={() => {
              setUndoVersionId(null);
              setUndoMessage(null);
            }}
          >Undo</CommandButton>
          <button type="button" className={buttonClass.quiet} onClick={() => { setUndoVersionId(null); setUndoMessage(null); }}>
            Dismiss
          </button>
        </Toolbar>
      </Notice>
    )}
    <AsyncView query={minutes}>{(data) => {
      const approved = object(data.item);
      return id(approved)
        ? <><CitedResult result={approved} /><MinutesEditor meetingId={meetingId} current={approved} onEdited={(result) => {
          const previousId = text(result.previous_version_id);
          if (previousId) {
            setUndoVersionId(previousId);
            setUndoMessage('Minutes saved.');
          }
        }} /></>
        : <Empty title="No minutes yet" />;
    }}</AsyncView>
    {reviewCandidate && (
      <MinutesReviewModal
        candidate={reviewCandidate}
        onOpenChange={(open) => { if (!open) setReviewCandidate(null); }}
        onApplied={handleApplied}
      />
    )}
    {hasMinutes && (
      <MinutesVersionsModal
        meetingId={meetingId}
        current={current}
        versions={versions}
        open={historyOpen}
        onOpenChange={setHistoryOpen}
        onRestored={handleRestored}
      />
    )}
  </Panel>;
}
