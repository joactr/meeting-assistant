import { useCallback, useEffect, useState } from 'react';
import { listen } from '@tauri-apps/api/event';
import { Link, Outlet, createRootRoute, createRoute, createRouter, useBlocker, useNavigate, useRouterState } from '@tanstack/react-router';
import { useMutation, useQueryClient } from '@tanstack/react-query';
import { Keyboard, Plus } from 'lucide-react';
import { nativeAvailable, nativeRequest, subscribeEngine } from '../lib/bridge';
import { flushDrafts } from '../lib/drafts';
import { UPDATE_CHECKS_ANSWERED, updatePreferences } from '../lib/preferences';
import { useNativeResource, useResource } from '../lib/queries';
import { useInterface } from '../lib/ui-store';
import { item, number, object, text, type RecordData } from '../lib/data';
import { buttonClass, Details, ErrorNotice, Modal, Notice, Toolbar } from '../components/ui';
import { LibraryPage, NewMeeting } from '../features/library';
import { MeetingPage } from '../features/meeting';
import { MeetingLocationContext, meetingLocation } from '../features/meeting-location';
import { ProjectsPage } from '../features/projects';
import { FollowupsPage, QuickFind, SearchPage } from '../features/knowledge';
import { validateSearchParams } from '../lib/search-state';
import { SettingsPage } from '../features/settings';
import { GetStarted, ModelDownloadBanner, useGetStarted } from '../features/providers';
import styles from './shell.module.css';

type QuitState = { phase: 'working' } | { phase: 'blocked'; result: RecordData } | { phase: 'error'; error: unknown } | null;

/** Handles the native close request: flush drafts, reserve preservation, and either exit or explain what blocks it. */
function QuitGuard() {
  const [state, setState] = useState<QuitState>(null);
  const attempt = useCallback(async (): Promise<void> => {
    setState({ phase: 'working' });
    try {
      await flushDrafts();
      // With no blockers the native host exits the process here; a returned value means something blocks it.
      setState({ phase: 'blocked', result: await nativeRequest<RecordData>('prepare_exit', { cancel: false }) });
    } catch (error) { setState({ phase: 'error', error }); }
  }, []);
  useEffect(() => {
    if (!nativeAvailable()) return undefined;
    let disposed = false; let cleanup: (() => void) | undefined;
    void listen<{ type?: string }>('engine-event', ({ payload }) => { if (payload.type === 'native.shutdown.requested') void attempt(); })
      .then((unlisten) => { if (disposed) unlisten(); else cleanup = unlisten; });
    return () => { disposed = true; cleanup?.(); };
  }, [attempt]);
  const keepWorking = (): void => { setState(null); void nativeRequest('prepare_exit', { cancel: true }).catch(() => undefined); };
  const busy = state?.phase === 'working';
  return <Modal open={state !== null} onOpenChange={(open) => { if (!open && !busy) keepWorking(); }} title="Quit Meeting Assistant">
    {busy && <Notice>Checking…</Notice>}
    {state?.phase === 'blocked' && <><Notice danger>Stop the active meeting, then try again.</Notice><Details value={state.result} title="Blockers" /></>}
    {state?.phase === 'error' && <><ErrorNotice error={state.error} /><Notice danger>Quitting now can lose active recording audio.</Notice></>}
    <Toolbar>
      <button className={buttonClass.primary} disabled={busy} onClick={keepWorking}>Keep working</button>
      <button disabled={busy} onClick={() => { void attempt(); }}>Try again</button>
      {state?.phase === 'error' && <button onClick={() => { void nativeRequest('force_exit').catch(() => undefined); }}>Quit anyway</button>}
    </Toolbar>
  </Modal>;
}

