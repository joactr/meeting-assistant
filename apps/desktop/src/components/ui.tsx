import { createContext, useContext, useEffect, useId, useRef, useState, type FormEvent, type ReactNode } from 'react';
import * as Dialog from '@radix-ui/react-dialog';
import * as Tabs from '@radix-ui/react-tabs';
import { X } from 'lucide-react';
import type { UseQueryResult } from '@tanstack/react-query';
import { ApplicationError, nativeAvailable } from '../lib/bridge';
import { useCommand, useNativeResource } from '../lib/queries';
import { updatePreferences } from '../lib/preferences';
import { useInterface } from '../lib/ui-store';
import { item, object, pretty, safeParse, text, type Json, type Payload, type RecordData } from '../lib/data';
import styles from './ui.module.css';

/** Class names for plain `<button>`s: default buttons are secondary (ink outline); these give the primary, quiet or danger look. */
export const buttonClass = { primary: styles.primary, quiet: styles.quiet, danger: styles.dangerButton };
/** True inside a dialog: a form there owns the screen's one primary action; on a page its submit stays secondary. */
const InDialog = createContext<{ close: () => void } | null>(null);

/** The top nav already names the page, so the h1 is visually hidden (still read aloud) unless `showTitle`; actions sit in a slim right-aligned row. */
export function PageHeader({ title, children, showTitle = false }: { title: string; children?: ReactNode; showTitle?: boolean }) {
  return <header className={`${styles.pageHeader} ${showTitle ? '' : styles.compactHeader}`}><h1 className={showTitle ? undefined : 'sr-only'}>{title}</h1>{(showTitle || children) && <div className={styles.toolbar}>{children}</div>}</header>;
}

export function Panel({ title, children, actions }: { title?: string; children: ReactNode; actions?: ReactNode }) {
  return <section className={styles.panel}>{(title || actions) && <header className={styles.panelHeader}><h2>{title}</h2><div className={styles.toolbar}>{actions}</div></header>}{children}</section>;
}

export function Toolbar({ children }: { children: ReactNode }) { return <div className={styles.toolbar}>{children}</div>; }
export function Grid({ children }: { children: ReactNode }) { return <div className={styles.grid}>{children}</div>; }
export function Badge({ children, tone = 'neutral' }: { children: ReactNode; tone?: 'neutral' | 'success' | 'warning' | 'danger' }) { return <span className={`${styles.badge} ${styles[tone]}`}>{children}</span>; }
export function Empty({ title = 'Nothing here yet', children }: { title?: string; children?: ReactNode }) { return <div className={styles.empty}><strong>{title}</strong>{children}</div>; }
export function Notice({ children, danger = false }: { children: ReactNode; danger?: boolean }) { return <div role={danger ? 'alert' : 'status'} className={`${styles.notice} ${danger ? styles.danger : ''}`}>{children}</div>; }

function isConflictError(error: unknown): boolean {
  const failure = error instanceof ApplicationError ? error : new ApplicationError(error);
  return failure.code.includes('conflict') || failure.code.includes('revision');
}

export function ErrorNotice({ error, retry, reload, children }: { error: unknown; retry?: () => void; reload?: () => void; children?: ReactNode }) {
  const failure = error instanceof ApplicationError ? error : new ApplicationError(error);
  const conflict = isConflictError(failure);
  const details = Object.entries(failure.details).filter(([, value]) => value !== null && value !== '');
  return <div role="alert" className={`${styles.notice} ${styles.danger}`}><strong>{conflict ? 'Changed elsewhere. Your changes have not been discarded.' : 'Something went wrong'}</strong><p>{failure.message}</p>{(details.length > 0 || failure.traceId) && <details className={styles.details}><summary>Technical details</summary>{details.map(([key, value]) => <small key={key}>{key.replaceAll('_', ' ')}: {typeof value === 'string' ? value : JSON.stringify(value)}</small>)}{failure.traceId && <small>Trace: {failure.traceId}</small>}</details>}{children}{conflict && reload && <button type="button" onClick={reload}>Reload saved values</button>}{!conflict && retry && <button type="button" onClick={retry}>Try again</button>}</div>;
}

