import { useState } from 'react';
import { Link, useNavigate } from '@tanstack/react-router';
import { useMutation } from '@tanstack/react-query';
import { nativeAvailable, nativeRequest, request } from '../lib/bridge';
import { useCommand, useResource } from '../lib/queries';
import { array, date, id, item, items, label, object, revision, text, type RecordData } from '../lib/data';
import { AsyncView, Badge, buttonClass, CommandButton, CommandForm, ConfirmCommand, Details, EditResource, Empty, ErrorNotice, FieldInput, Modal, Notice, Panel, TabSet, Toolbar } from '../components/ui';
import { SecureSecret } from './providers';
import styles from './workspace.module.css';

const lines = (value: unknown): string[] => text(value).split('\n').map((line) => line.trim()).filter(Boolean);
/** datetime-local value (the user's local time) as the UTC instant the engine requires. */
const isoInstant = (value: unknown): string => new Date(text(value)).toISOString();

/** The authorization waits for the browser; Cancel shows only while it does. */
function AuthorizeCalendar({ provider, onAuthorized }: { provider: string; onAuthorized: (result: RecordData) => void }) {
  const authorize = useCommand('calendar.connection.authorize');
  const [clientId, setClientId] = useState('');
  const [tenant, setTenant] = useState('common');
  return <form className={styles.settingsForm} onSubmit={(event) => { event.preventDefault(); authorize.mutate({ provider, client_id: clientId, ...(provider === 'microsoft' ? { tenant: tenant || null } : {}) }, { onSuccess: onAuthorized }); }}>
    <FieldInput field={{ name: 'client_id', label: 'Client ID', required: true }} value={clientId} onChange={(value) => setClientId(text(value))} />
    {provider === 'microsoft' && <FieldInput field={{ name: 'tenant', label: 'Tenant' }} value={tenant} onChange={(value) => setTenant(text(value))} />}
    {Boolean(authorize.error) && <ErrorNotice error={authorize.error} />}
    <Toolbar><button className={buttonClass.primary} type="submit" disabled={authorize.isPending || !nativeAvailable()}>{authorize.isPending ? 'Working…' : 'Authorize in browser'}</button>{authorize.isPending && <button type="button" onClick={() => { void nativeRequest('oauth_cancel').catch(() => undefined); }}>Cancel authorization</button>}</Toolbar>
  </form>;
}

export function CalendarSettings() {
  const connections = useResource('calendar.connection.list');
  const events = useResource('calendar.events');
  const [authorized, setAuthorized] = useState<RecordData | null>(null);
  const [provider, setProvider] = useState('google');
  return <><Panel title="Calendar"><Modal trigger={<button>Connect calendar…</button>} title="Connect calendar"><FieldInput field={{ name: 'provider', label: 'Provider', type: 'select', options: [{ value: 'google', label: 'Google Calendar' }, { value: 'microsoft', label: 'Microsoft Calendar' }] }} value={provider} onChange={(value) => setProvider(text(value))} /><AuthorizeCalendar provider={provider} onAuthorized={setAuthorized} />{authorized && <><Notice>Authorized. Choose calendars below.</Notice><CommandForm operation="calendar.connection.save" fixed={{ provider, secret_ref: authorized.secret_ref ?? item(authorized).secret_ref ?? '', client_id: authorized.client_id ?? '' }} fields={[{ name: 'client_id', label: 'Client ID', required: true }, { name: 'calendar_ids', label: 'Calendar IDs (JSON array)', type: 'json', value: [], required: true }, { name: 'timezone', label: 'Timezone', value: Intl.DateTimeFormat().resolvedOptions().timeZone, required: true }, { name: 'reminders_enabled', label: 'Reminders', type: 'checkbox', value: false }, { name: 'reminder_minutes', label: 'Minutes before event', type: 'number', value: 5, min: 0, max: 1440 }, { name: 'project_mapping', label: 'Project mapping (JSON)', type: 'json', value: {} }]} /></>}</Modal><AsyncView query={connections}>{(data) => items(data).length === 0 ? <Empty title="No calendars connected" /> : items(data).map((row) => <CalendarConnection key={id(row)} row={row} />)}</AsyncView></Panel><Panel title="Events" actions={<Modal trigger={<button>Add event</button>} title="Add event"><CommandForm operation="calendar.manual.save" mapPayload={(payload) => ({ ...payload, start: isoInstant(payload.start), end: isoInstant(payload.end), attendees: lines(payload.attendees) })} fields={[{ name: 'title', label: 'Title', required: true }, { name: 'start', label: 'Start', type: 'datetime-local', required: true }, { name: 'end', label: 'End', type: 'datetime-local', required: true }, { name: 'timezone', label: 'Timezone', value: Intl.DateTimeFormat().resolvedOptions().timeZone, required: true }, { name: 'attendees', label: 'Attendees (one email per line)', type: 'textarea' }, { name: 'series_id', label: 'Series ID (optional)' }]} submit="Save" /></Modal>}><AsyncView query={events}>{(data) => items(data).length === 0 ? <Empty title="No events" /> : items(data).map((event) => <article className={styles.listRow} key={id(event)}><div><strong>{label(event)}</strong><p>{date(event.start)}, {text(event.original_timezone)}</p><SeriesMeetings event={event} />{event.cancelled === true && <Badge>Cancelled</Badge>}</div><PrepareEvent event={event} /></article>)}</AsyncView></Panel></>;
}

