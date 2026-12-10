"""Cohere Transcribe 2 / 2 Nano (transformers cohere_asr_v2) on CPU or CUDA; native word timings."""

from pathlib import Path

import numpy as np
from meeting_assistant.infrastructure.workers.runtime import PCMGrant, serve

LANGUAGES = {
    "ar",
    "de",
    "el",
    "en",
    "es",
    "fr",
    "it",
    "ja",
    "ko",
    "nl",
    "pl",
    "pt",
    "vi",
    "zh",
}


class CohereRuntime:
    def __init__(self, model_directory: Path, options: dict):
        import torch
        from transformers import AutoModelForSpeechSeq2Seq, AutoProcessor

        device = options.get("device", "cpu")
        if device not in ("cpu", "cuda"):
            raise ValueError(f"Unsupported Cohere device: {device}")
        if device == "cuda" and not torch.cuda.is_available():
            raise ValueError("Cohere CUDA requested but no NVIDIA GPU is available")
        self.device = device
        try:
            torch.set_num_threads(max(1, int(options.get("num_threads", 4))))
        except (TypeError, ValueError, RuntimeError):
            pass
        self.torch = torch
        self.processor = AutoProcessor.from_pretrained(str(model_directory), local_files_only=True)
        self.model = AutoModelForSpeechSeq2Seq.from_pretrained(
            str(model_directory),
            local_files_only=True,
            dtype=torch.float16 if device == "cuda" else torch.float32,
        )
        if device == "cuda":
            self.model.to("cuda")
        self.model.eval()

    def capabilities(self):
        return {
            "streaming": {"native": False, "interim": False},
            "timestamps": {"token": False, "word": True},
            "vocabulary": {"mode": "none", "update_policy": "unsupported"},
            "confidence": False,
            "diarization": False,
        }

    def _hypothesis(self, payload, origin, end_ms, text, words, language):
        return {
            "hypotheses": [
                {
                    "provider_stream_id": payload.get("stream_id", "cohere"),
                    "provider_result_id": payload.get("chunk_id", "file"),
                    "revision": 0,
                    "is_final": True,
                    "start_ms": origin,
                    "end_ms": end_ms,
                    "text": text,
                    "detected_language": None,
                    "confidence": None,
                    "timing_provenance": "native_word" if words else "chunk_only",
                    "words": words,
                    "speaker_spans": [],
                    "provider_metadata": {"requested_language": language},
                }
            ]
        }

    def run(self, operation, payload, cancelled):
        if operation not in {"transcribe", "transcribe_file"} or payload.get("vocabulary"):
            raise ValueError("Cohere Transcribe does not accept vocabulary biasing")
        language = payload.get("language")
        if language is not None and language not in LANGUAGES:
            raise ValueError(f"Unsupported Cohere Transcribe language: {language}")
        with PCMGrant(payload) as pcm:
            if pcm.rate != 16000:
                raise ValueError("Cohere Transcribe requires 16 kHz PCM")
            samples = np.frombuffer(pcm.view, dtype="<f4").copy()
            origin = int(payload.get("origin_ms", 0))
            end_ms = origin + pcm.frames * 1000 // pcm.rate
            if samples.size == 0:
                return self._hypothesis(payload, origin, end_ms, "", [], language)
            inputs = self.processor.apply_transcription_request(samples, language=language)
            inputs = inputs.to(self.device, dtype=self.model.dtype)
            with self.torch.inference_mode():
                outputs = self.model.generate(**inputs, return_alignment_logits=True)
            if cancelled.is_set():
                raise InterruptedError()
            chunk_index = inputs["audio_chunk_index"]
            texts = self.processor.decode(
                outputs.sequences, skip_special_tokens=True, audio_chunk_index=chunk_index
            )
            text = texts[0] if isinstance(texts, list) else texts
            words = []
            try:
                aligned = self.processor.align_word_timestamps(
                    text,
                    outputs.alignment_logits,
                    inputs["attention_mask"],
                    language=language,
                    audio_chunk_index=chunk_index,
                )
                if isinstance(aligned, list):
                    aligned = aligned[0] if aligned else {}
                for chunk in aligned.get("chunks", []):
                    start, end = chunk["timestamp"]
                    words.append(
                        {
                            "text": chunk["text"],
                            "start_ms": origin + round(start * 1000),
                            "end_ms": origin + round(end * 1000),
                            "confidence": None,
                            "speaker": None,
                        }
                    )
            except Exception:
                words = []
            del samples
            return self._hypothesis(payload, origin, end_ms, text, words, language)

    def close(self):
        self.model = None
        self.processor = None


if __name__ == "__main__":
    serve(CohereRuntime, "cohere")