export function AsyncView({ query, children, empty, isEmpty = false }: { query: Pick<UseQueryResult<RecordData>, 'isPending' | 'isError' | 'error' | 'data' | 'isFetching'> & { refetch: () => unknown; isFetchNextPageError?: boolean }; children: (data: RecordData) => ReactNode; empty?: ReactNode; isEmpty?: boolean }) {
  if (!nativeAvailable()) return <Empty title="Desktop connection unavailable" />;
  if (query.isPending && query.data === undefined) return <div className={styles.loading} role="status">Loading…</div>;
  if (query.isError && query.data === undefined) return <ErrorNotice error={query.error} retry={() => { void query.refetch(); }} />;
  const showError = query.isError && !query.isFetchNextPageError;
  if (isEmpty) return <>{showError && <ErrorNotice error={query.error} retry={() => { void query.refetch(); }} />}{empty ?? <Empty />}</>;
  return <div className={styles.view}>{showError && <ErrorNotice error={query.error} retry={() => { void query.refetch(); }} />}{children(query.data ?? {})}</div>;
}

/** What to refocus when a dialog closes: the opener, or the menu trigger when the opener was a menu item that unmounts. */
function openerOf(): HTMLElement | null {
  const active = document.activeElement;
  if (!(active instanceof HTMLElement) || active === document.body) return null;
  const menu = active.closest('[role=menu]');
  if (!menu) return active;
  return (menu.id ? document.querySelector<HTMLElement>(`[aria-controls="${menu.id}"]`) : null) ?? document.querySelector<HTMLElement>('[aria-expanded=true]') ?? active;
}

export function Modal({ trigger, title, description, children, open, onOpenChange }: { trigger?: ReactNode; title: string; description?: string; children: ReactNode; open?: boolean; onOpenChange?: (open: boolean) => void }) {
  const [own, setOwn] = useState(false);
  const isOpen = open ?? own;
  const setOpen = (value: boolean): void => { if (open === undefined) setOwn(value); onOpenChange?.(value); };
  const opener = useRef<HTMLElement | null>(null);
  const wasOpen = useRef(false);
  if (isOpen && !wasOpen.current) opener.current = openerOf();
  wasOpen.current = isOpen;
  const restoreFocus = (event: Event): void => {
    const target = opener.current;
    if (target?.isConnected) { event.preventDefault(); target.focus(); }
  };
  return <Dialog.Root open={isOpen} onOpenChange={setOpen}>{trigger && <Dialog.Trigger asChild>{trigger}</Dialog.Trigger>}<Dialog.Portal><Dialog.Overlay className={styles.overlay} /><Dialog.Content className={styles.modal} onCloseAutoFocus={restoreFocus} {...(description ? {} : { 'aria-describedby': undefined })}><div className={styles.modalBody}><Dialog.Title>{title}</Dialog.Title>{description && <Dialog.Description className={styles.description}>{description}</Dialog.Description>}<InDialog.Provider value={{ close: () => setOpen(false) }}>{children}</InDialog.Provider></div><Dialog.Close className={styles.close} aria-label="Close dialog"><X size={18} aria-hidden="true" /></Dialog.Close></Dialog.Content></Dialog.Portal></Dialog.Root>;
}