function CalendarConnection({ row }: { row: RecordData }) {
  const [calendars, setCalendars] = useState<RecordData | null>(null);
  return <article className={styles.actionRow}><div><strong>{text(row.provider)} calendar</strong><p>{row.enabled === false ? 'Disconnected' : 'Connected'}, {text(row.timezone)}</p><Details value={row} title="Details" /></div><Toolbar><CommandButton operation="calendar.calendars" payload={{ connection_id: id(row) }} onSuccess={setCalendars}>List calendars</CommandButton><CommandButton operation="calendar.sync" payload={{ connection_id: id(row) }}>Sync</CommandButton><EditResource operation="calendar.connection.save" row={row} label="Edit" fields={[{ name: 'provider', label: 'Provider', value: row.provider, required: true }, { name: 'client_id', label: 'Client ID', value: row.client_id }, { name: 'calendar_ids', label: 'Calendar IDs (JSON array)', type: 'json' }, { name: 'timezone', label: 'Timezone' }, { name: 'reminders_enabled', label: 'Reminders', type: 'checkbox' }, { name: 'reminder_minutes', label: 'Minutes before event', type: 'number', min: 0, max: 1440 }, { name: 'project_mapping', label: 'Project mapping (JSON)', type: 'json' }]} /><DisconnectConnection row={row} operation="calendar.connection.disconnect" /></Toolbar>{calendars && <Details value={calendars} title="Details" />}</article>;
}

export function SeriesMeetings({ event }: { event: RecordData }) {
  const list = array(event.prior_meetings);
  if (!list.length) return null;
  return <div className={styles.taskMeta}>
    <span>Previous in series</span>
    {list.slice(0, 3).map((meeting) => <Link key={id(meeting)} className={styles.citation} to="/meeting/$meetingId" params={{ meetingId: id(meeting) }}>{label(meeting)}</Link>)}
  </div>;
}

export function PrepareEvent({ event }: { event: RecordData }) {
  const [open, setOpen] = useState(false);
  const [preparation, setPreparation] = useState<RecordData | null>(null);
  const navigate = useNavigate();
  const select = useMutation({ mutationFn: () => request('calendar.select', { id: id(event) }), onSuccess: setPreparation });
  const projects = useResource('projects.list');
  const projectOptions = [{ value: '', label: 'No project' }, ...items(projects.data).filter((project) => !project.archived_at).map((project) => ({ value: id(project), label: label(project) }))];
  const draft = object(preparation?.draft);
  return <Modal open={open} onOpenChange={setOpen} trigger={<button disabled={event.cancelled === true} onClick={() => select.mutate()}>Prepare meeting</button>} title="Prepare meeting">
    {select.isPending && <Notice>Loading…</Notice>}
    {select.error && <ErrorNotice error={select.error} retry={() => select.mutate()} />}
    {preparation && <>
      <SeriesMeetings event={preparation} />
      <CommandForm
        operation="meetings.create"
        fixed={draft}
        fields={[
          { name: 'title', label: 'Meeting title', value: draft.title ?? label(event), required: true },
          { name: 'project_id', label: 'Project', type: 'select', options: projectOptions, value: draft.project_id ?? '' },
        ]}
        submit="Create"
        onSuccess={(result) => { setOpen(false); void navigate({ to: '/meeting/$meetingId', params: { meetingId: id(item(result)) } }); }}
      />
      <Details value={preparation} title="Details" />
    </>}
  </Modal>;
}

export function IntegrationSettings() {
  return <TabSet tabs={[{ label: 'GitHub', content: <GitHubSettings /> }, { label: 'Slack and email', content: <DeliverySettings /> }]} />;
}

