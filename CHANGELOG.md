# Changelog

All notable changes to Meeting Assistant are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

## [1.0.3]

### Security
- The Phonon runtime now ships Transformers 5.25.0, which fixes GHSA-p9cj-vqc4-6qf6. Meeting Assistant did not use the affected feature. Existing Phonon installations keep working with the runtime they have.

### Added
- **Peel Listen 1**, a small English-only transcription model (67 MiB) that runs on the CPU. It writes numbers as words ("fifty three"). If Parakeet is already installed, the download also updates their shared runtime.
- **TinyASR**, the smallest and fastest transcription model (36 MiB) for English, Spanish, Italian and Portuguese. It runs on the CPU and detects which of the four is spoken. It is less accurate than Phonon and Whisper, most noticeably when people talk over each other. First-run setup recommends it on computers without a suitable NVIDIA GPU that have about 4 GB of memory or at most 4 processor threads.

## [1.0.2]

### Changed
- **Automatic update checks are on by default.** The app checks GitHub when it starts and once a day, and asks before installing; the prompt now shows your current version and the new one. Turn checks off, or use privacy mode, in Settings.
- Versions 1.0.0 and 1.0.1 left update checks off without asking. If yours are off, the app asks once whether to turn them on. Unless you turned them on yourself, those versions do not find this update: download it from the website.

### Security
- Updated the desktop build tool Vite to 8.3.8 for GHSA-p4f5-76q4-ffq7 (remote code execution through a network-exposed development server). Only development builds use the Vite server; installed apps are unaffected.
- Updated `zbus` to 5.19.1 for RUSTSEC-2026-0724 (Linux builds only) and the test dependency `parse5` for GHSA-wp8c-jm64-5g84.

## [1.0.1]

### Changed
- **Get started** says what the app does, describes each transcription model (languages, speed, CPU or GPU), offers to keep meeting audio and to add speaker labels, and ends with **Start your first meeting**. The download review opens in place instead of in a second dialog, and explains why installing needs more free space than the download.
- Every **Set up transcription** button opens Get started instead of Settings.
- Without a transcription model, **New meeting** offers only **Create without recording** and the meeting page disables **Start meeting**; the error now reads "Transcription isn't set up" instead of mentioning ASR profiles.
- Without an AI model, **Summary & actions** shows one notice with **Set up AI…** instead of a setup button on every panel.
- With Ollama, summaries default to the largest pulled chat model; embedding-only models (such as `nomic-embed-text`) are no longer offered. **Set up AI…** lists Ollama's models in a dropdown.
- Settings and the capture readiness strip show model names ("Parakeet v3") instead of catalog ids.

### Fixed
- **Minutes ready** no longer appears for meetings whose minutes are empty (made without an AI model or notes).
- When kept audio reaches its storage limit during a recording, the meeting says so and from what time audio is no longer saved; the transcript continues. Previously audio stopped being saved without a warning.

## [1.0.0]