export function TabSet({ tabs, value, onValueChange, label = 'Workspace panels' }: { tabs: { label: string; badge?: ReactNode; content: ReactNode }[]; value?: string; onValueChange?: (value: string) => void; label?: string }) {
  const key = tabs.map((tab) => tab.label).join('|');
  const preferences = useNativeResource('native_preferences_get');
  const persisted = text(object(object(preferences.data?.preferences ?? preferences.data).selected_tabs)[key]);
  const [local, setLocal] = useState(value ?? tabs[0]?.label ?? '');
  const [saveError, setSaveError] = useState<unknown>();
  // Restore the saved tab once, before the user picks one. Later refetches (window focus, other saves) can carry an
  // older tab than the click still being saved; applying them bounced the user back to the previous tab.
  const restored = useRef(false);
  useEffect(() => {
    if (restored.current || !persisted || value !== undefined) return;
    restored.current = true;
    if (tabs.some((tab) => tab.label === persisted)) {
      setLocal(persisted);
      onValueChange?.(persisted);
    }
  }, [persisted]);
  const change = (next: string): void => {
    restored.current = true;
    const previous = value ?? local;
    setLocal(next);
    onValueChange?.(next);
    if (nativeAvailable()) void updatePreferences({ selected_tabs: { [key]: next } }).catch((error: unknown) => {
      setLocal(previous);
      onValueChange?.(previous);
      setSaveError(error);
    });
  };
  return <Tabs.Root className={styles.tabSet} value={value ?? local} onValueChange={change}>{Boolean(saveError) && <ErrorNotice error={saveError} />}<Tabs.List className={styles.tabs} aria-label={label}>{tabs.map((tab) => <Tabs.Trigger key={tab.label} value={tab.label}>{tab.label}{tab.badge}</Tabs.Trigger>)}</Tabs.List>{tabs.map((tab) => <Tabs.Content className={styles.tabContent} tabIndex={-1} key={tab.label} value={tab.label}>{tab.content}</Tabs.Content>)}</Tabs.Root>;
}

export interface Field {
  name: string;
  label: string;
  type?: 'text' | 'textarea' | 'number' | 'select' | 'checkbox' | 'date' | 'datetime-local' | 'time' | 'json';
  value?: Json;
  required?: boolean;
  options?: { value: string; label: string }[];
  min?: number;
  max?: number;
  advanced?: boolean;
  /** Free-text suggestions shown as a native datalist. */
  suggestions?: string[];
  /** Grey the field out while the form's current values make it irrelevant (e.g. a toggle is off). */
  disabledWhen?: (values: Payload) => boolean;
}

export function FieldInput({ field, value, onChange, disabled = false }: { field: Field; value: Json; onChange: (value: Json) => void; disabled?: boolean }) {
  const inputId = useId();
  const props = { id: inputId, name: field.name, required: field.required, disabled, list: field.suggestions ? `${inputId}-list` : undefined };
  return <div className={styles.field}><label htmlFor={inputId}>{field.label}{field.required && <span aria-hidden="true"> *</span>}</label>{field.type === 'checkbox' ? <input {...props} type="checkbox" checked={value === true || value === 1} onChange={(event) => onChange(event.target.checked)} /> : field.type === 'select' ? <select {...props} value={text(value)} onChange={(event) => onChange(event.target.value)}>{field.options?.map((option) => <option key={option.value} value={option.value}>{option.label}</option>)}</select> : field.type === 'textarea' || field.type === 'json' ? <textarea {...props} rows={field.type === 'json' ? 7 : 3} spellCheck={field.type !== 'json'} value={text(value)} onChange={(event) => onChange(event.target.value)} /> : <input {...props} type={field.type ?? 'text'} step={field.type === 'number' ? 'any' : undefined} min={field.min} max={field.max} value={text(value)} onChange={(event) => onChange(field.type === 'number' && event.target.value !== '' ? Number(event.target.value) : event.target.value)} />}{field.suggestions && <datalist id={`${inputId}-list`}>{field.suggestions.map((name) => <option key={name} value={name} />)}</datalist>}</div>;
}

const fieldDefaults = (fields: Field[]): Payload => Object.fromEntries(fields.map((field) => [field.name, field.type === 'json' ? pretty(field.value ?? {}) : field.value ?? (field.type === 'checkbox' ? false : '')]));

function resultRevision(result: RecordData): number | undefined {
  const direct = result.revision;
  if (typeof direct === 'number') return direct;
  const nested = item(result).revision;
  return typeof nested === 'number' ? nested : undefined;
}

