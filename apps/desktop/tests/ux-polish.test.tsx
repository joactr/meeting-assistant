import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { RouterProvider } from '@tanstack/react-router';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { router } from '../src/app/router';
import { ProjectsPage } from '../src/features/projects';
import { date, when } from '../src/lib/data';
import { useInterface } from '../src/lib/ui-store';

const invoke = vi.hoisted(() => vi.fn());
const listen = vi.hoisted(() => vi.fn(async (_name: string, _cb: (event: { payload: Record<string, unknown> }) => void) => () => undefined));
vi.mock('@tauri-apps/api/core', () => ({ invoke }));
vi.mock('@tauri-apps/api/event', () => ({ listen }));

function makeClient() {
  return new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
}

describe('UX polish improvements', () => {
  beforeEach(() => {
    Object.defineProperty(window, '__TAURI_INTERNALS__', { value: {}, configurable: true });
    if (typeof globalThis.ResizeObserver === 'undefined') {
      globalThis.ResizeObserver = class {
        observe() {}
        unobserve() {}
        disconnect() {}
      };
    }
    invoke.mockReset();
    listen.mockReset();
    listen.mockImplementation(async () => () => undefined);
    useInterface.setState({ shortcutsOpen: false });
  });

  describe('date() formatting', () => {
    it('formats timestamps compactly without seconds like when()', () => {
      const now = new Date(2026, 9, 28, 15, 0, 0);
      const todayStamp = new Date(2026, 9, 28, 14, 55, 44).toISOString();
      const yesterdayStamp = new Date(2026, 9, 27, 9, 10, 33).toISOString();
      const olderStamp = new Date(2025, 0, 5, 18, 30, 59).toISOString();

      const formattedToday = date(todayStamp, now);
      expect(formattedToday).toBe(when(todayStamp, now));
      expect(formattedToday).toMatch(/^Today /);
      expect(formattedToday).not.toMatch(/:\d{2}:\d{2}/);

      const formattedYesterday = date(yesterdayStamp, now);
      expect(formattedYesterday).toBe(when(yesterdayStamp, now));
      expect(formattedYesterday).toMatch(/^Yesterday /);
      expect(formattedYesterday).not.toMatch(/:\d{2}:\d{2}/);

      const formattedOlder = date(olderStamp, now);
      expect(formattedOlder).toBe(when(olderStamp, now));
      expect(formattedOlder).toContain('2025');
      expect(formattedOlder).not.toMatch(/:\d{2}:\d{2}/);
    });

    it('handles empty and unparseable values', () => {
      expect(date(null)).toBe('Not set');
      expect(date(undefined)).toBe('Not set');
      expect(date('')).toBe('Not set');
      expect(date('not-a-date')).toBe('not-a-date');
    });
  });

  describe('Keyboard shortcuts dialog', () => {
    it('shows Ctrl+, instead of Ctrl+Comma and updated Ctrl+Shift+M label', async () => {
      invoke.mockImplementation(async (_command: string, args?: { command?: { operation_id?: string } }) => {
        const op = args?.command?.operation_id;
        if (op === 'workspace.get') return { item: { capabilities: { capture: true } } };
        if (op === 'setup.status') return { asr_ready: true, llm_ready: true };
        return { items: [] };
      });
      await router.navigate({ to: '/' });
      useInterface.setState({ shortcutsOpen: true });

      const client = makeClient();
      render(<QueryClientProvider client={client}><RouterProvider router={router} /></QueryClientProvider>);

      const dialog = await screen.findByRole('dialog', { name: 'Keyboard shortcuts' });
      expect(dialog).toHaveTextContent(/Ctrl\+,|⌘,/);
      expect(dialog).not.toHaveTextContent('Comma');
      expect(dialog).toHaveTextContent('Start meeting, or ask to stop recording');
      expect(dialog).toHaveTextContent(/Ctrl\+Shift\+M|⌘Shift\+M/);
      expect(dialog.querySelectorAll('dl')).toHaveLength(3);
    });
  });

  describe('Projects briefings and digests empty states', () => {
    it('shows No briefings yet and No digest runs yet when empty', async () => {
      const user = userEvent.setup();
      invoke.mockImplementation(async (_command: string, args?: { command?: { operation_id?: string } }) => {
        const op = args?.command?.operation_id;
        if (op === 'projects.list') {
          return { items: [{ id: 'proj-1', name: 'Alpha', revision: 1 }] };
        }
        if (op === 'digest.schedule.get') {
          return { item: { revision: 1, enabled: false, weekday: 4, time: '16:00', timezone: 'UTC' } };
        }
        return { items: [] };
      });

      const client = makeClient();
      render(<QueryClientProvider client={client}><ProjectsPage /></QueryClientProvider>);

      const projectSelect = await screen.findByLabelText('Project');
      await user.selectOptions(projectSelect, 'proj-1');

      await user.click(screen.getByRole('tab', { name: 'Briefings' }));
      expect(await screen.findByText('No briefings yet')).toBeInTheDocument();

      await user.click(screen.getByRole('tab', { name: 'Digests' }));
      await user.click(await screen.findByRole('tab', { name: 'Run history' }));
      await waitFor(() => {
        expect(screen.getByText('No digest runs yet')).toBeInTheDocument();
      });
    });
  });
});
