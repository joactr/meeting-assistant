import { useState } from 'react';
import { Link } from '@tanstack/react-router';
import { useMutation, useQueryClient } from '@tanstack/react-query';
import { nativeAvailable, request } from '../lib/bridge';
import { flushDrafts } from '../lib/drafts';
import { useCommand, useResource } from '../lib/queries';
import { array, clock, date, humanize, id, object, revision, text, type RecordData } from '../lib/data';
import { AsyncView, Badge, Empty, ErrorNotice, FieldInput, Notice, Panel, Toolbar } from '../components/ui';
import styles from './workspace.module.css';

function SourceLink({ source }: { source: RecordData }) {
  const meetingId = text(source.meeting_id);
  const meetingTitle = text(source.meeting_title, 'Previous meeting');
  const utteranceId = text(source.utterance_id);
  const target = text(source.target) as '' | 'note' | 'action' | 'minutes';
  const section = text(source.section);
  const quote = text(source.quote);
  if (!meetingId) return null;
  if (utteranceId) {
    const timeLabel = typeof source.start_ms === 'number' ? ` at ${clock(source.start_ms)}` : '';
    return <Link className={styles.citation} to="/meeting/$meetingId" params={{ meetingId }} search={{ utterance: utteranceId }} title={quote || 'Open transcript source'}>{meetingTitle}{timeLabel}</Link>;
  }
  if (target === 'note' || target === 'action' || target === 'minutes') {
    const labelText = target === 'note' ? `${meetingTitle} note` : target === 'minutes' ? `${meetingTitle} minutes` : `${meetingTitle} action`;
    return <Link className={styles.citation} to="/meeting/$meetingId" params={{ meetingId }} search={{ target, ...(section ? { section } : {}) }} title={quote || 'Open source'}>{labelText}</Link>;
  }
  return <Link className={styles.citation} to="/meeting/$meetingId" params={{ meetingId }} title={quote || 'Open meeting'}>{meetingTitle}</Link>;
}

function AddToAgendaButton({ meetingId, agendaKey, agendaText, itemKind, itemId, inAgenda }: { meetingId: string; agendaKey: string; agendaText: string; itemKind: string; itemId: string; inAgenda: boolean }) {
  const client = useQueryClient();
  const add = useMutation({
    mutationFn: async () => {
      await flushDrafts();
      return request('resume.add_agenda', { meeting_id: meetingId, text: agendaText, item_kind: itemKind, item_id: itemId, agenda_key: agendaKey });
    },
    onSuccess: () => client.invalidateQueries({ queryKey: ['engine'] }),
  });
  if (!agendaText) return null;
  return <>
    <button
      type="button"
      disabled={inAgenda || add.isPending || !nativeAvailable()}
      onClick={() => add.mutate()}
    >
      {inAgenda ? 'In agenda' : add.isPending ? 'Adding…' : 'Add to agenda'}
    </button>
    {Boolean(add.error) && <ErrorNotice error={add.error} />}
  </>;
}

function ResumeActionRow({ meetingId, action }: { meetingId: string; action: RecordData }) {
  const update = useCommand('actions.update');
  const description = text(action.description);
  const assignee = text(action.assignee, 'Unassigned');
  const dueDate = text(action.due_date);
  const priority = text(action.priority, 'normal');
  const sources = array(action.sources);
  return <article className={styles.taskRow}>
    <input
      type="checkbox"
      className={styles.taskCheck}
      checked={false}
      disabled={update.isPending || !nativeAvailable()}
      aria-label={`Mark "${description}" done`}
      onChange={() => update.mutate({ id: id(action), expected_revision: revision(action), status: 'done' })}
    />
    <div className={styles.taskBody}>
      <strong>{description}</strong>
      <div className={styles.taskMeta}>
        {(priority === 'high' || priority === 'urgent') && <Badge tone="warning">{humanize(priority)}</Badge>}
        <span>{assignee}</span>
        <span>{dueDate ? `Due ${dueDate}` : 'No deadline'}</span>
        {sources.map((source, index) => <SourceLink key={index} source={source} />)}
      </div>
      {Boolean(update.error) && <ErrorNotice error={update.error} />}
    </div>
    <Toolbar>
      <AddToAgendaButton
        meetingId={meetingId}
        agendaKey={text(action.agenda_key)}
        agendaText={text(action.agenda_text, description)}
        itemKind="action"
        itemId={id(action)}
        inAgenda={action.in_agenda === true}
      />
    </Toolbar>
  </article>;
}