export function CommandForm({ operation, fields, fixed = {}, submit = 'Save changes', onSuccess, confirm, children, mapPayload, danger = false, syncKey, draftKey, extraActions, onValuesChange }: { operation: string; fields: Field[]; fixed?: Payload; submit?: string; onSuccess?: (result: RecordData) => void; confirm?: string; children?: ReactNode; mapPayload?: (payload: Payload) => Payload; danger?: boolean; syncKey?: string; draftKey?: string; extraActions?: ReactNode | ((state: { pending: boolean }) => ReactNode); onValuesChange?: (values: Payload) => void }) {
  const command = useCommand(operation);
  const dialog = useContext(InDialog);
  const initialDraft = useRef(draftKey ? useInterface.getState().settingsDrafts[draftKey] : undefined);
  const [values, setValues] = useState<Payload>(() => initialDraft.current ? { ...fieldDefaults(fields), ...initialDraft.current.values } : fieldDefaults(fields));
  const [dirty, setDirty] = useState(() => Boolean(initialDraft.current));
  const [remoteChanged, setRemoteChanged] = useState(() => Boolean(initialDraft.current && (initialDraft.current.remoteChanged || (syncKey !== undefined && initialDraft.current.baseSyncKey !== undefined && initialDraft.current.baseSyncKey !== syncKey))));
  const lastSyncKey = useRef(syncKey);
  const editVersion = useRef(0);
  const frozenRevision = useRef<Json | undefined>(initialDraft.current?.baseRevision !== undefined ? initialDraft.current.baseRevision : fixed.expected_revision);
  const seededRevision = useRef<number | undefined>(undefined);
  const ownSavedRevision = useRef<number | undefined>(undefined);
  const hasRevision = fixed.expected_revision !== undefined;
  const syncUnchanged = syncKey !== undefined && syncKey === lastSyncKey.current;
  // When syncKey is provided and this group's own content has not changed remotely (and no
  // same-group conflict is unresolved), track the latest workspace revision unless we already
  // seeded a newer one from our own save.
  if (!dirty) {
    if (seededRevision.current !== undefined) {
      if (typeof fixed.expected_revision === 'number' && fixed.expected_revision >= seededRevision.current) {
        seededRevision.current = undefined;
        frozenRevision.current = fixed.expected_revision;
      } else {
        frozenRevision.current = seededRevision.current;
      }
    } else {
      frozenRevision.current = fixed.expected_revision;
    }
  } else if (syncUnchanged && !remoteChanged && hasRevision) {
    const incoming = fixed.expected_revision;
    if (typeof incoming === 'number' && (typeof frozenRevision.current !== 'number' || incoming > frozenRevision.current)) {
      frozenRevision.current = incoming;
    }
  }
  useEffect(() => {
    if (syncKey === undefined || syncKey === lastSyncKey.current) return;
    lastSyncKey.current = syncKey;
    if (ownSavedRevision.current !== undefined && fixed.expected_revision === ownSavedRevision.current) {
      ownSavedRevision.current = undefined;
      if (!dirty) setValues(fieldDefaults(fields));
      setRemoteChanged(false);
      return;
    }
    ownSavedRevision.current = undefined;
    if (dirty) {
      setRemoteChanged(true);
      if (draftKey) {
        const existing = useInterface.getState().settingsDrafts[draftKey];
        if (existing) useInterface.getState().setSettingsDraft(draftKey, { ...existing, remoteChanged: true });
      }
    } else {
      setValues(fieldDefaults(fields));
      setRemoteChanged(false);
    }
  }, [syncKey, dirty, fixed.expected_revision, draftKey]);
  const [localError, setLocalError] = useState<unknown>();
  const [confirmed, setConfirmed] = useState(false);
  const submitValues = (revisionOverride?: Json): void => {
    if (command.isPending) return;
    setLocalError(undefined);
    const submittedVersion = editVersion.current;
    try {
      const payload: Payload = { ...fixed };
      const expectedRev = revisionOverride !== undefined ? revisionOverride : (frozenRevision.current ?? fixed.expected_revision);
      if (hasRevision && expectedRev !== undefined) payload.expected_revision = expectedRev;
      for (const field of fields) {
        const value = values[field.name] ?? null;
        payload[field.name] = field.type === 'json' ? safeParse(text(value)) : value === '' && !field.required ? null : value;
      }
      let outgoing = mapPayload ? mapPayload(payload) : payload;
      if (operation === 'entity.create' || operation === 'entity.update') {
        const { collection, id: entityId, expected_revision, ...data } = outgoing;
        outgoing = { collection: collection ?? '', ...(entityId ? { id: entityId } : {}), ...(expected_revision != null ? { expected_revision } : {}), data };
      }
      command.mutate(outgoing, {
        onSuccess: (result) => {
          if (editVersion.current === submittedVersion) {
            setDirty(false);
            if (draftKey) useInterface.getState().clearSettingsDraft(draftKey);
          }
          setRemoteChanged(false);
          const nextRev = resultRevision(result);
          if (nextRev !== undefined) {
            seededRevision.current = nextRev;
            frozenRevision.current = nextRev;
            ownSavedRevision.current = nextRev;
          } else {
            seededRevision.current = undefined;
            frozenRevision.current = fixed.expected_revision;
            ownSavedRevision.current = undefined;
          }
          if (onSuccess) onSuccess(result);
          else dialog?.close();
        },
      });
    } catch (error) { setLocalError(error); }
  };
  const submitForm = (event: FormEvent): void => {
    event.preventDefault();
    submitValues();
  };
  const reloadSaved = (): void => {
    editVersion.current += 1;
    seededRevision.current = undefined;
    ownSavedRevision.current = undefined;
    frozenRevision.current = fixed.expected_revision;
    setValues(fieldDefaults(fields));
    setDirty(false);
    setRemoteChanged(false);
    setLocalError(undefined);
    if (draftKey) useInterface.getState().clearSettingsDraft(draftKey);
    command.reset();
  };
  const input = (field: Field) => <FieldInput key={field.name} field={field} value={values[field.name] ?? null} disabled={command.isPending || (field.disabledWhen?.(values) ?? false)} onChange={(value) => {
    editVersion.current += 1;
    const next = { ...values, [field.name]: value };
    setValues(next);
    setDirty(true);
    onValuesChange?.(next);
    if (draftKey) {
      const existing = useInterface.getState().settingsDrafts[draftKey];
      useInterface.getState().setSettingsDraft(draftKey, {
        values: next,
        baseSyncKey: existing?.baseSyncKey ?? syncKey,
        baseRevision: existing?.baseRevision ?? frozenRevision.current ?? fixed.expected_revision,
        remoteChanged,
      });
    }
    command.reset();
  }} />;
  const submitButton = <button className={danger ? styles.dangerButton : dialog ? styles.primary : undefined} disabled={command.isPending || !nativeAvailable() || (!!confirm && !confirmed)} type="submit">{command.isPending ? 'Working…' : submit}</button>;
  const renderedExtraActions = typeof extraActions === 'function' ? extraActions({ pending: command.isPending }) : extraActions;
  return <form className={styles.form} onSubmit={submitForm}>{draftKey && dirty && <Badge tone="warning">Unsaved changes</Badge>}{remoteChanged && <Notice danger>These settings changed elsewhere. Your unsaved edits are kept.<Toolbar><button type="button" disabled={command.isPending} onClick={reloadSaved}>Use saved settings</button><button type="button" disabled={command.isPending || !nativeAvailable() || (!!confirm && !confirmed)} onClick={() => submitValues(fixed.expected_revision)}>Replace saved settings</button></Toolbar></Notice>}{fields.filter((field) => !field.advanced).map(input)}{fields.some((field) => field.advanced) && <details className={styles.details}><summary>More options</summary><div className={styles.form}>{fields.filter((field) => field.advanced).map(input)}</div></details>}{children}{confirm && <label className={styles.check}><input type="checkbox" checked={confirmed} onChange={(event) => setConfirmed(event.target.checked)} required />{confirm}</label>}{Boolean(command.error || localError) && <ErrorNotice error={command.error ?? localError} retry={() => submitValues()} reload={syncKey !== undefined ? reloadSaved : undefined} />}{command.isSuccess && <Notice>Saved.</Notice>}{renderedExtraActions ? <Toolbar>{submitButton}{renderedExtraActions}</Toolbar> : submitButton}</form>;
}
export function CommandButton({ operation, payload = {}, children, danger = false, disabled = false, onSuccess }: { operation: string; payload?: Payload; children: ReactNode; danger?: boolean; disabled?: boolean; onSuccess?: (result: RecordData) => void }) {
  const command = useCommand(operation);
  return <span className={styles.command}><button type="button" className={danger ? styles.dangerButton : undefined} disabled={disabled || command.isPending || !nativeAvailable()} onClick={() => command.mutate(payload, { onSuccess })}>{command.isPending ? 'Working…' : children}</button>{command.error && <ErrorNotice error={command.error} />}</span>;
}