function GitHubSettings() {
  const connections = useResource('github.connection.list');
  const [auth, setAuth] = useState<RecordData | null>(null);
  const [secretRef, setSecretRef] = useState('');
  const [device, setDevice] = useState<RecordData | null>(null);
  return <Panel title="GitHub"><Toolbar><Modal trigger={<button>Connect GitHub…</button>} title="Connect GitHub"><CommandForm operation="github.auth.begin" fields={[{ name: 'client_id', label: 'Client ID', required: true }]} submit="Start" onSuccess={(result) => { setDevice(item(result)); if (result.secret_ref || item(result).secret_ref) setAuth(item(result)); }} />{device && <><Details title="Details" value={device} /><CommandButton operation="github.auth.poll" payload={{ flow_id: device.flow_id ?? device.id ?? '' }} onSuccess={(result) => { setDevice(item(result)); if (item(result).secret_ref) setAuth(item(result)); }}>Check authorization</CommandButton><CommandButton operation="github.auth.cancel" payload={{ flow_id: device.flow_id ?? device.id ?? '' }}>Cancel</CommandButton></>}{auth && <CommandForm operation="github.connection.save" fixed={{ secret_ref: auth.secret_ref ?? '', credential_kind: 'device' }} mapPayload={(payload) => ({ ...payload, repositories: lines(payload.repositories) })} fields={[{ name: 'client_id', label: 'Client ID', required: true }, { name: 'repositories', label: 'Repositories (one owner/name per line)', type: 'textarea', required: true }]} submit="Save" />}</Modal><Modal trigger={<button>Use access token…</button>} title="Use access token"><SecureSecret label="GitHub token" onStored={setSecretRef} /><CommandForm operation="github.connection.save" fixed={{ secret_ref: secretRef, credential_kind: 'pat' }} mapPayload={(payload) => ({ ...payload, repositories: lines(payload.repositories) })} fields={[{ name: 'api_origin', label: 'API URL', value: 'https://api.github.com', required: true }, { name: 'repositories', label: 'Repositories (one owner/name per line)', type: 'textarea', required: true }]} submit="Save" /></Modal></Toolbar><AsyncView query={connections}>{(data) => items(data).length === 0 ? <Empty title="GitHub not connected" /> : items(data).map((row) => <article key={id(row)} className={styles.actionRow}><div><strong>{text(row.api_origin, 'https://api.github.com')}</strong><p>{Array.isArray(row.repositories) ? row.repositories.map((repo) => text(repo)).join(', ') : ''}</p><Details value={row} title="Details" /></div><Toolbar><CommandButton operation="github.repositories" payload={{ connection_id: id(row) }} onSuccess={(result) => setDevice(result)}>List repositories</CommandButton><DisconnectConnection row={row} operation="github.connection.disconnect" /></Toolbar></article>)}</AsyncView>{device && <Details title="Details" value={device} />}</Panel>;
}

function DeliverySettings() {
  const [secretRef, setSecretRef] = useState('');
  const [receipt, setReceipt] = useState<RecordData | null>(null);
  const destinations = useResource('delivery.list');
  const projects = useResource('projects.list');
  return <Panel title="Delivery"><SecureSecret label="Slack webhook URL or SMTP credentials (JSON)" onStored={setSecretRef} /><CommandForm operation="delivery.configure" fixed={{ secret_ref: secretRef }} mapPayload={(payload) => ({ ...payload, recipients: lines(payload.recipients) })} fields={[{ name: 'transport', label: 'Type', type: 'select', value: 'slack', options: [{ value: 'slack', label: 'Slack' }, { value: 'smtp', label: 'Email (SMTP)' }] }, { name: 'project_id', label: 'Project', type: 'select', required: true, options: [{ value: '', label: 'Choose project' }, ...items(projects.data).filter((project) => !project.archived_at).map((project) => ({ value: id(project), label: label(project) }))] }, { name: 'destination', label: 'Slack channel or SMTP host', required: true }, { name: 'recipients', label: 'Recipients (one email per line, SMTP only)', type: 'textarea' }, { name: 'enabled', label: 'Enabled', type: 'checkbox', value: true }]} submit="Save" /><AsyncView query={destinations}>{(data) => items(data).length === 0 ? <Empty title="No destinations" /> : items(data).map((row) => <article key={id(row)} className={styles.actionRow}><div><strong>{text(row.destination)}</strong><Badge>{text(row.transport)}</Badge><Details value={row} title="Details" /></div><CommandButton operation="delivery.test" payload={{ id: id(row), reviewed: true }} onSuccess={setReceipt}>Send test</CommandButton></article>)}</AsyncView>{receipt && <Details title="Details" value={receipt} />}</Panel>;
}

function DisconnectConnection({ row, operation }: { row: RecordData; operation: string }) {
  const [receipt, setReceipt] = useState<RecordData | null>(null);
  const [error, setError] = useState<unknown>();
  const revocation = object(receipt?.revocation);
  return <div>
    <ConfirmCommand trigger="Disconnect" title="Disconnect?" message="Deletes the saved credentials on this device. Calendar events and issues stay." operation={operation} payload={{ id: id(row), expected_revision: revision(row) }} onSuccess={setReceipt} />
    {receipt && <><Notice>Local credentials removed. Provider access: {text(revocation.provider_revocation, 'not confirmed')}.</Notice><Details title="Details" value={receipt} />{Boolean(revocation.manage_url) && <button onClick={() => { void nativeRequest('external_open', { url: text(revocation.manage_url) }).catch(setError); }}>Manage access</button>}</>}
    {Boolean(error) && <ErrorNotice error={error} />}
  </div>;
}
