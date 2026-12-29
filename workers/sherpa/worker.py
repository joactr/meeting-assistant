"""Pinned Parakeet TDT and Peel Listen profiles; BPE token times stay token times."""

import re
from pathlib import Path

import numpy as np
from meeting_assistant.infrastructure.workers.runtime import PCMGrant, serve


def tidy(text: str) -> str:
    """Apply Peel's marks: "how<cap> many liters<?>" becomes "How many liters?"."""
    text = re.sub(r"([^\s<]+)\s*<upp>", lambda m: m[1].upper(), text.replace("<unk>", ""))
    text = re.sub(
        r"([^\s<]+)\s*<cap>",
        lambda m: re.sub(r"[a-z]", lambda c: c[0].upper(), m[1], count=1),
        text,
    )
    text = re.sub(r"(?<=\S)\s*<([.,?])>", r"\1", text)
    return " ".join(re.sub(r"<[^<>\s]+>", " ", text).split())


class SherpaRuntime:
    def __init__(self, model_directory: Path, options: dict):
        import sherpa_onnx

        self.np = np
        self.peel = options.get("catalog_id") == "peel-listen-1"
        self.recognizer = sherpa_onnx.OfflineRecognizer.from_transducer(
            encoder=str(model_directory / "encoder.int8.onnx"),
            decoder=str(model_directory / "decoder.int8.onnx"),
            joiner=str(model_directory / "joiner.int8.onnx"),
            tokens=str(model_directory / "tokens.txt"),
            num_threads=int(options.get("num_threads", 4)),
            sample_rate=16000,
            feature_dim=80,
            # Peel's published accuracy uses a beam of four (the library default).
            decoding_method="modified_beam_search" if self.peel else "greedy_search",
            model_type="transducer" if self.peel else "nemo_transducer",
            provider="cpu",
        )

    def capabilities(self):
        return {
            "streaming": {"native": False, "interim": False},
            "timestamps": {"token": True, "word": False},
            "vocabulary": {"mode": "none", "update_policy": "unsupported"},
            "confidence": False,
            "diarization": False,
        }

    def run(self, operation, payload, cancelled):
        if operation not in {"transcribe", "transcribe_file"} or payload.get("vocabulary"):
            raise ValueError("The sherpa runtime does not accept vocabulary biasing")
        with PCMGrant(payload) as pcm:
            samples = self.np.frombuffer(pcm.view, dtype="<f4").copy()
            if self.peel and len(samples) < pcm.rate:  # its encoder fails on very short audio
                samples = self.np.pad(samples, (0, pcm.rate - len(samples)))
            stream = self.recognizer.create_stream()
            stream.accept_waveform(pcm.rate, samples)
            self.recognizer.decode_stream(stream)
            if cancelled.is_set():
                raise InterruptedError()
            result = stream.result
            origin = int(payload.get("origin_ms", 0))
            tokens = [
                {"token": token, "start_ms": origin + round(start * 1000)}
                for token, start in zip(result.tokens, result.timestamps, strict=True)
                if not (self.peel and token.startswith("<"))
            ]
            del samples
            return {
                "hypotheses": [
                    {
                        "provider_stream_id": payload.get("stream_id", "sherpa"),
                        "provider_result_id": payload.get("chunk_id", "file"),
                        "revision": 0,
                        "is_final": True,
                        "start_ms": origin,
                        "end_ms": origin + pcm.frames * 1000 // pcm.rate,
                        "text": tidy(result.text) if self.peel else result.text,
                        "detected_language": None,
                        "confidence": None,
                        "timing_provenance": "native_token",
                        "words": [],
                        "speaker_spans": [],
                        "provider_metadata": {"tokens": tokens},
                    }
                ]
            }

    def close(self):
        self.recognizer = None


if __name__ == "__main__":
    serve(SherpaRuntime, "sherpa")
