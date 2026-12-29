import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { UpdateChecksPrompt } from '../src/app/router';
import { useInterface } from '../src/lib/ui-store';

const invoke = vi.hoisted(() => vi.fn());
vi.mock('@tauri-apps/api/core', () => ({ invoke }));
vi.mock('@tauri-apps/api/event', () => ({ listen: vi.fn(async () => () => undefined) }));

const title = 'Check for updates automatically?';
type Saved = { updates: { consent: boolean; privacy_mode: boolean; channel: string }; selected_tabs: Record<string, string> };
let saved: Saved;

function open(consent: boolean, extra: { privacy_mode?: boolean; selected_tabs?: Record<string, string> } = {}) {
  saved = { updates: { consent, privacy_mode: extra.privacy_mode ?? false, channel: 'stable' }, selected_tabs: extra.selected_tabs ?? {} };
  const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  return render(<QueryClientProvider client={client}><UpdateChecksPrompt /></QueryClientProvider>);
}

const checked = (): boolean => invoke.mock.calls.some(([command]) => command === 'update_check');

describe('asking whether to check for updates', () => {
  beforeEach(() => {
    Object.defineProperty(window, '__TAURI_INTERNALS__', { value: {}, configurable: true });
    useInterface.setState({ getStartedOpen: false });
    invoke.mockReset();
    invoke.mockImplementation(async (command: string, args?: { preferences?: Saved }) => {
      if (command === 'native_preferences_set') saved = args!.preferences!;
      return command === 'update_check' ? { state: 'current' } : saved;
    });
  });

  it('turns checks on and checks immediately', async () => {
    open(false);
    await userEvent.click(await screen.findByRole('button', { name: 'Turn on' }));
    await waitFor(() => expect(checked()).toBe(true));
    expect(saved.updates).toEqual({ consent: true, privacy_mode: false, channel: 'stable' });
    await waitFor(() => expect(screen.queryByText(title)).not.toBeInTheDocument());
  });

  it('keeps checks off without asking again on the next start', async () => {
    const first = open(false);
    await userEvent.click(await screen.findByRole('button', { name: 'Keep off' }));
    await waitFor(() => expect(screen.queryByText(title)).not.toBeInTheDocument());
    expect(checked()).toBe(false);
    expect(saved.updates.consent).toBe(false);
    first.unmount();
    invoke.mockClear();
    open(saved.updates.consent, { selected_tabs: saved.selected_tabs });
    await waitFor(() => expect(invoke).toHaveBeenCalledWith('native_preferences_get', {}));
    await Promise.resolve();
    expect(screen.queryByText(title)).not.toBeInTheDocument();
  });

  it.each([['checks are already on', true, false], ['privacy mode is on', false, true]])('does not ask when %s', async (_name, consent, privacy_mode) => {
    open(consent, { privacy_mode });
    await waitFor(() => expect(invoke).toHaveBeenCalledWith('native_preferences_get', {}));
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(screen.queryByText(title)).not.toBeInTheDocument();
  });
});
