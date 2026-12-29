# Meeting Assistant

[![Latest release](https://img.shields.io/github/v/release/joactr/meeting-assistant?style=flat&label=version&sort=date)](https://github.com/joactr/meeting-assistant/releases/latest)
[![Windows installer downloads](https://img.shields.io/endpoint?url=https%3A%2F%2Fraw.githubusercontent.com%2Fjoactr%2Fmeeting-assistant%2Fmetrics%2Fdownloads.json)](https://github.com/joactr/meeting-assistant/releases)

**Transcribe calls on your PC and take notes alongside the conversation.**
Search for a decision weeks later and jump straight to the line where it was made.
No account required. No bot joins your call.

[![Download for Windows x64](https://img.shields.io/badge/Download_for_Windows_x64-74d8ff?style=for-the-badge)](https://github.com/joactr/meeting-assistant/releases/latest/download/Meeting-Assistant-Setup.exe)

[Website](https://joactr.github.io/meeting-assistant/) · [Compare alternatives](https://joactr.github.io/meeting-assistant/#compare) · [Release notes](https://github.com/joactr/meeting-assistant/releases/latest) · [Privacy](docs/privacy.md) · [Troubleshooting](docs/troubleshooting.md)

**Windows 11 x64 (beta).** The screenshots show the next release candidate. [macOS and Linux](docs/platforms.md) are experimental and untested.

<p align="center">
  <img src="docs/screenshots/demo.gif" alt="Planning a Friday gallery opening: read the transcript alongside notes, copy the recap, find the discussion about lift access and review what Ask AI would send." width="900">
</p>

## Get started

1. **[Download the Windows installer](https://github.com/joactr/meeting-assistant/releases/latest/download/Meeting-Assistant-Setup.exe)** and run `Meeting-Assistant-Setup.exe`. It is unsigned, so Windows SmartScreen may show a warning. You don't need to download [runtime packs](https://github.com/joactr/meeting-assistant-runtimes) by hand.
2. **Choose a transcription model.** Start with the recommended model, which depends on your PC. Select **Review download…** to check the size and license, then download it. You can skip summaries.
3. **Start your first meeting.** Open **New meeting**, check the audio sources and get everyone's permission before you select **Start recording**. To prepare an agenda first, choose **Create without recording**.

**Using Teams, Zoom, Google Meet or Discord?** Select **Microphone and computer audio** to capture both sides of the call. Meeting Assistant records what plays through the selected Windows output device, including sounds from other apps. If you use a headset, make sure the call and Meeting Assistant use the same output.

## Highlights

- **Follow the conversation.** Take notes beside the live transcript. Correct a name or a line of text and undo edits if needed.
- **Find what was said.** Press Ctrl+K to search transcripts, notes, tasks and approved minutes. Open a result to jump to its source.
- **Pick up where you left off.** Bring open tasks and unanswered questions from the last meeting into the next agenda.
- **Write up the meeting.** Generate a summary, check action items against the transcript and compare new minutes with your edits.
- **Share your notes.** Copy a recap or export to Markdown, PDF or SRT.

## A meeting from start to finish

| Local transcription setup | New meeting |
|---|---|
| ![Recommended model and total download size](docs/screenshots/setup.png) | ![Microphone and computer audio selected, with a choice to record or just create the meeting](docs/screenshots/new-meeting.png) |

| Transcript and notes | Notes in a narrow window |
|---|---|
| ![Discussion of lift access alongside notes for the evening shift](docs/screenshots/transcript.png) | ![Notes open over the side of the transcript](docs/screenshots/notes.png) |

| Summary & actions | Minutes |
|---|---|
| ![Friday opening recap with tasks and sources](docs/screenshots/outcomes.png) | ![Minutes covering opening hours, step-free access and desk shifts](docs/screenshots/minutes.png) |

| Local search for “lift” | Review before sending |
|---|---|
| ![Matches in transcripts, an action and the minutes](docs/screenshots/search.png) | ![Question about lift access, the destination and two excerpts, with options to cancel or send](docs/screenshots/ask.png) |

| Meeting library | Follow-ups across meetings |
|---|---|
| ![Meeting dates and projects with filters collapsed](docs/screenshots/library.png) | ![Open tasks with links to the meetings they came from](docs/screenshots/followups.png) |

The screenshots and demo use a fictional gallery team. No real meetings were recorded.

## Privacy

- You decide when recording starts. The app never joins a call on its own.
- Transcripts and notes stay on your PC by default. The app only keeps the audio if you turn that on.
- Local transcription and search run on your PC. You choose which cloud providers, if any, can receive meeting data.
- **Ask AI…** shows the provider and transcript excerpts before you send them. You can revoke permission in **Settings → Privacy & data**.

## FAQ

**Do I need a GPU?** No. Transcription runs on your CPU. An optional NVIDIA GPU pack can speed up Whisper and Cohere models.

**Can I use it offline?** Yes. Download a local model and its runtime first. You can then transcribe, take notes and search without an internet connection. Cloud features still need a connection.

**Do I need a paid API key?** No. Local transcription and search need no key. For summaries and questions, you can run a local model with Ollama or connect a cloud provider that may charge for use.

**Where are my meetings stored?** In Windows File Explorer, paste `%LOCALAPPDATA%\io.github.joactr.meeting-assistant` into the address bar. The installed app stores transcripts and notes in `workspace.sqlite3` and any saved audio in `media`.

[Architecture](docs/architecture.md) · [MIT license](LICENSE)

<details>
<summary>Model credits and runtime licenses</summary>

No model weights ship in the installer. Each model is downloaded on request,
pinned to an exact revision, after you accept its license.

| Model | Author | License | Changes |
|---|---|---|---|
| [Whisper small](https://huggingface.co/Systran/faster-whisper-small) | OpenAI; CTranslate2 conversion by SYSTRAN | [MIT](https://github.com/openai/whisper/blob/main/LICENSE) | Format conversion only |
| [Whisper large-v3-turbo](https://huggingface.co/mobiuslabsgmbh/faster-whisper-large-v3-turbo) | OpenAI; CTranslate2 conversion by Mobius Labs | [MIT](https://github.com/openai/whisper/blob/main/LICENSE) | Format conversion only |
| [Whisper large-v3](https://huggingface.co/Systran/faster-whisper-large-v3) | OpenAI; CTranslate2 conversion by SYSTRAN | [MIT](https://github.com/openai/whisper/blob/main/LICENSE) | Format conversion only |
| [Parakeet TDT 0.6B v3](https://huggingface.co/nvidia/parakeet-tdt-0.6b-v3) | NVIDIA | [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) | Converted to ONNX and int8-quantized by the [sherpa-onnx](https://huggingface.co/csukuangfj/sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8) project |
| [Phonon-2.5](https://huggingface.co/FermionResearch/Phonon-2.5) | Fermion Research, derived from NVIDIA Parakeet TDT 0.6B v3 | [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) | Re-trained for 25 languages and compressed by Fermion Research ([NOTICE](https://huggingface.co/FermionResearch/Phonon-2.5/blob/main/NOTICE)) |
| [Peel Listen 1](https://huggingface.co/BananaPeelLabs/peel-listen-1) | BananaPeelLabs, fine-tuned from [SpeedASR-v1-65M](https://huggingface.co/SpeedAudio261119/SpeedASR-v1-65M) by SpeedAudio | [Apache-2.0](https://www.apache.org/licenses/LICENSE-2.0) | None. 65M parameters, English only, 8-bit version |
| [TinyASR](https://github.com/dkaraush/tinyasr) (en-es-it-pt) | dkaraush, trained mainly on YODAS v3 (CC BY 3.0); includes [Silero VAD](https://github.com/snakers4/silero-vad) (MIT) | [Apache-2.0](https://www.apache.org/licenses/LICENSE-2.0) | None. English, Spanish, Italian and Portuguese, 4-bit version |
| [Cohere Transcribe 2 Nano](https://huggingface.co/CohereLabs/cohere-transcribe-2.0-nano) | Cohere Labs | [Apache-2.0](https://www.apache.org/licenses/LICENSE-2.0) | None. 450M parameters, 14 languages |
| [Cohere Transcribe 2](https://huggingface.co/CohereLabs/cohere-transcribe-2.0) | Cohere Labs | [Apache-2.0](https://www.apache.org/licenses/LICENSE-2.0) | None. 14 languages |
| [speaker-diarization-community-1](https://huggingface.co/pyannote/speaker-diarization-community-1) | pyannote | [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) | None. Downloaded from pyannote's ungated mirror [pyannote-community/speaker-diarization-community-1](https://huggingface.co/pyannote-community/speaker-diarization-community-1) |
| [multilingual-e5-small](https://huggingface.co/intfloat/multilingual-e5-small) | Microsoft (intfloat) | [MIT](https://github.com/microsoft/unilm/blob/master/LICENSE) | None |

Runtimes: [faster-whisper](https://github.com/SYSTRAN/faster-whisper) (MIT),
[sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx) (Apache-2.0),
[tinyasr](https://github.com/dkaraush/tinyasr) (Apache-2.0),
[fermion-research](https://pypi.org/project/fermion-research/) (Apache-2.0) with
[PyTorch](https://pytorch.org) (BSD-3-Clause),
[pyannote.audio](https://github.com/pyannote/pyannote-audio) (MIT),
[ONNX Runtime](https://onnxruntime.ai) (MIT), [transformers](https://github.com/huggingface/transformers) (Apache-2.0) with [PyTorch](https://pytorch.org) (BSD-3-Clause) and torchaudio (BSD-3-Clause). The optional
GPU Whisper pack also contains NVIDIA cuBLAS, cuDNN and NVRTC under NVIDIA's own
license terms, included in the pack; those files are not MIT. The optional
Azure Speech pack uses Microsoft's Speech SDK license.

</details>
