# Offline audio analysis and phrase mixing

`mixx_analyze`, `mixx_transition`, and `mixx_ai_set` share a local, versioned analysis cache. Use the same MCP connection for analysis and deck control. Audio stays on the machine.

## Install

Use Python 3.12 and the project's standard `uv sync --locked` setup. For Linux x86-64, install the optional official [Essentia](https://github.com/MTG/essentia) wheel into the project virtual environment:

```sh
uv pip install --python .venv/bin/python 'essentia==2.1b6.dev1389'
.venv/bin/python -c "import essentia.standard"
```

Launch that interpreter directly after installing the optional wheel. An exact dependency sync may remove packages outside the lockfile. Essentia is separately distributed under [its own license](https://essentia.upf.edu/licensing_information.html). This integration uses standard algorithms without TensorFlow or model downloads.

On Windows, the native Python server can use librosa directly. For Essentia, install WSL2 with a Linux distribution and a supported x86-64 Python. Inside the default WSL distribution, create a worker environment:

```sh
python3.12 -m venv ~/.venvs/mixx-essentia
~/.venvs/mixx-essentia/bin/python -m pip install 'numpy<2' 'essentia==2.1b6.dev1389'
~/.venvs/mixx-essentia/bin/python -c "import essentia.standard"
realpath ~/.venvs/mixx-essentia/bin/python
```

Use the absolute path to the **virtual environment interpreter** (for example `/home/yourname/.venvs/mixx-essentia/bin/python`; keep the virtual environment path even if the executable is a symlink):

```powershell
$env:MIXX_ESSENTIA_WSL_PYTHON = "/home/yourname/.venvs/mixx-essentia/bin/python"
.venv\Scripts\python.exe -m uvicorn mixx_dj_mcp.server:app --host 127.0.0.1 --port 11116
```

The checkout and audio must be accessible through WSL's Windows drive mounts. The server translates each path using `wslpath`. The worker needs no OSC ports or MCP connection. This launch path requires a Windows/WSL2 smoke test before deployment.

Set `MIXX_ANALYSIS_BACKEND=essentia` to report errors directly, or `librosa` to always use the fallback engine. The default `auto` tries Essentia first and includes the fallback reason if librosa succeeds. Cache files default to `~/.mixx-dj-mcp/analysis`; set `MIXX_ANALYSIS_CACHE` to relocate them. To retry a cached fallback after correcting a WSL setup, use a fresh cache directory or select the explicit Essentia backend.

## Connect and analyze

For HTTP, run `python -m uvicorn mixx_dj_mcp.server:app --host 127.0.0.1 --port 11116` with the selected virtual environment. Use the streamable HTTP MCP endpoint at `http://127.0.0.1:11116/mcp/mcp`. For stdio, use the same interpreter with `-m mixx_dj_mcp` and leave `MCP_PORT`, `PORT`, and `HTTP_PORT` unset. Keep the local server bound to a trusted interface.

1. Call `mixx_analyze(operation="track", path="/music/track.wav", wait=false)` before loading the track.
2. Poll with `mixx_analyze(operation="status", path="/music/track.wav")` until it completes. Use `include_timeline=true` for the detailed beat-aligned series. `suggest_cues` prefers section boundaries and falls back to onset or beat positions.
3. Call `mixx_transition(operation="suggest", path_a="...", path_b="...", duration_beats=16)`. Paths can be omitted when the OSC adapter reports them. The output includes estimated exit and entry times, overlap length, tempo ratio, Camelot compatibility, and level difference when a candidate exists.
4. Use `mixx_ai_set(operation="suggest_next")` for the same analysis-based handoff, or pass an ordered `track_paths` list to `operation="plan"` to see cached summaries and phrase candidates for adjacent tracks.

The worker uses one low-priority child process at a time, with a bounded queue and CPU thread limits. Jobs never issue OSC commands. The engine keeps its own audio thread. CPU, memory, and disk still share host resources, so pre-analyze tracks before a live set if audio latency is critical. Use local recordings of normal DJ track length.

Essentia supplies beat ticks, tempo, a global key estimate, and spectral and harmonic features. Librosa supplies a fallback onset detector, beat tracker, and constant-Q global chroma. Both paths measure RMS, spectral centroid, three frequency bands (below 250 Hz, 250 Hz–4 kHz, above 4 kHz), beat-local tempo and key, and changes in the beat-aligned feature sequence. RMS is measured in dBFS and is not perceptual loudness in LUFS. Segments are candidate phrase starts. The estimator does not establish meter, bar phase, or a guaranteed musical downbeat.

## Live OSC requirements

Use an OSC-capable engine such as a compatible Mixxxxx build or adapter. Set engine input to UDP 11119 and output to UDP 11118 on loopback, and verify a `/mixxxxx/ping`–`/mixxxxx/pong` exchange. The stock Mixxx application does not expose this project's OSC protocol. The published Mixxxxx `video` branch implements OSC controls and basic feedback, but its outbound subscription list does not currently provide the track-path strings or continuous play position that automatic phrase execution requires.

An adapter for automated execution must provide `/deck/N/track_path` as the actual loaded local path, `/deck/N/play` as 0 or 1, and `/deck/N/playposition` as a continuously updated fraction from 0–1 (update comfortably within 500 ms). It must also report `/crossfader` and accept normalized `playposition`, `keylock`, `sync_enabled`, `play`, and `/crossfader` commands. Confirm the engine routes deck 1 left and deck 2 right and that its beat sync uses a correctly prepared grid.

For an engine with that contract, audition the proposed blend and cue on test material, place the crossfader fully on the active deck, then call `mixx_ai_set(operation="perform_transition", phrase_aligned=true)`. The operation refuses missing feedback, cached analysis, tempo compatibility, or key compatibility, and waits at most 50 seconds to reach the candidate. It starts the incoming deck with engine sync and sweeps the crossfader. It does not manage independent EQ curves, stop the outgoing deck, or guarantee sample-accurate timing over UDP. Without compatible feedback, use the read-only phrase suggestions and cue manually.

Test with `python -m pytest tests/ -q`. The optional Essentia test runs when its wheel is installed. The MIDI/audio device and an actual Mixxx engine need separate live validation.

## Run a set from ChatGPT

Use the repository's MCP server connection with a client that can call its tools. A remote ChatGPT client needs a reachable, authenticated HTTPS MCP deployment with access to the music and the local OSC engine. The loopback command above is for a local client or an authenticated gateway. Avoid exposing the control endpoint directly to the public Internet.

1. Find a crate with `mixx_library` or supply local audio paths. Call `mixx_ai_set(operation="queue_analysis", track_paths=[...])`. Use `mixx_analyze(operation="batch_status")` or per-track `status` to check progress. Resubmit any paths that could not enter the bounded queue.
2. Call `mixx_ai_set(operation="arrange_session", track_paths=[...], start_bpm=120, end_bpm=126)` for a suggested order. The arranger favors a quieter opening and closing, and extends the order using cached compatible handoffs. It reports missing and unplaced tracks so ChatGPT can propose alternatives. This is a greedy arrangement, so it can leave tracks unplaced even when a different opener would fit.
3. Call `prepare_session` with the ordered `track_paths` and a blend length of 8, 16, 32, or 64 beats. Review the per-pair cue and exit times. The plan aims to give each track a substantial solo section. Missing analysis or an incompatible handoff makes the set ineligible to start automatically.
4. Start with both decks stopped and both channel gains ready. On an adapter that confirms both decks, call `start_session` with the same paths and blend length. The tool returns immediately. The server loads deck 1, preloads the next track on deck 2, and alternates decks for the rest of the set. Each blend requires feedback for the loaded tracks, playback, position, and crossfader. The prior deck stops only after the incoming deck and crossfader confirm the handoff.
5. Poll `session_status` for waiting, blending, errors, and completed handoffs. `stop_session` cancels automation so you can take over. It leaves audio playing and attempts to restore the outgoing crossfader position if you cancel during a blend while the original deck state is still valid. When the last track takes over, automation finishes and leaves that track playing.

For a hardware rehearsal, use a separate monitor or cue output, confirm the crossfader assignment, and verify the first transition by ear. A session runs in memory in one MCP server process. If the server restarts, check the engine's deck state before starting another session.
