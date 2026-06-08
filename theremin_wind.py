#!/usr/bin/env python3
"""
Real-time wind-noise synth driven by an OpenTheremin V4.

By default it reads the custom value-stream firmware (OpenThereminV4/): ASCII
"P<pitch> V<vol> M<mute>" lines over USB serial @ 115200, where pitch/vol are the
firmware's linearized readings -- continuous, high-resolution control. With --midi
it reads the legacy MrDham MIDI firmware instead (raw MIDI @ 31250, not USB-MIDI).
Either way it drives a small real-time wind synth (band-passed white + low-passed
brown noise): pitch antenna -> frequency ("speed"), volume antenna -> amplitude
("intensity").

Usage:
  python theremin_wind.py --list                  # list serial + audio devices
  python theremin_wind.py                         # value-stream firmware (default)
  python theremin_wind.py --debug                 # print every reading, no TUI
  python theremin_wind.py --midi                  # legacy MIDI firmware
  python theremin_wind.py --serial /dev/ttyUSB0
"""
import argparse
import sys
import threading
import time

import sounddevice as sd

from audio import make_audio_callback
from autoplay import autoplay_loop
from config import (
    BAUD, BLOCK, DMX_CHANNEL, DMX_LIGHT_CHANNEL, DMX_LIGHT_COLOR, DMX_LIGHT_FLOOR,
    DMX_LIGHT_FULL_AT, DMX_LIGHT_PEAK, DMX_LIGHT_RISE_S, DMX_LIGHT_FALL_S,
    DMX_MIN_LEVEL, DMX_ON_LEVEL, DMX_STAGES, SR, STREAM_BAUD,
)
from dmx import dmx_loop, find_dmx_port
from midi import find_serial_port, list_serial_ports, serial_loop
from stream import stream_loop
from presets import load_preset
from state import State
from theremin_push import push_loop


