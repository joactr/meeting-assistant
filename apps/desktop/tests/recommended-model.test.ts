import { expect, it } from 'vitest';
import { recommendedAsr } from '../src/features/providers';
import type { RecordData } from '../src/lib/data';

const catalog = (gpu: boolean): RecordData[] => [
  { id: 'parakeet-tdt-v3-int8' },
  { id: 'tinyasr-en-es-it-pt' },
  { id: 'whisper-large-v3-turbo', gpu },
];

it.each([
  ['a suitable GPU wins on any computer', true, { hardwareConcurrency: 4, deviceMemory: 4 }, 'whisper-large-v3-turbo'],
  ['few threads', false, { hardwareConcurrency: 4, deviceMemory: 8 }, 'tinyasr-en-es-it-pt'],
  ['little memory', false, { hardwareConcurrency: 8, deviceMemory: 4 }, 'tinyasr-en-es-it-pt'],
  ['an ordinary computer', false, { hardwareConcurrency: 8, deviceMemory: 8 }, 'parakeet-tdt-v3-int8'],
  ['unknown memory', false, { hardwareConcurrency: 8 }, 'parakeet-tdt-v3-int8'],
])('recommends a model for %s', (_name, gpu, device, expected) => {
  expect(recommendedAsr(catalog(gpu), device)?.id).toBe(expected);
});
