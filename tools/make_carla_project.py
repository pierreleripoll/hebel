#!/usr/bin/env python3
"""Generate a Carla project (.carxp) for orchestra mode, using Carla's own engine
so the output is guaranteed-valid (the .carxp format is serialized by Carla's C++
core, not documented, so hand-writing it is fragile).

It loads the four Virtual Playing Orchestra string SECTION patches (1st/2nd
violin, viola, cello) as separate plugins in continuous-rack mode -- one per
contrapuntal voice -- and Carla auto-routes the mixed audio to the output. Each
patch is a single instrument (NOT all-strings, which layers the whole family per
note into mud). CarlaApiBackend routes each MIDI channel/note to the right plugin.

Run once to (re)create scores/orchestra.carxp:
    .venv/bin/python tools/make_carla_project.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from orchestra import section_sfz_paths  # single source of truth for sections + order

CARLA_PY = "/usr/share/carla"
CARLA_LIB = "/usr/lib/carla/libcarla_standalone2.so"
CARLA_BIN = "/usr/lib/carla"
CARLA_RES = "/usr/lib/carla/resources"

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VPO = os.path.join(REPO, "Virtual-Playing-Orchestra3")
OUT = os.path.join(REPO, "scores", "orchestra.carxp")


def main():
    paths = [os.path.join(VPO, rel) for rel in section_sfz_paths()]
    missing = [p for p in paths if not os.path.isfile(p)]
    if missing:
        sys.exit("SFZ patches not found (install Virtual Playing Orchestra, see "
                 "CARLA_ORCHESTRA.md):\n" + "\n".join(f"  {p}" for p in missing))
    sys.path.insert(0, CARLA_PY)
    from carla_backend import (
        CarlaHostDLL, BINARY_NATIVE, PLUGIN_SFZ, PLUGIN_LV2,
        ENGINE_OPTION_PATH_BINARIES, ENGINE_OPTION_PATH_RESOURCES,
        ENGINE_OPTION_PROCESS_MODE, ENGINE_OPTION_TRANSPORT_MODE,
        ENGINE_OPTION_FORCE_STEREO, ENGINE_PROCESS_MODE_CONTINUOUS_RACK,
        ENGINE_TRANSPORT_MODE_INTERNAL,
    )

    # A hall reverb at the end of the rack glues the dry samples into one space --
    # the single biggest "this sounds like a real orchestra in a room" improvement.
    # gx_zita_rev1 (Fons Adriaensen's Zita-Rev1). DRY_WET_MIX defaults to 0 (dry),
    # so we set it; MID_RT60 is the decay time (concert-hall ~2.3 s).
    REVERB_URI = "http://guitarix.sourceforge.net/plugins/gx_zita_rev1_stereo#_zita_rev1_stereo"
    REVERB_PARAMS = {"DRY_WET_MIX": 0.32, "MID_RT60": 2.3, "LOW_RT60": 3.0, "HF_DAMPING": 7000.0}

    host = CarlaHostDLL(CARLA_LIB, False)
    host.set_engine_option(ENGINE_OPTION_PATH_BINARIES, 0, CARLA_BIN)
    host.set_engine_option(ENGINE_OPTION_PATH_RESOURCES, 0, CARLA_RES)
    host.set_engine_option(ENGINE_OPTION_PROCESS_MODE, ENGINE_PROCESS_MODE_CONTINUOUS_RACK, "")
    host.set_engine_option(ENGINE_OPTION_TRANSPORT_MODE, ENGINE_TRANSPORT_MODE_INTERNAL, "")
    host.set_engine_option(ENGINE_OPTION_FORCE_STEREO, 1, "")

    if not host.engine_init("PulseAudio", "ConductorGen"):
        sys.exit(f"engine_init failed: {host.get_last_error()}")
    try:
        for path in paths:  # load in ORCHESTRA_SECTIONS order so pluginId == section*artic
            name = os.path.splitext(os.path.basename(path))[0]
            if not host.add_plugin(BINARY_NATIVE, PLUGIN_SFZ, path, name, path, 0, None, 0):
                sys.exit(f"add_plugin failed for {name}: {host.get_last_error()}")
        # Hall reverb on the rack bus (after all instruments, so it processes the mix).
        if host.add_plugin(BINARY_NATIVE, PLUGIN_LV2, "", "Hall", REVERB_URI, 0, None, 0):
            rpid = host.get_current_plugin_count() - 1
            for i in range(host.get_parameter_count(rpid)):
                pname = host.get_parameter_info(rpid, i)["name"]
                if pname in REVERB_PARAMS:
                    host.set_parameter_value(rpid, i, REVERB_PARAMS[pname])
            print(f"  + Hall reverb ({REVERB_PARAMS})")
        else:
            print(f"  (reverb skipped: {host.get_last_error()})")
        if not host.save_project(OUT):
            sys.exit(f"save_project failed: {host.get_last_error()}")
    finally:
        host.engine_close()
    print(f"wrote {OUT} with {len(paths)} instrument plugins + reverb:")
    for p in paths:
        print(f"  {os.path.basename(p)}")


if __name__ == "__main__":
    main()