/** Open state that is either owned locally or driven by a parent (for example an overflow menu item). */
export function useOpenState(open?: boolean, onOpenChange?: (open: boolean) => void): { open: boolean; setOpen: (open: boolean) => void; controlled: boolean } {
  const [own, setOwn] = useState(false);
  const controlled = open !== undefined;
  return { open: controlled ? open : own, setOpen: (value) => { if (controlled) onOpenChange?.(value); else setOwn(value); }, controlled };
}

export function ConfirmCommand({ trigger, title, message, operation, payload, onSuccess, open: controlledOpen, onOpenChange }: { trigger: string; title: string; message: string; operation: string; payload: Payload; onSuccess?: (result: RecordData) => void; open?: boolean; onOpenChange?: (open: boolean) => void }) {
  const { open, setOpen, controlled } = useOpenState(controlledOpen, onOpenChange);
  return <Modal open={open} onOpenChange={setOpen} trigger={controlled ? undefined : <button className={styles.dangerButton}>{trigger}</button>} title={title} description={message}><CommandForm operation={operation} fixed={{ ...payload, confirm: true }} fields={[]} submit={trigger.replace(/…$/, '')} danger confirm="I understand." onSuccess={(result) => { setOpen(false); onSuccess?.(result); }} /></Modal>;
}

