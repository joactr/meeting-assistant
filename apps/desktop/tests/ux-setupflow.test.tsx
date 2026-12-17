import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { GetStarted, LlmSetup, ModelDownloadBanner, consentHost } from '../src/features/providers';

const invoke = vi.hoisted(() => vi.fn());
const listen = vi.hoisted(() => vi.fn(async () => () => undefined));
vi.mock('@tauri-apps/api/core', () => ({ invoke }));
vi.mock('@tauri-apps/api/event', () => ({ listen }));

function makeClient() {
  return new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
}

describe('SetupFlow UX improvements (F1, F2, M9)', () => {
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
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('F1: exposes Cancel for in-flight download, Retry cancels then restarts, and shows top-bar progress when closed', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const calls: Array<{ op: string; payload: Record<string, unknown> }> = [];
    let downloadState: Record<string, unknown> | undefined = { state: 'downloading', done: 50 * 1024 * 1024, total: 100 * 1024 * 1024 };

    invoke.mockImplementation(async (_command: string, args: { command?: { operation_id?: string; payload?: Record<string, unknown> } }) => {
      const op = args?.command?.operation_id ?? '';
      const payload = args?.command?.payload ?? {};
      calls.push({ op, payload });
      if (op === 'setup.status') return { asr_ready: false, llm_ready: false, ollama: { available: false, models: [] } };
      if (op === 'catalog.list') {
        return {
          items: [
            {
              id: 'parakeet-tdt-v3-int8',
              name: 'Parakeet v3',
              role: 'asr',
              installed: false,
              bytes: 100 * 1024 * 1024,
              ...(downloadState ? { download: downloadState } : {}),
            },
          ],
        };
      }
      if (op === 'catalog.cancel_download') {
        downloadState = undefined;
        return { cancelled: true, id: payload.id };
      }
      if (op === 'catalog.download') {
        downloadState = { state: 'downloading', done: 0, total: 100 * 1024 * 1024 };
        return { started: true, id: payload.id };
      }
      if (op === 'providers.descriptors') return { items: [{ id: 'ollama', roles: ['llm'] }] };
      return { items: [] };
    });

    const onOpenChange = vi.fn();
    const client = makeClient();
    const { rerender } = render(
      <QueryClientProvider client={client}>
        <ModelDownloadBanner hidden={true} onOpen={() => onOpenChange(true)} />
        <GetStarted open={true} onOpenChange={onOpenChange} />
      </QueryClientProvider>,
    );

    // While downloading inside GetStarted, Cancel is visible and close button says "Continue in background".
    expect(await screen.findByRole('button', { name: 'Cancel' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Continue in background' })).toBeInTheDocument();
    expect(screen.queryByTestId('model-download-banner')).not.toBeInTheDocument();

    // Closing the dialog reveals the top-bar progress banner with progress and Cancel.
    rerender(
      <QueryClientProvider client={client}>
        <ModelDownloadBanner hidden={false} onOpen={() => onOpenChange(true)} />
        <GetStarted open={false} onOpenChange={onOpenChange} />
      </QueryClientProvider>,
    );
    const banner = await screen.findByTestId('model-download-banner');
    expect(banner).toHaveTextContent(/Downloading Parakeet v3 50%/i);

    // Reopen dialog, let download stall for 60s, then click Retry -> cancels first, then restarts.
    rerender(
      <QueryClientProvider client={client}>
        <ModelDownloadBanner hidden={true} onOpen={() => onOpenChange(true)} />
        <GetStarted open={true} onOpenChange={onOpenChange} />
      </QueryClientProvider>,
    );
    await screen.findByRole('button', { name: 'Cancel' });
    await act(async () => {
      vi.advanceTimersByTime(61_000);
    });

    const retryBtn = await screen.findByRole('button', { name: 'Retry' });
    fireEvent.click(retryBtn);

    await waitFor(() => {
      const cancelIdx = calls.findIndex((c) => c.op === 'catalog.cancel_download');
      const downloadIdx = calls.findIndex((c) => c.op === 'catalog.download');
      expect(cancelIdx).toBeGreaterThanOrEqual(0);
      expect(downloadIdx).toBeGreaterThan(cancelIdx);
    });
  });

  it('F2: treats Ollama *cloud models as remote, asks consent, and saves with accepted_destination', async () => {
    expect(consentHost('ollama', '', 'llama3.2:latest')).toBe('');
    expect(consentHost('ollama', '', 'deepseek-v3.1:671b-cloud')).toBe('Ollama cloud');
    expect(consentHost('ollama', '', 'gpt-oss:120b:cloud')).toBe('Ollama cloud');

    const savedPayloads: Array<Record<string, unknown>> = [];
    invoke.mockImplementation(async (_command: string, args: { command?: { operation_id?: string; payload?: Record<string, unknown> } }) => {
      const op = args?.command?.operation_id ?? '';
      const payload = args?.command?.payload ?? {};
      if (op === 'providers.descriptors') return { items: [{ id: 'ollama', roles: ['llm'] }] };
      if (op === 'setup.status') return { asr_ready: true, llm_ready: false, ollama: { available: true, models: ['deepseek-v3.1:671b-cloud', 'llama3.2:latest'] } };
      if (op === 'setup.models') return { items: [{ id: 'deepseek-v3.1:671b-cloud' }, { id: 'llama3.2:latest' }] };
      if (op === 'setup.llm') {
        savedPayloads.push(payload);
        return { connection_id: 'c1', profile_id: 'p1' };
      }
      return { items: [] };
    });

    const client = makeClient();
    render(<QueryClientProvider client={client}><LlmSetup /></QueryClientProvider>);

    const modelInput = await screen.findByLabelText(/Model/i);
    fireEvent.change(modelInput, { target: { value: 'deepseek-v3.1:671b-cloud' } });

    const consentCheckbox = await screen.findByLabelText(/Send meeting data to Ollama cloud/i);
    const saveButton = screen.getByRole('button', { name: 'Save' });
    expect(saveButton).toBeDisabled();

    fireEvent.click(consentCheckbox);
    expect(saveButton).toBeEnabled();
    fireEvent.click(saveButton);

    await waitFor(() => expect(savedPayloads).toHaveLength(1));
    expect(savedPayloads[0]).toMatchObject({
      adapter: 'ollama',
      model: 'deepseek-v3.1:671b-cloud',
      accepted_destination: true,
    });
  });

  it('M9: offers Use another provider when Ollama has models, uses one readiness-based close button, and has no duplicate heading', async () => {
    let asrReady = false;
    invoke.mockImplementation(async (_command: string, args: { command?: { operation_id?: string } }) => {
      const op = args?.command?.operation_id ?? '';
      if (op === 'setup.status') {
        return {
          asr_ready: asrReady,
          llm_ready: false,
          ollama: { available: true, models: ['llama3.2:latest'] },
        };
      }
      if (op === 'catalog.list') {
        return { items: [{ id: 'parakeet-tdt-v3-int8', name: 'Parakeet v3', role: 'asr', installed: asrReady, bytes: 50 * 1024 * 1024 }] };
      }
      if (op === 'providers.descriptors') {
        return { items: [{ id: 'ollama', roles: ['llm'] }, { id: 'openai', roles: ['llm'] }] };
      }
      return { items: [] };
    });

    const client = makeClient();
    const { rerender } = render(
      <QueryClientProvider client={client}>
        <GetStarted open={true} onOpenChange={() => undefined} />
      </QueryClientProvider>,
    );

    // Only one close button: "Skip for now" when ASR is not ready; no first-meeting step yet.
    expect(await screen.findByRole('button', { name: 'Skip for now' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Close' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Start your first meeting' })).not.toBeInTheDocument();

    // Summaries section is explicitly optional and has no duplicate heading.
    expect(screen.getByRole('heading', { name: 'Summaries (optional)' })).toBeInTheDocument();
    expect(screen.queryByText(/AI for summaries/i)).not.toBeInTheDocument();

    // Even with Ollama models present, "Use another provider" switches to the full provider form.
    const otherBtn = await screen.findByRole('button', { name: 'Use another provider' });
    fireEvent.click(otherBtn);
    expect(await screen.findByLabelText(/Provider/i)).toBeInTheDocument();

    // When ASR becomes ready, the close button reads "Close" and the first meeting is offered.
    asrReady = true;
    await act(async () => {
      await client.invalidateQueries({ queryKey: ['engine', 'setup.status'] });
    });
    rerender(
      <QueryClientProvider client={client}>
        <GetStarted open={true} onOpenChange={() => undefined} />
      </QueryClientProvider>,
    );
    expect(await screen.findByRole('button', { name: 'Close' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Start your first meeting' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Skip for now' })).not.toBeInTheDocument();
  });

  it('reviews the model and missing runtime together before accepting a download', async () => {
    invoke.mockImplementation(async (_command: string, args: { command?: { operation_id?: string } }) => {
      const op = args?.command?.operation_id ?? '';
      if (op === 'setup.status') {
        return {
          asr_ready: false,
          llm_ready: false,
          ollama: { available: false, models: [] },
        };
      }
      if (op === 'catalog.list') {
        return {
          items: [
            {
              id: 'whisper-large-v3-turbo',
              role: 'asr',
              installed: false,
              gpu: true,
              runtime_id: 'runtime-whisper-cuda-windows-x86_64',
              files: [{ path: 'model.bin', bytes: 1547 * 1024 * 1024 }],
              minimum_resources: { free_disk_bytes: 3094 * 1024 * 1024 },
              license: { spdx: 'MIT', text: 'MIT License text' },
            },
            {
              id: 'parakeet-tdt-v3-int8',
              role: 'asr',
              installed: false,
              gpu: false,
              runtime_id: 'runtime-sherpa-windows-x86_64',
              files: [{ path: 'encoder.onnx', bytes: 640 * 1024 * 1024 }],
              license: { spdx: 'CC-BY-4.0', text: 'CC-BY-4.0 text' },
            },
            {
              id: 'runtime-whisper-cuda-windows-x86_64',
              role: 'runtime',
              files: [{ path: 'whisper-cuda.zip', bytes: 1405 * 1024 * 1024 }],
              minimum_resources: { free_disk_bytes: 6800 * 1024 * 1024 },
              license: { spdx: 'MIT AND LicenseRef-NVIDIA-CUDA-EULA', text: 'Runtime EULA' },
            },
          ],
        };
      }
      if (op === 'providers.descriptors') {
        return { items: [{ id: 'openai', roles: ['llm'] }, { id: 'ollama', roles: ['llm'] }] };
      }
      return { items: [] };
    });

    const client = makeClient();
    render(
      <QueryClientProvider client={client}>
        <GetStarted open={true} onOpenChange={() => undefined} />
      </QueryClientProvider>,
    );

    const review = await screen.findByRole('button', { name: /Review download/ });
    expect(screen.queryByLabelText(/Provider/i)).not.toBeInTheDocument();
    fireEvent.click(review);
    // The review opens in place inside Get started, not in a second dialog.
    expect(screen.getAllByRole('dialog')).toHaveLength(1);
    expect(await screen.findByText('2.9 GiB')).toBeInTheDocument();
    expect(screen.getByText(/^9\.7 GiB while installing/)).toBeInTheDocument();
    expect(screen.getByText(/requires a compatible NVIDIA GPU/i)).toBeInTheDocument();
    const download = screen.getByRole('button', { name: 'Download' });
    expect(download).toBeDisabled();
    fireEvent.click(screen.getByRole('checkbox', { name: /license terms/ }));
    expect(download).toBeEnabled();
  });
});