def _resolve_device(substr: str, kind: str) -> int:
    """Resolve a device-name substring to a device index for 'input' or 'output'.
    Exits with the list of candidates if nothing matches -- clearer than PortAudio's
    raw error. Note: under PipeWire the interface is usually reached via the 'default'
    / 'pipewire' device rather than its own name, so prefer leaving this unset and
    selecting the card as the system default."""
    key = "max_input_channels" if kind == "input" else "max_output_channels"
    cands = [(i, d["name"]) for i, d in enumerate(sd.query_devices()) if d[key] > 0]
    hits = [(i, n) for i, n in cands if substr.lower() in n.lower()]
    if not hits:
        avail = "\n".join(f"  [{i}] {n}" for i, n in cands)
        sys.exit(f"no {kind} device matching {substr!r}. Available {kind}s:\n{avail}")
    return hits[0][0]


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--list", action="store_true",
                    help="list serial + audio devices and exit")
    ap.add_argument("--serial", help="serial port (default: first /dev/ttyACM* or ttyUSB*)")
    ap.add_argument("--baud", type=int, default=None,
                    help=f"baud rate (default {STREAM_BAUD} for the value stream, {BAUD} for --midi)")
    ap.add_argument("--midi", action="store_true",
                    help="read the legacy MrDham MIDI firmware (raw MIDI @ 31250) instead of the "
                         "value stream; only needed if the OpenTheremin is reflashed back to MIDI")
    ap.add_argument("--audio", help="audio output device name substring")
    ap.add_argument("--mic", action="store_true",
                    help="capture a sung-voice mic from the sound-card input and run it "
                         "through the same reverb as the wind (opens a full-duplex stream)")
    ap.add_argument("--mic-device",
                    help="input device name substring for --mic (default: system default input)")
    ap.add_argument("--debug", action="store_true",
                    help="print every MIDI message (disables TUI)")
    ap.add_argument("--no-tui", action="store_true",
                    help="don't open the curses TUI; just play with current knobs")
    ap.add_argument("--no-3band", action="store_true",
                    help="start with single-bandpass synth (toggle live with '3')")
    ap.add_argument("--no-gust", action="store_true",
                    help="start with gust LFO off (toggle live with 'g')")
    ap.add_argument("--organ", action="store_true",
                    help="start in pipe-organ mode: additive harmonic voice + tremulant "
                         "instead of the wind voice (toggle live with 'o')")
    ap.add_argument("--spatial", action="store_true",
                    help="start in spatial mode: pitch antenna pans the wind L↔R "
                         "(toggle live with 's'); wind pitch becomes a fixed knob")
    ap.add_argument("--fake", action="store_true",
                    help="trackpad fake mode (no theremin needed): touchpad X = freq, Y = volume. "
                         "If no touchpad is found, drive it from the TUI with the mouse: hold the "
                         "right button and move (X = freq, Y = volume; release = silence)")
    ap.add_argument("--autoplay", action="store_true",
                    help="demo mode (no theremin needed): a background thread plays the synth "
                         "for you with slow random wind gestures (toggle live with 'a')")
    ap.add_argument("--maxautoplay", action="store_true",
                    help="like --autoplay but with the volume pinned full the whole time, so "
                         "only the pitch moves (toggle live with 'A')")
    ap.add_argument("--mute", action="store_true",
                    help="emit silence to the speakers while still driving the dashboard "
                         "(combine with --autoplay --dashboard for a signal-only kiosk; toggle 'm')")
    ap.add_argument("--trackpad-dev",
                    help="path to /dev/input/eventN for the touchpad (default: autodetect)")
    ap.add_argument("--grab", action="store_true",
                    help="(fake mode) grab the touchpad exclusively so it doesn't move the cursor")
    ap.add_argument("--dmx", action="store_true",
                    help="drive a DMX fan via an Enttec DMX USB Pro: full-on while the synth "
                         "makes sound, off when idle (toggle live with 'd')")
    ap.add_argument("--dmx-port",
                    help="Enttec serial port (default: autodetect the DMX USB Pro)")
    ap.add_argument("--dmx-channel", type=int, default=DMX_CHANNEL,
                    help=f"dimmer base address; fan outlets are offsets from it (default {DMX_CHANNEL})")
    ap.add_argument("--dmx-mode", choices=("switch", "dim"), default="switch",
                    help="switch = full-on while there's sound (dimmer channel in switch mode); "
                         "dim = fan speed tracks wind intensity (dimmer channel in gradation mode)")
    ap.add_argument("--dmx-min", type=int, default=DMX_MIN_LEVEL,
                    help=f"dim mode: lowest level that still spins the fan (default {DMX_MIN_LEVEL})")
    ap.add_argument("--no-dmx-light", action="store_false", dest="dmx_light",
                    help="don't drive the Colorbeam RGBW projector that breathes with the wind "
                         f"(on by default with --dmx, at DMX channel {DMX_LIGHT_CHANNEL})")
    ap.add_argument("--dmx-light-channel", type=int, default=DMX_LIGHT_CHANNEL,
                    help=f"projector base address (R; G/B/W follow) (default {DMX_LIGHT_CHANNEL})")
    ap.add_argument("--orchestra", metavar="SCORE.mid",
                    help="conduct mode: the theremin conducts a MIDI score through a "
                         "fluidsynth soundfont instead of making wind. Pitch hand = tempo, "
                         "volume hand = dynamics. Drives no audio stream (fluidsynth owns "
                         "the output); test it with --autoplay or --fake (touchpad).")
    ap.add_argument("--carla", action="store_true",
                    help="orchestra mode: host Carla in-process and drive the VPO SFZ via "
                         "Carla's API (the reliable path on PipeWire). Must run under pw-jack; "
                         "conduct.py handles that and the audio routing. Dynamics ride velocity "
                         "(the API can't send CC), so --articulation is forced to 'fixed'.")
    ap.add_argument("--sfizz", action="store_true",
                    help="orchestra mode: drive one sfizz_jack process per section/articulation "
                         "over native JACK MIDI (highest fidelity -- round-robins, velocity "
                         "crossfades, and CC1 dynamic swells). Must run under pw-jack; the backend "
                         "spawns sfizz and wires audio to the default output itself.")
    ap.add_argument("--midi-out", nargs="?", const="", default=None, metavar="PORT",
                    help="orchestra mode: send MIDI to an external host (Carla/Reaper hosting "
                         "a real sample library like Virtual Playing Orchestra) instead of the "
                         "in-process fluidsynth. Bare --midi-out opens a virtual port the host "
                         "connects to; pass a port-name substring to connect to it directly.")
    ap.add_argument("--soundfont", default=None,
                    help="GM soundfont for --orchestra (default: system default-GM.sf2)")
    ap.add_argument("--orch-gain", type=float, default=0.6,
                    help="fluidsynth master gain for --orchestra (default 0.6)")
    ap.add_argument("--auto", action="store_true",
                    help="orchestra mode: auto-conduct -- play the score at its written tempo and "
                         "full dynamics with no controller (the exhibition demo). Still humanized.")
    ap.add_argument("--no-humanize", action="store_true",
                    help="orchestra mode: disable humanization (timing/velocity/length jitter, "
                         "section drift, micro-rubato). Plays the score machine-perfect.")
    ap.add_argument("--articulation", choices=("fixed", "score"), default="fixed",
                    help="orchestra dynamics mapping. fixed (default): scale note velocity + "
                         "ride CC11 expression -- for GM soundfonts / VPO Standard. score: leave "
                         "the score's velocities intact (so the library reads them as articulation "
                         "cues) and ride CC1 mod wheel for dynamics -- for VPO Performance.")
    ap.add_argument("--dashboard", action="store_true",
                    help="push live readings to the kiosk dashboard API")
    ap.add_argument("--dashboard-url", default="http://localhost:8000/theremin-live",
                    help="dashboard ingest endpoint (default: local FastAPI bridge)")
    args = ap.parse_args()
    if args.baud is None:
        args.baud = BAUD if args.midi else STREAM_BAUD

    if args.list:
        print("Serial ports:")
        for p in list_serial_ports():
            print(f"  {p}")
        print("\nAudio outputs:")
        for i, d in enumerate(sd.query_devices()):
            if d["max_output_channels"] > 0:
                print(f"  [{i}] {d['name']}  ({d['hostapi']})")
        print("\nAudio inputs (for --mic-device):")
        for i, d in enumerate(sd.query_devices()):
            if d["max_input_channels"] > 0:
                print(f"  [{i}] {d['name']}  ({d['hostapi']})")
        return

    sim = False  # True only when no theremin is present and we fall back to a
    # hardware-less autoplay demo (autoplay then drives everything).
    tpad = None
    if args.fake:
        # Fake input has two sources: an evdev touchpad (a real pad surface) and the
        # terminal mouse (hold the right button and drag over the TUI -- handled in
        # tui_loop). A missing/unreadable touchpad is no longer fatal: we fall back to
        # mouse-only fake input, which just needs the curses TUI to be up.
        try:
            from trackpad import open_touchpad, trackpad_loop
            tpad = open_touchpad(args.trackpad_dev)
            port = f"{tpad.path}  [{tpad.name}]"
        except ImportError:
            print("[fake] evdev not installed -- touchpad off, using the terminal mouse "
                  "(right-drag). 'uv pip install --python .venv/bin/python evdev' for the pad.",
                  file=sys.stderr)
            port = "terminal mouse (right-drag)"
        except PermissionError:
            print("[fake] touchpad unreadable (join the 'input' group: sudo usermod -aG input "
                  "$USER) -- using the terminal mouse (right-drag) instead.", file=sys.stderr)
            port = "terminal mouse (right-drag)"
        except FileNotFoundError:
            print("[fake] no touchpad found -- using the terminal mouse (right-drag). "
                  "Pass --trackpad-dev /dev/input/eventN to force a pad.", file=sys.stderr)
            port = "terminal mouse (right-drag)"
        if tpad is None and (args.no_tui or args.debug):
            sys.exit("--fake without a touchpad needs the TUI for mouse input; "
                     "drop --no-tui/--debug, or plug in a readable touchpad.")
    elif args.auto:
        # Auto-conduct ignores all input, so no theremin is required.
        port, sim = "auto-conduct (ideal demo, no controller)", True
    else:
        # Open a real theremin even with --autoplay/--maxautoplay: autoplay is a
        # background gesture generator gated by state.autoplay_on, so the live
        # theremin must stay wired up -- otherwise toggling autoplay off ('a')
        # leaves nothing driving the synth. Fall back to a hardware-less demo only
        # when no theremin is found and autoplay was requested.
        try:
            port = find_serial_port(args.serial)
        except RuntimeError as e:
            if args.autoplay or args.maxautoplay:
                port, sim = "autoplay (simulated, no hardware)", True
            else:
                sys.exit(str(e))

    # Resolve optional device substrings to explicit indices (None = system default).
    in_dev = _resolve_device(args.mic_device, "input") if (args.mic and args.mic_device) else None
    out_dev = _resolve_device(args.audio, "output") if args.audio else None

    state = State()
    # Restore the saved knobs/toggles (preset.json) if present, then let explicit
    # CLI flags force a toggle on top of the saved tuning.
    load_preset(state)
    if args.no_3band:
        state.use_3band = False
    if args.no_gust:
        state.use_gust = False
    if args.organ:
        state.organ_mode = True
    if args.spatial:
        state.spatial_mode = True
    state.autoplay_max = args.maxautoplay
    state.autoplay_on = args.autoplay or args.maxautoplay
    state.muted = args.mute
    state.mic_available = args.mic

    cb = None if args.orchestra else make_audio_callback(state, with_input=args.mic)

    # Input source. A real theremin is wired up whenever one is present (even in
    # autoplay) so toggling autoplay off hands control back to it; `sim` is set only
    # when no theremin was found and we fell back to a hardware-less autoplay demo.
    if args.fake and tpad is not None:
        input_thread = threading.Thread(
            target=trackpad_loop, args=(state, tpad, args.grab), daemon=True
        )
    elif args.fake:
        input_thread = None  # mouse-only fake input; the TUI reads the mouse directly
    elif sim:
        input_thread = None  # no theremin; autoplay is the only input
    else:
        reader = serial_loop if args.midi else stream_loop
        input_thread = threading.Thread(
            target=reader, args=(state, port, args.baud, args.debug), daemon=True
        )
    if input_thread is not None:
        input_thread.start()

    # Rest-corner calibration only makes sense with a real theremin streaming MIDI
    # notes: --fake / --autoplay drive pitch through fake_xy (no note), so there is
    # no resting corner to sample. Started here, it auto-calibrates a couple seconds
    # after launch and holds the synth silent until it knows the rest point.
    calib_stop = threading.Event()
    if input_thread is not None and not args.fake:
        from calibrate import calibrate_loop
        threading.Thread(
            target=calibrate_loop, args=(state, calib_stop), daemon=True
        ).start()

    # Autoplay thread is always started; it only drives the synth while
    # state.autoplay_on is set, so the TUI can toggle demo mode live with 'a'.
    autoplay_stop = threading.Event()
    autoplay_thread = threading.Thread(
        target=autoplay_loop, args=(state, autoplay_stop), daemon=True
    )
    autoplay_thread.start()

    # Orchestra mode: fluidsynth owns the audio output, so there is no sounddevice
    # stream and no wind TUI. The input/autoplay/calibrate threads above still run
    # (they drive target_freq/target_amp), and the sequencer conducts the score from
    # them. Test headless with --autoplay, or hands-on with --fake (a real touchpad).
    if args.orchestra:
        import os
        import tempfile
        from orchestra import (CarlaApiBackend, FluidSynthBackend, MidiOutBackend,
                               SfizzJackBackend, orchestra_loop)

        # Carla/sfizz spew harmless loader warnings to fds 1/2 (Carla loads plugins
        # ASYNCHRONOUSLY, so an in-Python suppress window can't catch them all).
        # Redirect both fds to a log for the whole session and keep the status line
        # on a saved copy of stdout. Same trick the TUI uses.
        status_out = sys.stdout
        saved_out_fd = saved_err_fd = None
        orch_log = None
        if args.carla or args.sfizz:
            log_path = os.path.join(tempfile.gettempdir(), "theremin_orchestra.log")
            orch_log = open(log_path, "w", buffering=1)
            status_out = os.fdopen(os.dup(1), "w", buffering=1)  # terminal, survives the redirect
            saved_out_fd, saved_err_fd = os.dup(1), os.dup(2)
            os.dup2(orch_log.fileno(), 1)
            os.dup2(orch_log.fileno(), 2)

        art_kwargs = ({"dyn_cc": 1, "scale_velocity": False}
                      if args.articulation == "score" else {})
        if args.sfizz:
            vpo = os.path.join(os.path.dirname(__file__), "Virtual-Playing-Orchestra3")
            backend = SfizzJackBackend(vpo)
            art_kwargs = {"dyn_cc": 1}  # CC1 mod-wheel swell; velocity scaling stays on
            print(f"[orchestra] sfizz warnings (harmless) -> {log_path}", file=status_out)
        elif args.carla:
            project = os.path.join(os.path.dirname(__file__), "scores", "orchestra.carxp")
            backend = CarlaApiBackend(project)
            art_kwargs = {}  # the Carla API can't send CC; dynamics ride velocity (fixed)
            print(f"[orchestra] Carla warnings (harmless) -> {log_path}", file=status_out)
        elif args.midi_out is not None:
            backend = MidiOutBackend(port=args.midi_out or None)
        else:
            sf_kwargs = {"soundfont": args.soundfont} if args.soundfont else {}
            backend = FluidSynthBackend(samplerate=SR, gain=args.orch_gain, **sf_kwargs)
        print(f"[orchestra] conducting {args.orchestra}", file=status_out)
        print(f"  output={backend.soundfont}  ({backend.driver})", file=status_out)
        print("  pitch hand = tempo, volume hand = dynamics. ctrl-c to stop.", file=status_out)
        orch_stop = threading.Event()
        orch_thread = threading.Thread(
            target=orchestra_loop, args=(state, args.orchestra, orch_stop, backend),
            kwargs={"debug": args.debug, "humanize": not args.no_humanize,
                    "auto": args.auto, "out": status_out, **art_kwargs},
            daemon=True,
        )
        orch_thread.start()
        try:
            while True:
                time.sleep(0.5)
        except KeyboardInterrupt:
            pass
        orch_stop.set()
        orch_thread.join(timeout=1.0)
        backend.close()
        autoplay_stop.set()
        calib_stop.set()
        print("\n[main] bye", file=status_out)
        if saved_out_fd is not None:  # restore fds
            os.dup2(saved_out_fd, 1)
            os.dup2(saved_err_fd, 2)
            os.close(saved_out_fd)
            os.close(saved_err_fd)
            orch_log.close()
        return

    dmx_stop = threading.Event()
    dmx_thread = None
    if args.dmx:
        try:
            dmx_port = find_dmx_port(args.dmx_port)
        except RuntimeError as e:
            # Don't take the whole synth down because a DMX cable popped out --
            # for the exhibition the wind must keep playing. Warn and run without
            # the fan; the TUI just won't show the 'dmx fan' toggle.
            print(f"[dmx] {e} -- continuing without DMX fan", file=sys.stderr)
            dmx_port = None
        if dmx_port is not None:
            state.dmx_available = True
            state.dmx_on = True
            light = None
            if args.dmx_light:
                light = {
                    "base": args.dmx_light_channel,
                    "color": DMX_LIGHT_COLOR,
                    "floor": DMX_LIGHT_FLOOR, "peak": DMX_LIGHT_PEAK,
                    "full_at": DMX_LIGHT_FULL_AT,
                    "rise_s": DMX_LIGHT_RISE_S, "fall_s": DMX_LIGHT_FALL_S,
                }
            dmx_thread = threading.Thread(
                target=dmx_loop,
                args=(state, dmx_port, args.dmx_channel, DMX_ON_LEVEL, dmx_stop, args.debug),
                kwargs={"proportional": args.dmx_mode == "dim", "min_level": args.dmx_min,
                        "stages": DMX_STAGES, "light": light},
                daemon=True,
            )
            dmx_thread.start()

    push_stop = threading.Event()
    if args.dashboard:
        threading.Thread(
            target=push_loop,
            args=(state, args.dashboard_url, push_stop),
            kwargs={"debug": args.debug},
            daemon=True,
        ).start()

    use_tui = not (args.no_tui or args.debug)

    # --mic opens a full-duplex stream (one mono input channel + stereo out) so the
    # sung voice can share the reverb. Round-trip latency is one block in + one out
    # (~2 x BLOCK / SR); lower BLOCK in config.py if the singer needs tighter monitoring.
    if args.mic:
        stream = sd.Stream(
            samplerate=SR, blocksize=BLOCK, channels=(1, 2), device=(in_dev, out_dev),
            dtype="float32", callback=cb, latency="low",
        )
    else:
        stream = sd.OutputStream(
            samplerate=SR, blocksize=BLOCK, channels=2, device=out_dev,
            dtype="float32", callback=cb, latency="low",
        )
    with stream:
        if use_tui:
            import curses
            import os
            import tempfile
            from tui import tui_loop

            # The MIDI thread and the audio callback (and PortAudio/ALSA beneath it)
            # write diagnostics to stdout/stderr — e.g. "[audio] <status>" on every
            # xrun. While curses owns the terminal those writes scroll it underneath
            # the display, and since curses can't see the scroll the top row appears
            # to duplicate. Curses draws to the tty via fd 1, so we leave fd 1 alone
            # and send stdout (Python) plus stderr (fd 2, incl. C-level spam) to a
            # log file for the lifetime of the TUI, then restore them.
            log_path = os.path.join(tempfile.gettempdir(), "theremin_wind.log")
            logf = open(log_path, "a", buffering=1)
            saved_out, saved_err = sys.stdout, sys.stderr
            saved_err_fd = os.dup(2)
            sys.stdout = sys.stderr = logf
            os.dup2(logf.fileno(), 2)
            try:
                curses.wrapper(tui_loop, state, port, args.baud, args.fake)
            except KeyboardInterrupt:
                pass
            finally:
                os.dup2(saved_err_fd, 2)
                os.close(saved_err_fd)
                sys.stdout, sys.stderr = saved_out, saved_err
                logf.close()
            print(f"[main] TUI diagnostics were logged to {log_path}")
        else:
            print(f"[synth] 3band={state.use_3band} gust={state.use_gust}")
            print("[main] ctrl-c to stop. play your theremin.")
            try:
                while True:
                    time.sleep(0.5)
            except KeyboardInterrupt:
                pass

    autoplay_stop.set()
    push_stop.set()
    calib_stop.set()
    # blackout the fan and let the DMX thread close its port before we exit.
    dmx_stop.set()
    if dmx_thread is not None:
        dmx_thread.join(timeout=0.5)
    print("\n[main] bye")


if __name__ == "__main__":
    main()