function DecisionChangeRow({ meetingId, change }: { meetingId: string; change: RecordData }) {
  const previous = object(change.previous);
  const current = change.current ? object(change.current) : null;
  const changeKind = text(change.change_kind);
  const badgeText = changeKind === 'linked' ? 'Superseded' : changeKind === 'status_changed' ? humanize(change.relation || 'changed') : 'Changed';
  const prevSources = array(previous.sources);
  const currSources = current ? array(current.sources) : [];
  return <article className={styles.resumeChange}>
    <div className={styles.resumeChangeHead}>
      <Badge tone="warning">{badgeText}</Badge>
      <AddToAgendaButton
        meetingId={meetingId}
        agendaKey={text(change.agenda_key)}
        agendaText={text(change.agenda_text)}
        itemKind="decision"
        itemId={id(current ?? previous)}
        inAgenda={change.in_agenda === true}
      />
    </div>
    <div className={styles.conflictCompare}>
      <section>
        <h4>Previous</h4>
        <strong>{text(previous.title)}</strong>
        {Boolean(previous.description) && <p>{text(previous.description)}</p>}
        <div className={styles.taskMeta}>
          {Boolean(previous.status) && <span>{humanize(previous.status)}</span>}
          {Boolean(previous.owner) && <span>{text(previous.owner)}</span>}
          {Boolean(previous.date) && <span>{text(previous.date)}</span>}
          {prevSources.map((source, index) => <SourceLink key={index} source={source} />)}
        </div>
      </section>
      {current && <section>
        <h4>Current</h4>
        <strong>{text(current.title)}</strong>
        {Boolean(current.description) && <p>{text(current.description)}</p>}
        <div className={styles.taskMeta}>
          {Boolean(current.status) && <span>{humanize(current.status)}</span>}
          {Boolean(current.owner) && <span>{text(current.owner)}</span>}
          {Boolean(current.date) && <span>{text(current.date)}</span>}
          {currSources.map((source, index) => <SourceLink key={index} source={source} />)}
        </div>
      </section>}
    </div>
  </article>;
}

function ResumeQuestionRow({ meetingId, question }: { meetingId: string; question: RecordData }) {
  const questionText = text(question.text);
  const sources = array(question.sources);
  return <article className={styles.actionRow}>
    <div>
      <strong>{questionText}</strong>
      <div className={styles.taskMeta}>
        {sources.map((source, index) => <SourceLink key={index} source={source} />)}
      </div>
    </div>
    <Toolbar>
      <AddToAgendaButton
        meetingId={meetingId}
        agendaKey={text(question.agenda_key)}
        agendaText={text(question.agenda_text, questionText)}
        itemKind="question"
        itemId={id(question)}
        inAgenda={question.in_agenda === true}
      />
    </Toolbar>
  </article>;
}