export function Details({ value, title = 'Details' }: { value: unknown; title?: string }) {
  const data = object(value);
  if (Object.values(data).every((entry) => entry == null || entry === '' || (Array.isArray(entry) && entry.length === 0))) return null;
  return <details className={styles.details}><summary>{title}</summary><pre>{pretty(data)}</pre></details>;
}

export function EditResource({ operation, row, fields, fixed = {}, label = 'Edit', open: controlledOpen, onOpenChange, mapPayload }: { operation: string; row: RecordData; fields: Field[]; fixed?: Payload; label?: string; open?: boolean; onOpenChange?: (open: boolean) => void; mapPayload?: (payload: Payload) => Payload }) {
  const { open, setOpen, controlled } = useOpenState(controlledOpen, onOpenChange);
  // Revision the form was filled from; a refetch while the dialog is open must not bump it.
  const revisionAtOpen = useRef(row.revision ?? 1);
  if (!open) revisionAtOpen.current = row.revision ?? 1;
  return <Modal open={open} onOpenChange={setOpen} trigger={controlled ? undefined : <button>{label}</button>} title={label}><CommandForm operation={operation} fixed={{ id: row.id ?? '', expected_revision: revisionAtOpen.current, ...fixed }} fields={fields.map((field) => ({ ...field, value: row[field.name] ?? field.value }))} mapPayload={mapPayload} onSuccess={() => setOpen(false)} /></Modal>;
}
