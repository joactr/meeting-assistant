"""TinyASR (native Rust library through its C API) on CPU; native word timings."""

from __future__ import annotations

import ctypes as C
import gzip
import json
import sys
from pathlib import Path

import numpy as np
from meeting_assistant.infrastructure.workers.runtime import PCMGrant, serve

LIBRARY = {"win32": "tinyasr.dll", "darwin": "libtinyasr.dylib"}.get(sys.platform, "libtinyasr.so")
SIGNATURES = {
    "tinyasr_load": (
        C.c_void_p,
        [C.c_char_p, C.c_size_t, C.c_char_p, C.c_size_t, C.c_char_p, C.c_size_t],
    ),
    "tinyasr_free": (None, [C.c_void_p]),
    "tinyasr_set_threads": (None, [C.c_void_p, C.c_uint32]),
    "tinyasr_lang_count": (C.c_uint32, [C.c_void_p]),
    "tinyasr_lang": (C.c_char_p, [C.c_void_p, C.c_uint32]),
    "tinyasr_file_new": (
        C.c_void_p,
        [C.c_void_p, C.c_char_p, C.c_uint32, C.c_char_p, C.c_size_t],
    ),
    "tinyasr_file_push": (None, [C.c_void_p, C.c_void_p, C.c_size_t]),
    "tinyasr_file_finish": (None, [C.c_void_p]),
    "tinyasr_file_next": (C.c_char_p, [C.c_void_p]),
    "tinyasr_file_free": (None, [C.c_void_p]),
    "tinylid_load": (C.c_void_p, [C.c_char_p, C.c_size_t]),
    "tinylid_free": (None, [C.c_void_p]),
    "tinylid_set_threads": (None, [C.c_void_p, C.c_uint32]),
    "tinylid_set_vad": (C.c_int32, [C.c_void_p, C.c_char_p, C.c_size_t]),
    "tinylid_detect": (
        C.c_int32,
        [
            C.c_void_p,
            C.c_void_p,
            C.c_size_t,
            C.c_char_p,
            C.c_char_p,
            C.c_size_t,
            C.POINTER(C.c_float),
        ],
    ),
}


def settle(heard: str | None, probability: float, previous: str | None) -> str | None:
    """Two seconds are often too little to tell the language: keep the last sure one."""
    return heard if heard and (probability >= 0.8 or previous is None) else previous


class TinyASRRuntime:
    def __init__(self, model_directory: Path, options: dict):
        self.models = self.detector = None
        self.sure: dict[str, str] = {}  # last confidently heard language of each audio stream
        library = C.CDLL(str(Path(getattr(sys, "_MEIPASS", Path(__file__).parent)) / LIBRARY))
        for name, (result, arguments) in SIGNATURES.items():
            function = getattr(library, name)
            function.restype, function.argtypes = result, arguments
        self.library = library

        def model(name: str) -> bytes:
            return gzip.decompress((model_directory / name).read_bytes())

        weights, vad, detector = (
            model("model.tzf.gz"),
            model("silero_vad.onnx.gz"),
            model("tinylid.bin.gz"),
        )
        error = C.create_string_buffer(512)
        self.models = library.tinyasr_load(weights, len(weights), vad, len(vad), error, len(error))
        if not self.models:
            raise ValueError(f"TinyASR model did not load: {error.value.decode(errors='replace')}")
        self.detector = library.tinylid_load(detector, len(detector))
        if not self.detector or library.tinylid_set_vad(self.detector, vad, len(vad)) != 0:
            raise ValueError("TinyASR language detector did not load")
        threads = max(1, int(options.get("num_threads", 4)))
        library.tinyasr_set_threads(self.models, threads)
        library.tinylid_set_threads(self.detector, threads)
        self.languages = [
            library.tinyasr_lang(self.models, index).decode()
            for index in range(library.tinyasr_lang_count(self.models))
        ]

    def capabilities(self):
        return {
            "streaming": {"native": False, "interim": False},
            "timestamps": {"token": False, "word": True},
            "vocabulary": {"mode": "none", "update_policy": "unsupported"},
            "confidence": False,
            "diarization": False,
        }

    def _detect(self, samples: np.ndarray, stream: str) -> str | None:
        code, probability = C.create_string_buffer(32), C.c_float()
        found = self.library.tinylid_detect(
            self.detector,
            samples.ctypes.data,
            samples.size,
            ",".join(self.languages).encode(),
            code,
            len(code),
            C.byref(probability),
        )
        heard = code.value.decode() if found == 1 else None
        language = settle(heard, probability.value, self.sure.get(stream))
        if heard and probability.value >= 0.8:
            self.sure[stream] = heard
        return language

    def _words(self, samples: np.ndarray, language: str, cancelled) -> list[dict]:
        error = C.create_string_buffer(512)
        file = self.library.tinyasr_file_new(self.models, language.encode(), 0, error, len(error))
        if not file:
            raise ValueError(f"TinyASR: {error.value.decode(errors='replace')}")
        try:
            self.library.tinyasr_file_push(file, samples.ctypes.data, samples.size)
            self.library.tinyasr_file_finish(file)
            words = []
            while piece := self.library.tinyasr_file_next(file):
                if cancelled.is_set():
                    raise InterruptedError()
                words.extend(json.loads(piece))
            return words
        finally:
            self.library.tinyasr_file_free(file)

    def run(self, operation, payload, cancelled):
        if operation not in {"transcribe", "transcribe_file"} or payload.get("vocabulary"):
            raise ValueError("TinyASR does not accept vocabulary biasing")
        requested = payload.get("language")
        stream = payload.get("stream_id", "tinyasr")
        if requested is not None:
            requested = requested.split("-")[0].lower()
            if requested not in self.languages:
                raise ValueError(f"Unsupported TinyASR language: {requested}")
        with PCMGrant(payload) as pcm:
            if pcm.rate != 16000:
                raise ValueError("TinyASR requires 16 kHz PCM")
            samples = np.frombuffer(pcm.view, dtype="<f4").copy()
            origin = int(payload.get("origin_ms", 0))
            end_ms = origin + pcm.frames * 1000 // pcm.rate
        # A clip too short to tell the language, with nothing heard before it, is still speech.
        language = requested or self._detect(samples, stream) or self.languages[0]
        words = self._words(samples, language, cancelled)
        return {
            "hypotheses": [
                {
                    "provider_stream_id": stream,
                    "provider_result_id": payload.get("chunk_id", "file"),
                    "revision": 0,
                    "is_final": True,
                    "start_ms": origin,
                    "end_ms": end_ms,
                    "text": " ".join(word["text"] for word in words),
                    "detected_language": None if requested or not words else language,
                    "confidence": None,
                    "timing_provenance": "native_word" if words else "chunk_only",
                    "words": [
                        {
                            "text": word["text"],
                            "start_ms": origin + round(word["start"] * 1000),
                            "end_ms": min(end_ms, origin + round(word["end"] * 1000)),
                            "confidence": None,
                            "speaker": None,
                        }
                        for word in words
                    ],
                    "speaker_spans": [],
                    "provider_metadata": {"requested_language": requested},
                }
            ]
        }

    def close(self):
        if self.models:
            self.library.tinyasr_free(self.models)
        if self.detector:
            self.library.tinylid_free(self.detector)
        self.models = self.detector = None


if __name__ == "__main__":
    serve(TinyASRRuntime, "tinyasr")