export function ResumeMeeting({ meeting }: { meeting: RecordData }) {
  const meetingId = id(meeting);
  const [selectedPreviousId, setSelectedPreviousId] = useState('');
  const payload: RecordData = selectedPreviousId
    ? { meeting_id: meetingId, previous_meeting_id: selectedPreviousId }
    : { meeting_id: meetingId };
  const query = useResource('resume.get', payload);

  return <Panel title="Resume from last meeting">
    <AsyncView query={query}>{(data) => {
      const mode = text(data.mode, 'none');
      const previous = data.previous_meeting ? object(data.previous_meeting) : null;
      const seriesMeetings = array(data.series_meetings);
      const availableMeetings = array(data.available_meetings);
      const unresolved = array(data.unresolved_actions);
      const changedDecisions = array(data.changed_decisions);
      const recentDecisions = array(data.recent_decisions);
      const openQuestions = array(data.open_questions);
      const hasContext = Boolean(previous);
      const hasAnyItems = unresolved.length > 0 || changedDecisions.length > 0 || recentDecisions.length > 0 || openQuestions.length > 0;
      const pickerValue = selectedPreviousId || (mode === 'manual' && previous ? id(previous) : '');

      return <div className={styles.resume}>
        <div className={styles.resumeHeader}>
          {previous && <div className={styles.taskMeta}>
            <span>Previous meeting</span>
            <Link to="/meeting/$meetingId" params={{ meetingId: id(previous) }}>{text(previous.title, 'Untitled')}</Link>
            {Boolean(previous.started_at ?? previous.created_at) && <span>{date(previous.started_at ?? previous.created_at)}</span>}
            {seriesMeetings.length > 1 && <span>{seriesMeetings.length} in series</span>}
          </div>}
          {availableMeetings.length > 0 && (
            <div className={styles.resumePicker}>
              <FieldInput
                field={{
                  name: 'previous_meeting',
                  label: mode === 'series' ? 'Compare with another meeting' : 'Previous meeting',
                  type: 'select',
                  options: [
                    { value: '', label: mode === 'series' ? 'Use calendar series' : 'Choose a previous meeting' },
                    ...availableMeetings.map((row) => ({
                      value: id(row),
                      label: `${text(row.title, 'Untitled')} (${date(row.started_at ?? row.created_at)})`,
                    })),
                  ],
                }}
                value={pickerValue}
                onChange={(value) => setSelectedPreviousId(text(value))}
              />
            </div>
          )}
        </div>

        {!hasContext && (
          availableMeetings.length === 0
            ? <Empty title="No previous meetings yet" />
            : <Notice>No calendar series linked. Choose a previous meeting to review open actions, decisions and questions.</Notice>
        )}

        {hasContext && !hasAnyItems && (
          <Empty title="Nothing left open from the previous meeting" />
        )}

        {hasContext && hasAnyItems && <>
          <section className={styles.resumeSection}>
            <h3>Open actions ({unresolved.length})</h3>
            {unresolved.length === 0
              ? <p className={styles.resumeEmpty}>No open actions</p>
              : unresolved.map((action) => <ResumeActionRow key={id(action)} meetingId={meetingId} action={action} />)}
          </section>

          <section className={styles.resumeSection}>
            <h3>Changed decisions ({changedDecisions.length})</h3>
            {changedDecisions.length === 0
              ? <p className={styles.resumeEmpty}>No known decision changes</p>
              : changedDecisions.map((change) => <DecisionChangeRow key={id(change)} meetingId={meetingId} change={change} />)}
            {recentDecisions.length > 0 && <details className={styles.disclosure}>
              <summary>Decisions from last meeting ({recentDecisions.length})</summary>
              {recentDecisions.map((decision) => <article key={id(decision)} className={styles.actionRow}>
                <div>
                  <strong>{text(decision.title)}</strong>
                  {Boolean(decision.description) && <p>{text(decision.description)}</p>}
                  <div className={styles.taskMeta}>
                    {Boolean(decision.owner) && <span>{text(decision.owner)}</span>}
                    {Boolean(decision.date) && <span>{text(decision.date)}</span>}
                    {array(decision.sources).map((source, index) => <SourceLink key={index} source={source} />)}
                  </div>
                </div>
              </article>)}
            </details>}
          </section>

          <section className={styles.resumeSection}>
            <h3>Open questions ({openQuestions.length})</h3>
            {openQuestions.length === 0
              ? <p className={styles.resumeEmpty}>No open questions</p>
              : openQuestions.map((question) => <ResumeQuestionRow key={id(question)} meetingId={meetingId} question={question} />)}
          </section>
        </>}
      </div>;
    }}</AsyncView>
  </Panel>;
}
