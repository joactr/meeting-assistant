import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { ProjectsPage } from '../src/features/projects';

const invoke = vi.hoisted(() => vi.fn());
vi.mock('@tauri-apps/api/core', () => ({ invoke }));
vi.mock('@tanstack/react-router', () => ({
  Link: ({ children }: { children: unknown }) => children,
  useNavigate: () => vi.fn(),
}));

describe('projects briefings and manual digest regressions', () => {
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
  });

  it('renders project memory summary and resolved briefing result, and submits unified kind + human_agenda', async () => {
    const calls: Array<{ op: string; payload: Record<string, unknown> }> = [];
    invoke.mockImplementation(
      async (_command: string, args: { command?: { operation_id?: string; payload?: Record<string, unknown> } }) => {
        const op = args?.command?.operation_id ?? '';
        const payload = args?.command?.payload ?? {};
        calls.push({ op, payload });
        if (op === 'projects.list') {
          return { items: [{ id: 'p1', name: 'Alpha', revision: 1 }] };
        }
        if (op === 'entity.list' && payload.collection === 'memory_segments') {
          return {
            items: [
              {
                id: 'mem-1',
                project_id: 'p1',
                meeting_id: 'm1',
                summary: 'Key project decision: launch in Lisbon',
                stale: 0,
              },
            ],
          };
        }
        if (op === 'entity.list' && payload.collection === 'briefings') {
          return {
            items: [
              {
                id: 'b1',
                project_id: 'p1',
                meeting_id: 'm1',
                kind: 'post',
                result_id: 'res-1',
                stale: 0,
              },
            ],
          };
        }
        if (op === 'analysis.read' && payload.id === 'res-1') {
          return {
            item: {
              id: 'res-1',
              kind: 'briefings',
              payload: {
                sections: [
                  {
                    heading: 'What changed',
                    body: 'Contract signing moved from Friday to Monday.',
                    source_refs: [],
                  },
                ],
                warnings: [],
              },
            },
          };
        }
        if (op === 'meetings.list') {
          return { items: [{ id: 'm1', title: 'Weekly Sync', project_id: 'p1', state: 'complete' }] };
        }
        if (op === 'analysis.generate') {
          return { item: { id: 'b2', kind: payload.kind, result_id: 'res-2' } };
        }
        return { items: [] };
      },
    );

    const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
    const user = userEvent.setup();
    render(
      <QueryClientProvider client={client}>
        <ProjectsPage initialProjectId="p1" />
      </QueryClientProvider>,
    );

    await user.click(await screen.findByRole('tab', { name: 'Briefings' }));

    expect(await screen.findByText('Key project decision: launch in Lisbon')).toBeInTheDocument();
    expect(await screen.findByText('What changed')).toBeInTheDocument();
    expect(await screen.findByText('Contract signing moved from Friday to Monday.')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: 'Generate briefing…' }));
    await user.click(await screen.findByRole('combobox', { name: 'Meeting' }));
    await user.click(await screen.findByRole('option', { name: 'Weekly Sync' }));
    await user.selectOptions(screen.getByLabelText('Briefing'), 'post');
    fireEvent.change(screen.getByLabelText('Agenda'), { target: { value: 'Review Lisbon contract' } });
    await user.click(screen.getByRole('button', { name: 'Generate' }));

    await waitFor(() => {
      const generateCall = calls.find((entry) => entry.op === 'analysis.generate');
      expect(generateCall).toBeDefined();
      expect(generateCall?.payload.task).toBe('briefings');
      expect(generateCall?.payload.kind).toBe('post');
      expect(generateCall?.payload.human_agenda).toBe('Review Lisbon contract');
      expect(generateCall?.payload.meeting_id).toBe('m1');
    });
  });

  it('sends manual digest.run with fresh idempotency keys across clicks', async () => {
    const digestCalls: Array<Record<string, unknown>> = [];
    invoke.mockImplementation(
      async (_command: string, args: { command?: { operation_id?: string; payload?: Record<string, unknown> } }) => {
        const op = args?.command?.operation_id ?? '';
        const payload = args?.command?.payload ?? {};
        if (op === 'projects.list') {
          return { items: [{ id: 'p1', name: 'Alpha', revision: 1 }] };
        }
        if (op === 'digest.schedule.get') {
          return { item: { id: 'p1', project_id: 'p1', enabled: false, weekday: 4, time: '16:00', timezone: 'UTC', revision: 0 } };
        }
        if (op === 'digest.run') {
          digestCalls.push(payload);
          return { item: { id: `run-${digestCalls.length}`, state: 'generated', manual: true } };
        }
        return { items: [] };
      },
    );

    const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
    const user = userEvent.setup();
    render(
      <QueryClientProvider client={client}>
        <ProjectsPage initialProjectId="p1" />
      </QueryClientProvider>,
    );

    await user.click(await screen.findByRole('tab', { name: 'Digests' }));
    const button = await screen.findByRole('button', { name: 'Generate now' });
    await user.click(button);
    await waitFor(() => expect(digestCalls).toHaveLength(1));
    await user.click(button);
    await waitFor(() => expect(digestCalls).toHaveLength(2));

    for (const call of digestCalls) expect(call).toMatchObject({ manual: true, idempotency_key: expect.any(String) });
    expect(new Set(digestCalls.map((call) => call.idempotency_key)).size).toBe(2);
  });
});