/** 1.0.0 and 1.0.1 stored update checks as off without asking. Ask once rather than override a possible choice. */
export function UpdateChecksPrompt() {
  const client = useQueryClient();
  const preferences = useNativeResource('native_preferences_get');
  const getStartedOpen = useInterface((state) => state.getStartedOpen);
  const saved = object(preferences.data?.preferences ?? preferences.data);
  const updates = object(saved.updates);
  const answer = useMutation({
    mutationFn: async (consent: boolean) => {
      await updatePreferences({ updates: { consent }, selected_tabs: { [UPDATE_CHECKS_ANSWERED]: 'yes' } });
      // UpdatePrompt shows any result; a failed check is retried by the native schedule.
      if (consent) void nativeRequest('update_check').catch(() => undefined);
    },
    onSuccess: () => client.invalidateQueries({ queryKey: ['native'] }),
  });
  const open = updates.consent === false && updates.privacy_mode !== true && !text(object(saved.selected_tabs)[UPDATE_CHECKS_ANSWERED]) && !getStartedOpen;
  return <Modal open={open} onOpenChange={(next) => { if (!next && !answer.isPending) answer.mutate(false); }} title="Check for updates automatically?" description="The app contacts GitHub when it starts and once a day, and asks before installing. You can change this in Settings.">
    {answer.error && <ErrorNotice error={answer.error} />}
    <Toolbar>
      <button disabled={answer.isPending} onClick={() => answer.mutate(false)}>Keep off</button>
      <button className={buttonClass.primary} disabled={answer.isPending} onClick={() => answer.mutate(true)}>Turn on</button>
    </Toolbar>
  </Modal>;
}

/** Asks once per version when the native host's automatic check finds a signed GitHub release. */
function UpdatePrompt() {
  const [offer, setOffer] = useState<RecordData | null>(null);
  const [dismissed, setDismissed] = useState('');
  const [state, setState] = useState<{ phase: 'working' } | { phase: 'blocked'; result: RecordData } | { phase: 'error'; error: unknown } | null>(null);
  const [progress, setProgress] = useState({ received: 0, total: 0 });
  useEffect(() => {
    if (!nativeAvailable()) return undefined;
    let disposed = false; let cleanup: (() => void) | undefined;
    void listen<{ type?: string; data?: RecordData }>('engine-event', ({ payload }) => {
      if (payload.type === 'native.update' && payload.data?.state === 'available') setOffer(payload.data);
      if (payload.type === 'native.update.progress') setProgress((current) => ({ received: current.received + number(payload.data?.chunk_bytes), total: number(payload.data?.total_bytes, current.total) }));
    }).then((unlisten) => { if (disposed) unlisten(); else cleanup = unlisten; });
    return () => { disposed = true; cleanup?.(); };
  }, []);
  const version = text(offer?.version);
  const later = (): void => { setDismissed(version); setState(null); };
  const install = async (): Promise<void> => {
    setProgress({ received: 0, total: 0 });
    setState({ phase: 'working' });
    try {
      await flushDrafts();
      // On success the installer replaces and restarts the app; any other returned value means it did not.
      const result = await nativeRequest<RecordData>('update_install');
      if (result.state === 'blocked') setState({ phase: 'blocked', result });
      else if (result.state !== 'installing') setState({ phase: 'error', error: new Error('The update did not install.') });
    } catch (error) { setState({ phase: 'error', error }); }
  };
  const busy = state?.phase === 'working';
  // Installing… never outlives a minute without progress.
  useEffect(() => {
    if (!busy) return undefined;
    const timer = window.setTimeout(() => setState({ phase: 'error', error: new Error('The update stopped making progress.') }), 60_000);
    return () => window.clearTimeout(timer);
  }, [busy, progress.received]);
  const percent = progress.total ? Math.round(progress.received / progress.total * 100) : 0;
  return <Modal open={!!offer && version !== dismissed} onOpenChange={(open) => { if (!open && !busy) later(); }} title={`Update available: ${version}`}>
    {!state && <p>You have {text(offer?.current_version)}. Install {version} now? The app will restart.</p>}
    {busy && <Notice>{percent > 0 && percent < 100 ? `Downloading… ${percent}%` : 'Installing…'}</Notice>}
    {state?.phase === 'blocked' && <><Notice danger>Stop the active meeting first.</Notice><Details value={state.result} title="Blockers" /></>}
    {state?.phase === 'error' && <ErrorNotice error={state.error} />}
    <Toolbar>
      <button disabled={busy} onClick={later}>Later</button>
      <button className={buttonClass.primary} disabled={busy} onClick={() => { void install(); }}>{state?.phase === 'error' ? 'Retry' : 'Install and restart'}</button>
    </Toolbar>
  </Modal>;
}