### Fixed
- Pyannote speaker detection no longer hangs while loading on Windows: workers keep their control pipe off standard input, which native libraries probe during import.
- Phonon 2.5 downloads again: the catalog pins the model's current Hugging Face revision (the old one was removed upstream; file hashes are unchanged).
- Summaries with Ollama work with thinking models such as qwen3: requests turn thinking off (it used the whole output budget) and constrain output to the result schema, so small local models no longer echo the request back.
- **Retry summary, actions and topics** reruns the stage when some AI tasks failed; it previously did nothing. When a rejected answer cannot be repaired within the model's context, the error now says why it was rejected.
- Cohere CUDA and other large runtime packs pass verification on Windows when file paths exceed 260 characters.
- The same speaker split across two diarization windows stays one turn instead of showing **Multiple speakers**.
- Summaries, actions, topics, minutes, memory, digests and briefings read the whole meeting even when it does not fit the model's context window: it is read in consecutive parts and the results are combined. Previously, whatever did not fit was silently left out (with Ollama's default 8192-token window, a 1-hour summary used only the first minute). A result written from part of the meeting (very long meetings hit the request limit) shows which part it covers. Repeated actions and topics are merged even when they differ only in case or punctuation.
- Generated minutes no longer fail with "No complete source fits within selected context" on models with small context windows (Ollama's default 8192 tokens): each transcript line is sent with only the fields the model uses instead of its whole stored record, and the provenance rules already in the instructions are no longer repeated in every request.
- Generated minutes no longer fail when the meeting had nothing for an outline section (for example, no decisions), or when the model wrote a section it could not cite: that section is left empty instead of rejecting the whole minutes.
- **Some AI results failed** no longer stays under the meeting title after a successful retry, and no longer appears for meetings whose only problem was a capture gap.

## [1.0.0-rc.1]

### Added
- **Resume from last meeting** shows open actions, decision changes and unanswered questions with their sources. Use the calendar series or pick a previous meeting, mark tasks done or add items to the agenda once.
- Regenerating minutes offers a section-by-section comparison when there are manual edits. Keep edits by default, undo changes or restore a saved version.
- `apps/desktop/.nvmrc` pinning Node `24.22.1` alongside `.node-version` and `package.json` `engines` (`>=24 <25`) for development.
- PR CI runtime smoke (`python tooling/run.py smoke`) with cached Playwright Chromium across CI targets.
- Workspace epoch on every engine event (schema migration 008). Restoring a backup rotates it, so the desktop resets its event cursor and discards stale drafts deterministically.
- End-to-end test of the real Rust event relay against the real engine WebSocket, run as part of the smoke.
- **Quick find (Ctrl+K)** across meetings, projects, transcripts, notes, actions and approved minutes. On Search, Ctrl+K refocuses the query. Keyword search supports source filters, quoted phrases and any/all word matching.
- **Capture readiness before Start:** shows sources with a level test, transcription status, local or remote destination, whether audio is saved, and model download progress.
- **Summary & actions** shows whether the transcript, summary or minutes are ready. After Stop, a status line shows the current processing stage and offers a retry if it fails. Copy recap and Export are in the meeting header.
- Model downloads can be cancelled. Retry cancels and restarts the download, resuming from partial files, and progress stays visible in the top bar after Continue in background.
- Indexed, cursor-based keyword search pages in SQLite. Going back restores the submitted query, filters, page and scroll position without resending Ask requests.
- Follow-ups link to their source meeting, can show dismissed items, match assignees ignoring case, and offer Clear filters.
- Settings drafts survive tab switches, are marked Unsaved changes, and leaving Settings with unsaved edits asks first.
- Notes: a per-block actions menu, Alt+Up/Down reordering and Undo after removing a block.
- Splitting a transcript line uses a cursor position and a readable time.

### Changed
- The Windows installer now has a stable direct link. Optional runtime packs download from [a separate repository](https://github.com/joactr/meeting-assistant-runtimes). Existing installations and signed catalogs remain valid.
- **Automatic update checks are now opt-in by default.** Fresh installations keep automatic update checks disabled until enabled in Settings.
- **Listing remote models now requires explicit consent.** Choosing **List models** in AI setup asks for confirmation before contacting a remote provider endpoint.
- **Backup restore connection policy.** After restoring a backup, provider connections that are new or whose destination changed are disabled until re-saved in AI setup; restoring your own backup on the same machine keeps unchanged connections working.
- **Provider API key storage.** New API keys are stored in the OS credential vault and verified by reading them back. If the vault is unavailable, saving a key fails with a clear error instead of writing plaintext. On startup, existing keys in `secrets.json` are migrated automatically. An entry that fails to migrate stays in the file, is reported in diagnostics and is retried on the next start. An engine running without the desktop host can still read legacy keys but cannot store new ones.
- **Promoting analysis after speaker changes.** Promoting a candidate generated before a speaker identity changed (for example after adopting a voice profile) is rejected as stale; regenerate it first.
- **Development Node.js version.** Node 24 (`24.22.1`, pinned in `apps/desktop/.nvmrc` and `apps/desktop/.node-version`) is required for development.
- Local and release build tooling now packages and verifies all seven CPU worker families with artifact-bound license review files, and downloads `pyannote/speaker-diarization-community-1` from the ungated mirror without requiring Hugging Face credentials.
- **New meeting** shows the selected audio sources before you choose **Start recording** or **Create without recording**.
- Setup recommends a local transcription model and shows the total download before you accept. Summaries are optional.
- The library hides filters until you need them. In a narrow window, **Notes** opens beside the transcript. Press Escape to return to the same spot.
- Enter searches locally. **Ask AI…** lets you check the destination and transcript excerpts before sending. If either changes, the app asks you to review them again.
- **Ctrl+Shift+M asks before stopping a recording.**
- Make minutes saves pending notes first, and stops on a notes conflict.
- Notes conflicts show a readable comparison with Use newer notes and Save my notes instead.
- Ollama `*cloud` models are treated as remote and ask for consent. Onboarding always offers Use another provider and has a single close button.
- Import audio defaults to the configured transcription profile, offers Set up transcription when there is none, and names the real destination.
- Ask citations show the meeting title. Changing the project in Search removes meetings from other projects.
- Playing from a transcript timestamp uses the player's speed and muted sources.
- Start shows an inline error with Retry devices and Audio settings when devices or settings fail to load.
- Plain-English copy: Your note, Questions and reminders, Generate suggestions. Timestamps without seconds. Capture alerts name the affected source; raw codes go under Technical details.
- Shortcuts dialog columns aligned (Ctrl+,). The brand hides below 48rem. New tokens: reading size, compact control height, transcript gutter.

### Fixed
- Windows runtime packs include interpreter and supplemental dependency notices. CPU Whisper no longer ships cuDNN, and the CUDA pack excludes NVIDIA development headers.
- Whisper packs no longer ship PyAV's FFmpeg (including GPL x264/x265), Phonon no longer ships libsndfile, and Windows packs no longer copy the OS-provided UCRT and API-set DLLs.
- Updated the desktop build dependency `semver` to 6.3.2. The speaker adoption test now uses distinct before/after labels without tripping Gitleaks.
- Linux and macOS type checks no longer look for the Windows-only binary file flag during workspace migration.
- Search and Quick find jump to the matched transcript line rather than the start of its surrounding passage. Meaning-only matches show an approximate interval.
- Post-meeting briefings use the selected meeting and agenda and display the saved analysis. **Generate now** saves a manual digest without advancing the schedule or sending it. Upcoming events exclude ended and cancelled occurrences.
- Deleting a recording, deleting its meeting or expiring audio now removes the recovery metadata too. On restart, damaged segments are listed in diagnostics without blocking other recordings.
- **Capture stop and pause no longer lose the final utterance.** Stopping or pausing capture now flushes pending audio before closing the capture stream.
- **Notes drafts survive slow connections.** Unsaved note edits are retained across transient connection slowness or remounts and are cleared only when switching or restoring a workspace.
- Transcript search and playback state stay synchronized across pages and meetings, and double-clicking Save on transcript edits no longer submits duplicate requests.
- AI provider streams that stall or trickle now fail at the overall request deadline instead of hanging past it.
- Native capture uses explicit lifecycle states. Pausing or resuming after capture has stopped now returns an error instead of a false success that recorded nothing.
- Settings: edits made during a save are no longer lost, a conflicting remote change can no longer be silently overwritten, and Try again resubmits instead of discarding edits.
- The recording status region announces only state changes, not the clock and level meters.
- Transcript: the find counter says when search is incomplete, and a failed page shows one error, not two.
- Minutes no longer says Not processed yet when minutes exist. Projects shows No briefings yet / No digest runs yet. List models explains why it is disabled. The meeting picker Retry works with the keyboard. The transcript find bar wraps on narrow windows.

### Security
- **Provider endpoint validation.** Local/LAN `http://` endpoints remain accepted, while endpoint URLs containing embedded credentials (`user:pass@`), query strings, or fragments are rejected.
- **Backup restore safeguards.** Restored backups cannot silently activate new or redirected remote provider connections without explicit re-save in AI setup.
- **OS credential vault storage.** Provider API keys are moved out of plaintext workspace `secrets.json` into the OS credential vault whenever available.
