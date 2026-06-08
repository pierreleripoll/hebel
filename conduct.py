#!/usr/bin/env python3
"""One-command turnkey launcher for orchestra mode with Virtual Playing Orchestra.

The conductor hosts Carla in-process and drives the VPO SFZ through Carla's API
(the reliable path on PipeWire -- the ALSA->JACK MIDI bridge drops events, so we
bypass external MIDI entirely). This launcher:

  1. runs the conductor under pw-jack (so Carla's JACK driver binds to PipeWire),
  2. waits for Carla:audio-out to appear, and pw-links it to the current default
     sink (read live from pactl, so it follows whatever output you've selected).

Usage:
  .venv/bin/python conduct.py                 # real theremin (stream firmware)
  .venv/bin/python conduct.py --fake          # laptop touchpad
  .venv/bin/python conduct.py --auto          # hands-free demo: auto-conduct, ideal tempo/dynamics
  .venv/bin/python conduct.py --score scores/other.mid --fake
Extra args after the known ones are forwarded to theremin_wind.py.
Ctrl-C stops everything and tears the links down.
"""
import argparse
import os
import signal
import subprocess
import sys
import time

REPO = os.path.dirname(os.path.abspath(__file__))
PY = os.path.join(REPO, ".venv", "bin", "python")
DEFAULT_SCORE = os.path.join("scores", "bburg1_1.mid")  # properly orchestrated (vs the piano reduction)


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--score", default=DEFAULT_SCORE, help="MIDI score to conduct")
    args, passthrough = ap.parse_known_args()

    proc = None

    def cleanup(*_):
        # Kill the whole process group so the conductor AND its sfizz_jack children
        # die together, even if we were SIGTERM'd (not a clean Ctrl-C).
        if proc and proc.poll() is None:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                proc.wait(timeout=4)
            except (ProcessLookupError, subprocess.TimeoutExpired):
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except ProcessLookupError:
                    pass
        print("\n[conduct] stopped.")
        sys.exit(0)
    signal.signal(signal.SIGINT, cleanup)
    signal.signal(signal.SIGTERM, cleanup)

    # One process group: the conductor, under pw-jack. It spawns the sfizz_jack
    # instances and wires their MIDI + audio (to the default output) itself, so
    # there's nothing for us to pw-link here. start_new_session groups the children
    # under the conductor so cleanup() can kill them all at once.
    print(f"[conduct] starting conductor (+ sfizz orchestra) on {args.score}...")
    print("[conduct] spawning sfizz instances + loading samples (a few seconds)...")
    cmd = ["pw-jack", PY, "theremin_wind.py", "--orchestra", args.score, "--sfizz", *passthrough]
    proc = subprocess.Popen(cmd, cwd=REPO, start_new_session=True)
    print("[conduct] conducting. Ctrl-C to stop.")

    while True:
        if proc.poll() is not None:
            print("[conduct] conductor exited; shutting down.")
            cleanup()
        time.sleep(0.5)


if __name__ == "__main__":
    main()
