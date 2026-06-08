# Orchestra mode — conducting an orchestra with the theremin

Instead of synthesizing wind, the theremin can **conduct a pre-sequenced score**:
the **pitch hand sets tempo**, the **volume hand sets dynamics**. The notes come
from a MIDI file; the *sound* comes from a real sampled library — **Virtual
Playing Orchestra (VPO)** — rendered by **sfizz** and driven over JACK MIDI.

## Quick start

```bash
make conduct-demo     # hands-free: auto-conduct at the score's written tempo
make conduct-fake     # conduct with the laptop touchpad
make conduct          # conduct with the OpenTheremin
```

Each spawns the orchestra and wires everything; **Ctrl-C** stops it cleanly. Give
it ~10 s on launch to start the 22 sfizz instances and load samples. Pick a score
with `--score`:

```bash
.venv/bin/python conduct.py --auto --score scores/Bburg1_3.mid
```

## How it works

```
conductor (theremin / --fake / --auto)
    │  pitch = tempo, volume = dynamics (+ humanization)
    ▼  native JACK MIDI (notes + CC1), one port per instance
22 × sfizz_jack            (11 sections × {staccato, sustain})
    │  round-robins, velocity crossfades, filters, CC1 swells
    │  + stereo seating (CC10 pan) and per-section micro-detune (pitch-bend)
    ▼
hall reverb  ──▶  default audio output
   jconvolver + real IR (convolution) if available, else jalv Zita (algorithmic)
```

- The conductor (`theremin_wind.py --orchestra … --sfizz`) runs under **`pw-jack`**
  so its `python-jack` client and the sfizz/jalv clients share PipeWire's JACK
  graph. `conduct.py` launches it and supervises (process-group cleanup).
- `orchestra.py` holds the sequencer (`orchestra_loop`) and the backends; the
  `SfizzJackBackend` spawns the sfizz instances + the jalv reverb and wires MIDI
  and audio itself.

### Why this architecture
The obvious paths don't work headless on PipeWire: Carla's built-in SFZ engine
ignores round-robins/crossfades (robotic), and external MIDI to Carla is dropped
by the ALSA→JACK bridge / internal routing (so no CC). sfizz as standalone JACK
clients fixes both — real round-robins/CC support and reliable JACK MIDI.

## One-time setup

### 1. Virtual Playing Orchestra (the samples)
Download from <https://virtualplaying.com/virtual-playing-orchestra/>:
**Wave files v3.1** (~600 MB) and the **Standard scripts** (we use the plain
`sustain`/`staccato` patches, not Performance). Then, in the repo root, both must
end up merged under one `Virtual-Playing-Orchestra3/` (gitignored):

1. Unzip **both** so `libs/` (waves) and `Strings/`, `Brass/`, … (scripts) are
   siblings — the `.sfz` files reference samples by relative path.