function Shell() {
  const client = useQueryClient();
  const navigate = useNavigate();
  const pathname = useRouterState({ select: (state) => state.location.pathname });
  const shortcutsOpen = useInterface((state) => state.shortcutsOpen);
  const setShortcutsOpen = useInterface((state) => state.setShortcutsOpen);
  const [error, setError] = useState<unknown>();
  const [quickFindOpen, setQuickFindOpen] = useState(false);
  const setup = useResource('setup.status');
  const [started, setStarted] = useGetStarted();
  const workspace = useResource('workspace.status');
  const preferences = useNativeResource('native_preferences_get');
  const savedPreferences = object(preferences.data?.preferences ?? preferences.data);
  useEffect(() => {
    document.documentElement.dataset.theme = text(savedPreferences.theme, 'system');
  }, [savedPreferences.theme]);
  useEffect(() => {
    let disposed = false; let cleanup: (() => void) | undefined;
    void subscribeEngine(client).then((unlisten) => { if (disposed) unlisten(); else cleanup = unlisten; }).catch(setError);
    return () => { disposed = true; cleanup?.(); };
  }, [client]);
  useEffect(() => {
    if (!nativeAvailable()) return undefined;
    let disposed = false; let cleanup: (() => void) | undefined;
    // Native failures with no other place to show: the engine could not restart, preferences were not saved.
    void listen<{ type?: string; data?: RecordData }>('engine-event', ({ payload }) => {
      if (payload.type === 'native.engine.error' || payload.type === 'native.preferences.error') setError(new Error(text(payload.data?.message, 'Something went wrong.')));
    }).then((unlisten) => { if (disposed) unlisten(); else cleanup = unlisten; });
    return () => { disposed = true; cleanup?.(); };
  }, []);
  useBlocker({
    shouldBlockFn: async ({ current, next }) => {
      if (current.pathname === next.pathname) return false;
      try {
        await flushDrafts();
        return false;
      } catch (failure) {
        setError(failure);
        return true;
      }
    },
    enableBeforeUnload: false,
  });
  useEffect(() => {
    const shortcuts = (event: KeyboardEvent): void => {
      const target = event.target as HTMLElement | null;
      const editable = !!target?.closest('input,textarea,select,[contenteditable=true],[role=textbox]');
      const modifier = event.ctrlKey || event.metaKey;
      if (modifier && event.key.toLowerCase() === 'k') {
        event.preventDefault();
        if (pathname === '/search') window.dispatchEvent(new Event('search-focus'));
        else setQuickFindOpen(true);
      }
      else if (modifier && event.key === ',') { event.preventDefault(); void navigate({ to: '/settings' }); }
      else if (modifier && event.shiftKey && event.key.toLowerCase() === 's') { event.preventDefault(); window.dispatchEvent(new Event('meeting-save-minutes')); }
      else if (!editable && modifier && event.shiftKey && event.key.toLowerCase() === 'm') { event.preventDefault(); if (document.querySelector('[data-testid="stop-meeting"]')) window.dispatchEvent(new Event('meeting-stop-request')); else { const button = document.querySelector<HTMLButtonElement>('[data-testid="start-meeting"], [data-testid="new-meeting"]'); button?.click(); } }
      else if (!editable && modifier && event.shiftKey && event.key.toLowerCase() === 'b') { event.preventDefault(); window.dispatchEvent(new Event('meeting-mark-moment')); }
      else if (modifier && !event.shiftKey && event.key.toLowerCase() === 'f' && document.querySelector('[aria-label="Meeting transcript"]')) { event.preventDefault(); window.dispatchEvent(new Event('transcript-find')); }
      else if (!editable && event.key === '?') { event.preventDefault(); setShortcutsOpen(true); }
    };
    window.addEventListener('keydown', shortcuts);
    return () => window.removeEventListener('keydown', shortcuts);
  }, [navigate, pathname, setShortcutsOpen]);
  const navigation = [
    { to: '/' as const, label: 'Library' },
    { to: '/projects' as const, label: 'Projects' },
    { to: '/followups' as const, label: 'Follow-ups' },
    { to: '/search' as const, label: 'Search' },
    { to: '/settings' as const, label: 'Settings' },
  ];
  const captureMissing = nativeAvailable() && workspace.isSuccess && object(item(workspace.data).capabilities).capture !== true;
  const current = (to: string): boolean => to === '/' ? pathname === '/' || pathname.startsWith('/meeting/') : pathname === to || pathname.startsWith(to + '/');
  const mod = navigator.platform.startsWith('Mac') ? '⌘' : 'Ctrl+';
  return <><a className="skip-link" href="#workspace-content">Skip to workspace</a><div className={styles.shell}>
    <header className={styles.bar}>
      <Link className={styles.brand} to="/">Meeting Assistant</Link>
      <nav className={styles.nav} aria-label="Main navigation">{navigation.map((entry) => <Link key={entry.to} to={entry.to} className={`${styles.navLink} ${current(entry.to) ? styles.active : ''}`} aria-current={current(entry.to) ? 'page' : undefined}>{entry.label}</Link>)}</nav>
      <div className={styles.actions}><button type="button" className={styles.iconButton} aria-label="Keyboard shortcuts" title="Keyboard shortcuts" onClick={() => setShortcutsOpen(true)}><Keyboard size={18} aria-hidden="true" /></button><NewMeeting plain={pathname.startsWith('/meeting/') || pathname === '/search'} trigger={<><Plus size={16} aria-hidden="true" /><span className={styles.collapsible}>New meeting</span></>} /></div>
    </header>
    {!nativeAvailable() && <div className={styles.banner} role="status">Recording, providers, files and playback need the desktop app.</div>}
    {captureMissing && <div className={styles.banner} role="status">Recording is unavailable because the capture host did not start.</div>}
    {setup.data?.asr_ready === false && <div className={styles.banner} role="status">Transcription isn't set up yet.<button type="button" onClick={() => setStarted(true)}>Set up transcription</button></div>}
    <ModelDownloadBanner hidden={started} onOpen={() => setStarted(true)} className={styles.banner} />
    <GetStarted open={started} onOpenChange={setStarted} />
    {(workspace.isError || Boolean(error)) && <div className={styles.errors}>{workspace.isError && <ErrorNotice error={workspace.error} retry={() => { void workspace.refetch(); }} />}{Boolean(error) && <ErrorNotice error={error}><button type="button" onClick={() => setError(undefined)}>Dismiss</button></ErrorNotice>}</div>}
    <main id="workspace-content" className={styles.content} tabIndex={-1}><Outlet /></main>
  </div><QuitGuard /><UpdateChecksPrompt /><UpdatePrompt /><QuickFind open={quickFindOpen} onOpenChange={setQuickFindOpen} /><Modal open={shortcutsOpen} onOpenChange={setShortcutsOpen} title="Keyboard shortcuts"><div className={styles.shortcuts}><h3>Anywhere</h3><dl><dt>Quick find (or focus Search)</dt><dd><kbd>{mod}K</kbd></dd><dt>Start meeting, or ask to stop recording</dt><dd><kbd>{mod}Shift+M</kbd></dd><dt>Settings</dt><dd><kbd>{mod},</kbd></dd><dt>This list</dt><dd><kbd>?</kbd></dd></dl><h3>On a meeting page</h3><dl><dt>Mark the last line important</dt><dd><kbd>{mod}Shift+B</kbd></dd><dt>Find in transcript</dt><dd><kbd>{mod}F</kbd>, then Enter / Shift+Enter</dd><dt>Export this meeting</dt><dd><kbd>{mod}Shift+S</kbd></dd></dl><h3>In the transcript</h3><dl><dt>Edit a line</dt><dd>Double-click or Enter, Shift+Enter for a new line</dd><dt>Rename a speaker</dt><dd>Click their name</dd></dl></div></Modal></>;
}

const rootRoute = createRootRoute({ component: Shell });
const libraryRoute = createRoute({ getParentRoute: () => rootRoute, path: '/', component: LibraryPage });
const meetingRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/meeting/$meetingId',
  validateSearch: meetingLocation,
  component: () => {
    const { meetingId } = meetingRoute.useParams();
    const location = meetingRoute.useSearch();
    return <MeetingLocationContext.Provider value={location}>
      <MeetingPage meetingId={meetingId} utteranceId={location.utterance} />
    </MeetingLocationContext.Provider>;
  },
});
const projectsRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/projects',
  validateSearch: (search: Record<string, unknown>): { projectId?: string } => ({
    ...(typeof search.projectId === 'string' && search.projectId ? { projectId: search.projectId } : {}),
  }),
  component: () => {
    const { projectId } = projectsRoute.useSearch();
    return <ProjectsPage initialProjectId={projectId} />;
  },
});
const followupsRoute = createRoute({ getParentRoute: () => rootRoute, path: '/followups', component: FollowupsPage });
const searchRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/search',
  validateSearch: validateSearchParams,
  component: () => {
    const routeSearch = searchRoute.useSearch();
    return <SearchPage routeSearch={routeSearch} />;
  },
});
const settingsRoute = createRoute({ getParentRoute: () => rootRoute, path: '/settings', component: SettingsPage });
export const router = createRouter({ routeTree: rootRoute.addChildren([libraryRoute, meetingRoute, projectsRoute, followupsRoute, searchRoute, settingsRoute]), defaultPreload: 'intent' });
declare module '@tanstack/react-router' { interface Register { router: typeof router; } }