2. Fix Windows path separators (VPO ships `\`, which fails on Linux):
   ```bash
   find Virtual-Playing-Orchestra3 -name '*.sfz' -exec sed -i 's/\\/\//g' {} +
   ```
3. Confirm the wave set is complete — it must include `libs/VSCO2-CE/` and
   `libs/stamperadam/` (viola/cello use them). If a partial extraction dropped
   them, re-extract just those folders from the wave zip.

Sanity check a patch resolves:
```bash
cd Virtual-Playing-Orchestra3/Strings
grep -ioE "sample=.*\.wav" viola-SEC-sustain.sfz | sed 's/sample=//' \
  | while read -r p; do [ -f "$p" ] || echo "MISSING $p"; done
```

### 2. sfizz (the SFZ engine) — build from source
Not packaged, so build it (deps: `build-essential cmake git libsndfile1-dev
lv2-dev libjack-jackd2-dev` — already present on this machine):
```bash
git clone --recursive --depth 1 --shallow-submodules https://github.com/sfztools/sfizz.git
cd sfizz
cmake -S . -B build -DCMAKE_BUILD_TYPE=Release -DSFIZZ_LV2=ON -DSFIZZ_JACK=ON \
  -DSFIZZ_VST=OFF -DSFIZZ_RENDER=OFF -DSFIZZ_TESTS=OFF -DSFIZZ_DEMOS=OFF \
  -DCMAKE_INSTALL_PREFIX="$HOME/.local"
cmake --build build -j"$(nproc)"
cmake --install build       # installs sfizz_jack to ~/.local/bin
```

### 3. Reverb, host tools, Python deps
```bash
sudo apt install jalv          # hosts the Zita algorithmic reverb (fallback)
sudo apt install jconvolver    # optional: real convolution-hall reverb (preferred)
```
With `jconvolver` present, the backend automatically uses convolution against a
real hall impulse response (`SfizzJackBackend.IR_PATH`, defaulting to gx_head's
`greathall.wav`) and runs a parallel dry path; without it, it falls back to Zita.
The status banner shows which (`... convolution reverb` vs `... zita reverb`).
PipeWire with `pw-jack`/`pw-link`, and Carla, are also assumed present (Carla only
for the fallback backend). Python deps incl. `JACK-Client` and `pyfluidsynth`:
```bash
make install   # or: uv pip install --python .venv/bin/python -r requirements.txt
```

## Backends

`conduct.py` uses **`--sfizz`** (the best path). The others are selectable on
`theremin_wind.py --orchestra <score>` directly:

| Flag | Engine | Notes |
|---|---|---|
| `--sfizz` | sfizz_jack ×N + jalv reverb | **best** — round-robins, crossfades, CC1 swells. Needs `pw-jack`. |
| `--carla` | in-process Carla (built-in SFZ) | works headless, but no round-robins and no CC (velocity only). Needs `pw-jack` + `scores/orchestra.carxp`. |
| `--midi-out [PORT]` | external Carla/Reaper | sends MIDI to a host you run; supports `--articulation score`. |
| *(none)* | in-process fluidsynth | GM soundfont fallback, lowest fidelity; `--soundfont` to choose. |

## Instrument routing

The orchestrated Brandenburg MIDIs carry a `program_change` per channel, so each
channel is routed to its real section (Corno→horn, Oboe→oboe, Fagotto→bassoon,
Violino→violin, …; harpsichord continuo is dropped — VPO has none). Piano
reductions (no real programs) fall back to a string section chosen by each
channel's register. Out-of-range notes octave-fold within their own instrument.
See `ORCHESTRA_SECTIONS` / `PROGRAM_TO_SECTION` / `assign_sections` in
`orchestra.py`.

## Expression

- **Articulation by length** — notes shorter than `ARTIC_THRESHOLD_S` (0.30 s)
  play the **staccato** sample (immediate attack, crisp); longer notes play
  **sustain** (rings, swellable). Each section is loaded as both.
- **Dynamics** — the volume hand rides **CC1** (mod wheel), which sfizz uses to
  crossfade VPO's velocity layers (louder = brighter/bowed), and also scales note
  velocity. `--no-humanize` disables the per-note timing/velocity/length jitter,
  section drift, and micro-rubato that keep it from sounding mechanical.
- **Auto-conduct** (`--auto`) plays at the score's written tempo and full
  dynamics with no controller — the exhibition demo.

### Naturalness touches (sfizz backend)
- **Stereo seating** — each section is panned across the field (CC10) in a modern
  audience layout: 1st violins far left through to basses on the right, woodwinds
  across the centre, brass behind. Pans are moderate, so each SEC patch keeps its
  own recorded width. See `SECTION_PAN`.
- **Family-aware timing** — onset jitter and section drift are per-family
  (`FAMILY_TIMING`): strings speak a touch late and loosely, brass/woodwinds
  tighter, so strings sit behind the beat the way a real section does.
- **Legato** — successive sustain-length notes in one voice ring slightly into the
  next when nearly contiguous, so lyrical lines connect; staccato runs and repeated
  pitches stay detached. `LEGATO_GAP_S` / `LEGATO_OVERLAP_S`.
- **Micro-detune** — a few cents of per-section pitch offset (`SECTION_DETUNE_CENTS`)
  so unisons aren't phase-locked; the gentle beating reads as ensemble warmth.

## Customizing
- Sections / patches / ranges: `ORCHESTRA_SECTIONS` in `orchestra.py`.
- Staccato↔sustain split point: `ARTIC_THRESHOLD_S`.
- Stereo seating: `SECTION_PAN`. Per-section tuning spread: `SECTION_DETUNE_CENTS`.
- Section timing character: `FAMILY_TIMING`. Legato: `LEGATO_GAP_S`/`LEGATO_OVERLAP_S`.
- Convolution IR and wet level: `SfizzJackBackend.IR_PATH` / `WET_GAIN`.
- Zita fallback amount/decay: `SfizzJackBackend.REVERB_CONTROLS`.
- Humanization amounts: `HUMANIZE_*` / `RUBATO_*` constants.

## Troubleshooting
- **No sound.** Check the graph: `pw-link -l | grep -iE "vpo|vporev"` — you should
  see `Conductor:outN → vpo_*:input`, `vpo_*:output → vporev:in*`, and
  `vporev:out* → <playback>`. On **Bluetooth** output, BT sinks suspend/reconnect
  and are a common culprit; test on the built-in output
  (`pactl set-default-sink <analog-sink>`). `conduct.py` wires audio to whatever
  the default sink is *at launch*.
- **`sfizz_jack not found`.** Build step 2 didn't install to `~/.local/bin`.
- **Reverb missing / errors.** `sudo apt install jalv` (and optionally
  `jconvolver` for the convolution path); logs at `/tmp/sfizz_reverb.log`. If
  convolution is silent, check `IR_PATH` exists and is a 48 kHz stereo WAV.
- **Sounds "reversed"/swelly on fast notes.** The sustain attack is being heard on
  too-short notes — lower `ARTIC_THRESHOLD_S` so more notes use staccato.
- **Orphaned processes.** `pkill -f sfizz_jack; pkill -f 'jalv'`. Normal Ctrl-C via
  `conduct.py` cleans the whole process group; only stray `timeout`-kills leak.
- **Per-instance logs.** `/tmp/sfizz_vpo_<section>_<artic>.log`.
