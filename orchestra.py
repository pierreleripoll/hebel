"""Orchestra mode: the theremin conducts a pre-sequenced score instead of
making wind.

Step 1 (this file, for now): a thin fluidsynth backend that loads a General-MIDI
soundfont and plays notes, plus a `__main__` smoke test that runs a few
orchestral sections so we can confirm sound comes out before any gesture logic.

The sequencer thread, ictus detector, and tempo PLL land on top of this backend
in later steps. The wind synth (audio.py) is untouched -- orchestra mode is an
alternate output selected by a flag in theremin_wind.py, not a rewrite.
"""
import contextlib
import math
import os
import random
import shutil
import subprocess
import sys
import threading
import time

import fluidsynth
import mido


@contextlib.contextmanager
def _suppress_fd(fd: int):
    """Temporarily redirect an OS file descriptor (e.g. 2 = stderr) to /dev/null,
    to mute C-library chatter like Carla's SFZ 'unsupported opcode' warnings."""
    saved = os.dup(fd)
    devnull = os.open(os.devnull, os.O_WRONLY)
    try:
        os.dup2(devnull, fd)
        yield
    finally:
        os.dup2(saved, fd)
        os.close(saved)
        os.close(devnull)

from config import (
    FREQ_HI, FREQ_LO, IDLE_TIMEOUT_S, REST_AMP_MARGIN, REST_NOTE_MARGIN,
)
from state import State

# Default GM soundfont on Debian/Ubuntu (libfluidsynth's `fluid-soundfont-gm`
# alternative). Small and plain; swap for FluidR3_GM or a dedicated orchestral
# .sf2 for the exhibition by passing soundfont= to FluidSynthBackend.
DEFAULT_SOUNDFONT = "/usr/share/sounds/sf2/default-GM.sf2"

# fluidsynth audio drivers to try, in order. pipewire-pulse answers "pulseaudio".
DRIVER_CANDIDATES = ("pulseaudio", "pipewire", "alsa", "jack")

# A few General-MIDI programs (0-indexed) by orchestral section, for the smoke
# test and as a convenience map. A real score carries its own programs per track.
GM = {
    "strings": 48,   # String Ensemble 1
    "violin": 40,
    "horns": 60,     # French Horn
    "brass": 61,     # Brass Section
    "trumpet": 56,
    "flute": 73,
    "oboe": 68,
    "clarinet": 71,
    "timpani": 47,
}

# Default instrument remap for orchestra mode, channel -> GM program. Many scores
# (the Bach piano reduction included) put everything on program 0 (piano); this
# turns the whole thing into strings. Uniform String Ensemble is the safe lush
# default; split channels by register here for a richer spread once you know the
# voicing of a given score (e.g. put the bass channel on Cello = 42).
INSTRUMENTS_DEFAULT = {ch: GM["strings"] for ch in range(16)}

# Virtual Playing Orchestra sections, one single-instrument family each (NOT the
# all-* patches, which layer a whole family per note into mud). Each section is
# loaded TWICE -- once per articulation (see ARTICULATIONS) -- and the sequencer
# picks staccato vs sustain per note by its length (ARTIC_THRESHOLD_S): a fast
# detached note plays the staccato sample (immediate attack), a held note plays
# the sustain sample (which can ring). This is what makes both quick passagework
# and slow movements sound right. (name, sfz-path base, lokey, hikey); the actual
# file is f"{base}-{articulation}.sfz".
ORCHESTRA_SECTIONS = [
    ("violin1", "Strings/1st-violin-SEC", 55, 105),
    ("violin2", "Strings/2nd-violin-SEC", 55, 105),
    ("viola",   "Strings/viola-SEC",      48, 93),
    ("cello",   "Strings/cello-SEC",      36, 81),
    ("bass",    "Strings/bass-SEC",       24, 67),
    ("horn",    "Brass/french-horn-SEC",  35, 77),
    ("trumpet", "Brass/trumpet-SEC",      54, 84),
    ("oboe",    "Woodwinds/oboe-SEC",     58, 93),
    ("bassoon", "Woodwinds/bassoon-SEC",  34, 75),
    ("flute",   "Woodwinds/flute-SEC",    60, 98),
    ("clarinet", "Woodwinds/clarinet-SEC", 50, 94),
]
SECTION_INDEX = {name: i for i, (name, *_) in enumerate(ORCHESTRA_SECTIONS)}

# Articulations loaded per section, in this order. The Carla plugin-load order is
# section-major then articulation: pluginId(sec, art) = sec*len(ARTICULATIONS)+art.
ARTICULATIONS = ["staccato", "sustain"]
ARTIC_THRESHOLD_S = 0.30  # notes shorter than this play staccato, longer play sustain


def section_sfz_paths():
    """All SFZ paths in Carla plugin-load order (section-major, articulation-minor)."""
    return [f"{base}-{art}.sfz" for _, base, _, _ in ORCHESTRA_SECTIONS for art in ARTICULATIONS]

# GM program -> VPO section. Properly orchestrated scores (the Brandenburg MIDIs)
# carry a program_change per channel telling us the instrument; we route to the
# matching section. None = drop the channel (no VPO equivalent). A program not
# listed (e.g. 0 = piano in a keyboard reduction) falls back to a string section
# chosen by the channel's register -- see assign_sections().
PROGRAM_TO_SECTION = {
    40: "violin1", 41: "viola", 42: "cello", 43: "bass",       # strings
    56: "trumpet", 60: "horn",                                 # brass
    68: "oboe", 70: "bassoon", 71: "clarinet", 73: "flute",    # woodwinds
    6: None,   # harpsichord continuo -- VPO has no harpsichord, so drop it
}


def assign_sections(chan_info: dict) -> dict:
    """Map each channel -> section name (or None to drop). Known GM program ->
    its instrument; unknown program (piano reduction) -> a string section picked
    by the channel's median pitch, so each contrapuntal voice keeps one timbre."""
    out = {}
    for ch, info in chan_info.items():
        prog = info.get("program")
        if prog in PROGRAM_TO_SECTION:
            out[ch] = PROGRAM_TO_SECTION[prog]
        else:
            med = info.get("median", 60)
            out[ch] = ("violin1" if med >= 67 else "viola" if med >= 55
                       else "cello" if med >= 43 else "bass")
    return out

# Continuous tempo mapping (step 2): the pitch hand's log position 0..1 scales the
# score's own tempo by this multiplier. Geometric so mid-hand sits at ~1x.
TEMPO_MIN_MULT = 0.4   # hand at the bottom of the sweep -> 0.4x the written tempo
TEMPO_MAX_MULT = 2.5   # hand at the top -> 2.5x

# Dynamics: the volume hand 0..1 drives both note-on velocity and CC11 expression
# (so sustained strings swell, not just the attack). Velocity never drops to 0 --
# DYN_FLOOR keeps a played note audible even at the softest hand position.
DYN_FLOOR = 0.30

# Sequencer smoothing time constants (s). Tempo is deliberately sluggish so the
# pulse doesn't jitter; dynamics track the hand a bit faster.
TEMPO_TAU_S = 0.25
DYN_TAU_S = 0.12

SEQ_TICK_S = 0.004  # sequencer loop period (~250 Hz dispatch resolution)

# Humanization (anti-robotic). A real ensemble never plays sample-locked: onsets
# scatter, sections drift apart, attacks and note lengths vary, and the pulse
# breathes. These add that back; re-rolled each time the score loops so repeats
# differ. Tuned subtle -- enough to feel alive, not sloppy.
# Per-note onset jitter and per-channel onset drift are now per-family (strings
# loose, winds tight) -- see FAMILY_TIMING below. These two stay global:
HUMANIZE_VEL = 7            # per-note velocity jitter (gaussian std). Also nudges VPO
                            # Performance between articulations (it reads velocity)
HUMANIZE_DUR = 0.12         # fractional note-length jitter -- varies attack/release + articulation
RUBATO_DEPTH = 0.05         # micro-tempo wander on top of the conducting (+/- fraction)
RUBATO_TAU_S = 3.5          # rubato correlation time (slow breathing)

# Stereo seating: per-section CC10 pan (0=hard left, 64=center, 127=hard right) --
# a modern orchestra from the audience: 1st violins far left through to basses on
# the right, woodwinds across the centre, brass behind. Moderate values keep each
# SEC patch's own recorded width. (sfizz pans on CC10 by default and its
# controllers are global per instance, so one message per instance seats it.)
SECTION_PAN = {
    "violin1": 38, "violin2": 54, "viola": 72, "cello": 86, "bass": 98,
    "flute": 58, "oboe": 64, "clarinet": 70, "bassoon": 76,
    "horn": 44, "trumpet": 82,
}

# Which family each section belongs to, and per-family onset character:
# (mean lag s, onset-jitter std s, ensemble-drift std s). Strings speak a touch
# late and loosely (a big bowed section); brass/woodwinds are tighter and more
# precise. The *relative* lag is what reads as "strings behind the beat, winds on
# top"; absolute values stay small. None = GM backends / unrouted channels.
SECTION_FAMILY = {
    "violin1": "strings", "violin2": "strings", "viola": "strings",
    "cello": "strings", "bass": "strings",
    "horn": "brass", "trumpet": "brass",
    "oboe": "winds", "bassoon": "winds", "flute": "winds", "clarinet": "winds",
}
FAMILY_TIMING = {
    "strings": (0.012, 0.026, 0.018),
    "brass":   (0.005, 0.016, 0.011),
    "winds":   (0.002, 0.013, 0.008),
    None:      (0.006, 0.020, 0.012),
}

# Micro-detune: a few cents of per-section pitch offset (sent once as pitch-bend)
# so unisons aren't phase-locked -- the gentle beating reads as ensemble warmth.
# sfizz's default bend range is +/-2 semitones (200 cents).
SECTION_DETUNE_CENTS = {
    "violin1": -4, "violin2": 5, "viola": -3, "cello": 3, "bass": -2,
    "flute": 4, "oboe": -5, "clarinet": 4, "bassoon": -3,
    "horn": 2, "trumpet": -2,
}
PITCHBEND_CENTER = 8192
PITCHBEND_PER_CENT = 8192 / 200.0

# Legato: let a note ring LEGATO_OVERLAP_S into the next note of the same voice
# when their gap is under LEGATO_GAP_S, so lyrical lines connect instead of
# sounding detached -- but only sustain-length notes (>= ARTIC_THRESHOLD_S), so
# crisp staccato runs keep their gaps and fast attack. Repeated pitches are left
# alone (they retrigger). The overlap is small enough not to muddy the harmony.
LEGATO_GAP_S = 0.08
LEGATO_OVERLAP_S = 0.045


class FluidSynthBackend:
    """Owns a fluidsynth Synth + loaded soundfont. Notes go out on GM channels.

    All methods are thread-safe in the sense fluidsynth itself is: the synth runs
    its own audio thread, so noteon/noteoff/cc can be called from the sequencer
    thread directly.
    """

    def __init__(self, soundfont: str = DEFAULT_SOUNDFONT, samplerate: int = 48000,
                 driver: str | None = None, gain: float = 0.6, reverb: bool = True,
                 chorus: bool = True):
        self.fs = fluidsynth.Synth(samplerate=float(samplerate), gain=gain)
        self.driver = self._start(driver)
        self.sfid = self.fs.sfload(soundfont)
        if self.sfid == -1:
            raise RuntimeError(f"failed to load soundfont: {soundfont}")
        self.soundfont = soundfont
        # A concert-hall reverb + gentle chorus make a plain GM soundfont sound far
        # lusher (sustained strings especially); independent of which .sf2 is loaded.
        if reverb:
            self.fs.set_reverb(roomsize=0.78, damping=0.4, width=1.0, level=0.6)
        if chorus:
            self.fs.set_chorus(nr=3, level=0.35, speed=0.25, depth=8.0, type=0)

    def _start(self, driver: str | None) -> str:
        candidates = (driver,) if driver else DRIVER_CANDIDATES
        last_err: Exception | None = None
        for d in candidates:
            try:
                self.fs.start(driver=d)
                return d
            except Exception as e:  # pyfluidsynth raises on a dead driver
                last_err = e
        raise RuntimeError(f"no working fluidsynth audio driver "
                           f"(tried {candidates}): {last_err}")

    def program(self, chan: int, preset: int, bank: int = 0):
        """Select a GM program (instrument) on a channel."""
        self.fs.program_select(chan, self.sfid, bank, preset)

    def noteon(self, chan: int, key: int, vel: int, dur: float | None = None):
        self.fs.noteon(chan, key, max(0, min(127, int(vel))))

    def noteoff(self, chan: int, key: int):
        self.fs.noteoff(chan, key)

    def cc(self, chan: int, ctrl: int, val: int):
        self.fs.cc(chan, ctrl, max(0, min(127, int(val))))

    def all_notes_off(self):
        for ch in range(16):
            self.fs.cc(ch, 123, 0)

    def close(self):
        self.all_notes_off()
        self.fs.delete()


class MidiOutBackend:
    """Drop-in replacement for FluidSynthBackend that sends MIDI to an external
    host (Carla, Reaper, ...) instead of rendering audio in-process. Same method
    surface, so orchestra_loop is unchanged.

    With port=None it creates an ALSA *virtual* output port the host connects to
    (the conductor shows up as an input in Carla's patchbay). Pass an existing
    port-name substring to connect to it directly instead.

    For a multi-section library like Virtual Playing Orchestra, load each section
    as its own plugin in Carla and assign it a MIDI channel; this backend just
    routes our channels (the Bach reduction uses 0-3). program_change is still sent
    for GM hosts but most sampled libraries ignore it (the channel picks the patch).
    """

    PORT_NAME = "Theremin Conductor"

    def __init__(self, port: str | None = None):
        if port:
            matches = [n for n in mido.get_output_names() if port.lower() in n.lower()]
            if not matches:
                avail = "\n".join(f"  {n}" for n in mido.get_output_names())
                raise RuntimeError(f"no MIDI output matching {port!r}. Available:\n{avail}")
            self.out = mido.open_output(matches[0])
            self.port_name = matches[0]
            self.virtual = False
        else:
            self.out = mido.open_output(self.PORT_NAME, virtual=True)
            self.port_name = self.PORT_NAME
            self.virtual = True
        # for the status banner, mirroring FluidSynthBackend.soundfont/driver
        self.soundfont = f"(external: {self.port_name})"
        self.driver = "midi-out"

    def program(self, chan: int, preset: int, bank: int = 0):
        if bank:
            self.out.send(mido.Message("control_change", channel=chan, control=0, value=bank))
        self.out.send(mido.Message("program_change", channel=chan, program=preset))

    def noteon(self, chan: int, key: int, vel: int, dur: float | None = None):
        self.out.send(mido.Message("note_on", channel=chan, note=int(key),
                                   velocity=max(0, min(127, int(vel)))))

    def noteoff(self, chan: int, key: int):
        self.out.send(mido.Message("note_off", channel=chan, note=int(key), velocity=0))

    def cc(self, chan: int, ctrl: int, val: int):
        self.out.send(mido.Message("control_change", channel=chan, control=int(ctrl),
                                   value=max(0, min(127, int(val)))))

    def all_notes_off(self):
        for ch in range(16):
            self.out.send(mido.Message("control_change", channel=ch, control=123, value=0))

    def close(self):
        self.all_notes_off()
        self.out.close()


class CarlaApiBackend:
    """Hosts a Carla engine in-process and drives it through Carla's Python API.

    This is the path that actually works on a PipeWire box: notes go straight to
    the plugin via send_midi_note (the ALSA->JACK MIDI *bridge* drops events, so
    external MIDI to Carla:events-in is unreliable -- the API bypasses it). The
    process MUST run under pw-jack so the JACK driver binds to PipeWire; audio
    appears as Carla:audio-out1,2 which conduct.py pw-links to the output.

    Each section is loaded twice (staccato + sustain); noteon picks the articulation
    from the note's length. API limitation: send_midi_note is note-only (no CC), so
    dynamics ride note velocity (the conductor's `fixed` mode), not CC1/CC11.
    """

    CARLA_PY = "/usr/share/carla"
    CARLA_LIB = "/usr/lib/carla/libcarla_standalone2.so"
    CARLA_BIN = "/usr/lib/carla"
    CARLA_RES = "/usr/lib/carla/resources"

    def __init__(self, project: str, gain: float = 1.27):  # 1.27 = Carla's max plugin volume; VPO runs quiet
        import sys
        sys.path.insert(0, self.CARLA_PY)
        from carla_backend import (
            CarlaHostDLL, ENGINE_OPTION_PATH_BINARIES, ENGINE_OPTION_PATH_RESOURCES,
            ENGINE_OPTION_PROCESS_MODE, ENGINE_OPTION_TRANSPORT_MODE,
            ENGINE_PROCESS_MODE_CONTINUOUS_RACK, ENGINE_TRANSPORT_MODE_INTERNAL,
        )
        self.h = CarlaHostDLL(self.CARLA_LIB, False)
        self.h.set_engine_option(ENGINE_OPTION_PATH_BINARIES, 0, self.CARLA_BIN)
        self.h.set_engine_option(ENGINE_OPTION_PATH_RESOURCES, 0, self.CARLA_RES)
        self.h.set_engine_option(ENGINE_OPTION_PROCESS_MODE, ENGINE_PROCESS_MODE_CONTINUOUS_RACK, "")
        self.h.set_engine_option(ENGINE_OPTION_TRANSPORT_MODE, ENGINE_TRANSPORT_MODE_INTERNAL, "")
        if not self.h.engine_init("JACK", "Carla"):
            raise RuntimeError(f"Carla engine_init(JACK) failed: {self.h.get_last_error()} "
                               f"(run under pw-jack?)")
        # Loading the SFZ plugins prints a wall of harmless "unsupported opcode"
        # warnings from Carla's C++ core (fd 2). Silence fd 2 just for the load.
        with _suppress_fd(2):
            ok = self.h.load_project(project)
        if not ok and self.h.get_current_plugin_count() < 1:
            self.h.engine_close()
            raise RuntimeError(f"Carla load_project failed: {self.h.get_last_error()}")
        self.n_plugins = self.h.get_current_plugin_count()
        for pid in range(self.n_plugins):
            self.h.set_active(pid, True)
            self.h.set_volume(pid, gain)
        self.n_artic = len(ARTICULATIONS)
        self.stac_idx = ARTICULATIONS.index("staccato") if "staccato" in ARTICULATIONS else 0
        self.sus_idx = ARTICULATIONS.index("sustain") if "sustain" in ARTICULATIONS else 0
        # Per-section ranges (one entry per ORCHESTRA_SECTIONS section).
        self.section_ranges = [(lo, hi) for _, _, lo, hi in ORCHESTRA_SECTIONS]
        # channel -> section index, set per-score by configure_routing(); a channel
        # absent (or mapped to None) is dropped.
        self.ch_to_section: dict[int, int | None] = {}
        # remember which (plugin, send-channel, folded key) each sounding note used,
        # so note-off targets exactly the note-on (articulation + fold are decided
        # at note-on and must match).
        self._sounding: dict[tuple[int, int], tuple[int, int, int]] = {}
        self.soundfont = f"(Carla in-process, {self.n_plugins} plugins / {len(ORCHESTRA_SECTIONS)} sections: {project})"
        self.driver = "carla-jack"

    def configure_routing(self, ch_to_section: dict):
        """Set channel -> section-index routing for the loaded score (None drops)."""
        self.ch_to_section = dict(ch_to_section)

    @staticmethod
    def _send_channel(chan: int) -> int:
        # Keep source channels distinct (so parts sharing a section don't steal each
        # other's voices) but avoid MIDI channel 9, which hosts treat as drums.
        return 15 if chan == 9 else (chan & 0x0F)

    def _fold(self, sec: int, key: int) -> int:
        """Octave-fold a note into the section's range so a stray out-of-range note
        stays on its own instrument (right timbre) instead of going silent."""
        lo, hi = self.section_ranges[sec]
        while key < lo:
            key += 12
        while key > hi:
            key -= 12
        return max(lo, min(hi, key))

    def program(self, chan: int, preset: int, bank: int = 0):
        pass  # sections are fixed plugins; routing is by channel, not program

    def noteon(self, chan: int, key: int, vel: int, dur: float | None = None):
        sec = self.ch_to_section.get(chan)
        if sec is None:
            return  # channel dropped (e.g. harpsichord continuo) or not routed yet
        # Retrigger of a still-sounding key (humanization can overlap two notes of
        # the same channel+key): release the previous voice first so its later
        # note-off can't be swallowed by this one's bookkeeping, leaking a stuck note.
        prev = self._sounding.pop((chan, int(key)), None)
        if prev is not None:
            ppid, psch, pk = prev
            self.h.send_midi_note(ppid, psch, pk, 0)
        art = self.stac_idx if (dur is not None and dur < ARTIC_THRESHOLD_S) else self.sus_idx
        pid = sec * self.n_artic + art
        sch = self._send_channel(chan)
        k = self._fold(sec, int(key))
        self.h.send_midi_note(pid, sch, k, max(1, min(127, int(vel))))
        self._sounding[(chan, int(key))] = (pid, sch, k)

    def noteoff(self, chan: int, key: int):
        hit = self._sounding.pop((chan, int(key)), None)
        if hit is None:
            return
        pid, sch, k = hit
        self.h.send_midi_note(pid, sch, k, 0)

    def cc(self, chan: int, ctrl: int, val: int):
        pass  # not supported by the standalone API; dynamics ride velocity instead

    def all_notes_off(self):
        for pid, sch, k in list(self._sounding.values()):
            self.h.send_midi_note(pid, sch, k, 0)
        self._sounding.clear()

    def close(self):
        self.all_notes_off()
        self.h.engine_close()


class SfizzJackBackend:
    """Highest-fidelity backend: one sfizz_jack process per section x articulation,
    driven over native JACK MIDI (notes + CC). sfizz honors the round-robins,
    velocity crossfades and filters that Carla's built-in SFZ engine skips -- so
    repeated notes vary (no machine-gun) and louder notes are brighter, far more
    natural. CC1 reaches the patches too, so the volume hand can swell sustained
    notes. Must run under pw-jack so python-jack and the sfizz clients share
    PipeWire's JACK graph; audio is wired to the current default output.
    """
    SFIZZ_BIN = os.path.expanduser("~/.local/bin/sfizz_jack")
    # Hall reverb. Preferred: jconvolver (a JACK convolution engine) folding a real
    # concert-hall impulse response -- a true room, not an algorithm. Falls back to
    # the Zita algorithmic reverb in jalv when jconvolver or the IR aren't present.
    JCONV_BIN = "jconvolver"
    IR_PATH = "/usr/share/gx_head/sounds/greathall.wav"  # stereo 48k hall IR (ships with gx_head)
    WET_GAIN = 0.5  # convolution send level (dry is unity); tune to taste
    # jalv fallback: DRY_WET defaults to 0, so we set it; MID_RT60 is the decay.
    REVERB_URI = "http://guitarix.sourceforge.net/plugins/gx_zita_rev1_stereo#_zita_rev1_stereo"
    REVERB_CONTROLS = {"DRY_WET_MIX": 0.32, "MID_RT60": 2.3, "LOW_RT60": 3.0, "HF_DAMPING": 7000.0}

    def __init__(self, vpo_root: str, gain: float = 1.0, reverb: bool = True):
        import jack
        if not os.path.isfile(self.SFIZZ_BIN):
            raise RuntimeError(f"sfizz_jack not found at {self.SFIZZ_BIN} -- build it (see CARLA_ORCHESTRA.md)")
        self.n_artic = len(ARTICULATIONS)
        self.stac_idx = ARTICULATIONS.index("staccato") if "staccato" in ARTICULATIONS else 0
        self.sus_idx = ARTICULATIONS.index("sustain") if "sustain" in ARTICULATIONS else 0
        self.section_ranges = [(lo, hi) for _, _, lo, hi in ORCHESTRA_SECTIONS]
        # instance index = section * n_artic + articulation
        self.instances = [(f"vpo_{name}_{art}", os.path.join(vpo_root, f"{base}-{art}.sfz"))
                          for name, base, _, _ in ORCHESTRA_SECTIONS for art in ARTICULATIONS]
        self.procs = []
        for cn, sfz in self.instances:
            if not os.path.isfile(sfz):
                self.close()
                raise RuntimeError(f"missing SFZ: {sfz}")
            # Prefix pw-jack so each sfizz client binds to PipeWire's JACK (env
            # inheritance alone isn't reliable). sfizz_jack reads stdin and quits on
            # EOF, so give it an open pipe we never close. stderr -> per-instance log.
            log = open(f"/tmp/sfizz_{cn}.log", "w")
            self.procs.append(subprocess.Popen(
                ["pw-jack", self.SFIZZ_BIN, "--client_name", cn, "--num_voices", "48", sfz],
                stdin=subprocess.PIPE, stdout=log, stderr=log))

        self.client = jack.Client("Conductor")

        # Hall reverb as a JACK client named "vporev". Convolution (jconvolver + a
        # real IR) when both are present -- a genuine room; otherwise the Zita
        # algorithm in jalv. Both quit on stdin EOF, so keep the pipe open (jalv also
        # takes `set` commands on it for dry/wet + decay).
        self.reverb_proc = None
        self.use_conv = bool(reverb and shutil.which(self.JCONV_BIN)
                             and os.path.isfile(self.IR_PATH))
        if self.use_conv:
            # jconvolver is pure-wet: a 2-in/2-out true-stereo convolver reading the
            # IR's two channels. Partition is auto-adjusted if it's not the JACK
            # period; maxsize comfortably exceeds the IR length.
            conf = "/tmp/vpo_jconv.conf"
            with open(conf, "w") as f:
                f.write(f"/convolver/new 2 2 {self.client.blocksize} 262144\n")
                f.write(f"/impulse/read 1 1 {self.WET_GAIN} 0 0 0 1 {self.IR_PATH}\n")
                f.write(f"/impulse/read 2 2 {self.WET_GAIN} 0 0 0 2 {self.IR_PATH}\n")
            rlog = open("/tmp/sfizz_reverb.log", "w")
            self.reverb_proc = subprocess.Popen(
                ["pw-jack", self.JCONV_BIN, "-N", "vporev", conf],
                stdin=subprocess.PIPE, stdout=rlog, stderr=rlog)
        elif reverb:
            rlog = open("/tmp/sfizz_reverb.log", "w")
            self.reverb_proc = subprocess.Popen(
                ["pw-jack", "jalv", "-n", "vporev", self.REVERB_URI],
                stdin=subprocess.PIPE, stdout=rlog, stderr=rlog)

        self.ports = [self.client.midi_outports.register(f"out{i}") for i in range(len(self.instances))]
        self.queues = [[] for _ in self.instances]
        self.lock = threading.Lock()

        @self.client.set_process_callback
        def _process(frames):
            with self.lock:
                for i, port in enumerate(self.ports):
                    port.clear_buffer()
                    if self.queues[i]:
                        for ev in self.queues[i]:
                            try:
                                port.write_midi_event(0, ev)
                            except jack.JackError:
                                break
                        self.queues[i] = []

        self.client.activate()
        self._connect(jack)
        self.ch_to_section: dict[int, int | None] = {}
        self._sounding: dict[tuple[int, int], tuple[int, int, int]] = {}
        rev = "convolution" if self.use_conv else ("zita" if self.reverb_proc else "dry")
        self.soundfont = f"(sfizz: {len(self.instances)} JACK instances, {rev} reverb, seated)"
        self.driver = "sfizz-jack"

    def _connect(self, jack):
        need = {cn for cn, _ in self.instances}
        if self.reverb_proc is not None:
            need.add("vporev")
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            have = {p.name.split(":")[0] for p in self.client.get_ports(is_input=True)}
            if need <= have:
                break
            time.sleep(0.2)
        # Physical playback ports = the current default output (PipeWire exposes the
        # active sink here). Their JACK names are the card description, not the pactl
        # node name, so just take the first stereo pair.
        pb = sorted(p.name for p in
                    self.client.get_ports(is_audio=True, is_input=True, is_physical=True))[:2]
        # Reverb wiring. Detect the reverb's stereo in/out ports by name (jalv uses
        # in/in1/out/out1, jconvolver uses in-1/in-2/out-1/out-2) so this is engine-
        # agnostic. Convolution is pure wet, so sfizz also feeds the sink directly
        # (dry) and the convolver output adds the wet tail; jalv mixes dry/wet itself.
        if self.reverb_proc is not None:
            rev_in = sorted(p.name for p in
                            self.client.get_ports("vporev:", is_audio=True, is_input=True))[:2]
            rev_out = sorted(p.name for p in
                             self.client.get_ports("vporev:", is_audio=True, is_output=True))[:2]
            for outn, d in zip(rev_out, pb):
                try:
                    self.client.connect(outn, d)
                except jack.JackError:
                    pass
            inst_dst = list(rev_in) + (list(pb) if self.use_conv else [])
            if not self.use_conv:
                self._set_reverb()
        else:
            inst_dst = pb
        for i, (cn, _) in enumerate(self.instances):
            try:
                self.client.connect(self.ports[i], f"{cn}:input")
            except jack.JackError:
                pass
            # output_1 -> all left destinations, output_2 -> all right destinations.
            for outn, side in ((f"{cn}:output_1", inst_dst[0::2]), (f"{cn}:output_2", inst_dst[1::2])):
                for d in side:
                    try:
                        self.client.connect(outn, d)
                    except jack.JackError:
                        pass
        self._seat_and_tune()

    def _seat_and_tune(self):
        """Seat each section in the stereo field (CC10 pan) and apply its micro-detune
        (pitch-bend), once. sfizz controllers are global per instance, so a single
        message on channel 0 sets the whole section."""
        with self.lock:
            for i in range(len(self.instances)):
                name = ORCHESTRA_SECTIONS[i // self.n_artic][0]
                pan = SECTION_PAN.get(name, 64)
                bend = max(0, min(16383, int(round(
                    PITCHBEND_CENTER + SECTION_DETUNE_CENTS.get(name, 0) * PITCHBEND_PER_CENT))))
                self.queues[i].append(bytes([0xB0, 10, pan]))
                self.queues[i].append(bytes([0xE0, bend & 0x7F, (bend >> 7) & 0x7F]))

    def _set_reverb(self):
        try:
            for sym, val in self.REVERB_CONTROLS.items():
                self.reverb_proc.stdin.write(f"set {sym} {val}\n".encode())
            self.reverb_proc.stdin.flush()
        except (BrokenPipeError, OSError):
            pass

    def configure_routing(self, ch_to_section: dict):
        self.ch_to_section = dict(ch_to_section)

    @staticmethod
    def _send_channel(chan: int) -> int:
        return 15 if chan == 9 else (chan & 0x0F)

    def _fold(self, sec: int, key: int) -> int:
        lo, hi = self.section_ranges[sec]
        while key < lo:
            key += 12
        while key > hi:
            key -= 12
        return max(lo, min(hi, key))

    def program(self, chan: int, preset: int, bank: int = 0):
        pass

    def noteon(self, chan: int, key: int, vel: int, dur: float | None = None):
        sec = self.ch_to_section.get(chan)
        if sec is None:
            return
        # Retrigger of a still-sounding key (humanization can overlap two notes of
        # the same channel+key): release the previous voice first so its later
        # note-off can't be swallowed by this one's bookkeeping, leaking a stuck note.
        prev = self._sounding.pop((chan, int(key)), None)
        art = self.stac_idx if (dur is not None and dur < ARTIC_THRESHOLD_S) else self.sus_idx
        inst = sec * self.n_artic + art
        sch = self._send_channel(chan)
        k = self._fold(sec, int(key))
        with self.lock:
            if prev is not None:
                pinst, psch, pk = prev
                self.queues[pinst].append(bytes([0x80 | psch, pk, 0]))
            self.queues[inst].append(bytes([0x90 | sch, k, max(1, min(127, int(vel)))]))
        self._sounding[(chan, int(key))] = (inst, sch, k)

    def noteoff(self, chan: int, key: int):
        hit = self._sounding.pop((chan, int(key)), None)
        if hit is None:
            return
        inst, sch, k = hit
        with self.lock:
            self.queues[inst].append(bytes([0x80 | sch, k, 0]))

    def cc(self, chan: int, ctrl: int, val: int):
        sec = self.ch_to_section.get(chan)
        if sec is None:
            return
        sch = self._send_channel(chan)
        ev = bytes([0xB0 | sch, ctrl & 0x7F, max(0, min(127, int(val)))])
        with self.lock:
            for art in range(self.n_artic):
                self.queues[sec * self.n_artic + art].append(ev)

    def all_notes_off(self):
        if not hasattr(self, "queues"):
            return
        with self.lock:
            for inst, sch, k in list(self._sounding.values()):
                self.queues[inst].append(bytes([0x80 | sch, k, 0]))
            self._sounding.clear()

    def close(self):
        try:
            self.all_notes_off()
            time.sleep(0.1)
        except Exception:
            pass
        try:
            self.client.deactivate()
            self.client.close()
        except Exception:
            pass
        procs = list(getattr(self, "procs", []))
        if getattr(self, "reverb_proc", None) is not None:
            procs.append(self.reverb_proc)
        for p in procs:
            try:
                p.terminate()
            except Exception:
                pass


def load_score(path: str):
    """Flatten a MIDI file into a time-ordered note event list in *score seconds*.

    Iterating a mido.MidiFile yields messages in playback order with `.time` as a
    delta in seconds that already accounts for the file's full tempo map -- so the
    sequencer just walks a playhead in seconds and scales it by the live tempo
    multiplier, honouring written ritardandi/accelerandi for free. Program changes
    are dropped (orchestra mode sets its own instruments); only note on/off remain.

    Returns (events, length_s, chan_info) where events is a list of
    (sec, on, chan, key, vel) sorted by time, and chan_info maps each channel to
    {"program": first program_change or None, "median": median note pitch} -- used
    to route channels to instruments (assign_sections()).
    """
    mid = mido.MidiFile(path)
    events = []
    programs: dict[int, int] = {}
    pitches: dict[int, list] = {}
    t = 0.0
    for msg in mid:
        t += msg.time
        if msg.type == "program_change":
            programs.setdefault(msg.channel, msg.program)
        elif msg.type == "note_on" and msg.velocity > 0:
            events.append((t, True, msg.channel, msg.note, msg.velocity))
            pitches.setdefault(msg.channel, []).append(msg.note)
        elif msg.type == "note_off" or (msg.type == "note_on" and msg.velocity == 0):
            events.append((t, False, msg.channel, msg.note, 0))
    chan_info = {}
    for ch, ps in pitches.items():
        ps_sorted = sorted(ps)
        chan_info[ch] = {"program": programs.get(ch),
                         "median": ps_sorted[len(ps_sorted) // 2]}
    return events, t, chan_info


def pair_notes(events):
    """Pair note-on/off events into notes: [(onset_s, dur_s, chan, key, vel)].
    Used by the humanizer, which perturbs whole notes (onset + length together)
    rather than independent on/off events."""
    pending: dict[tuple[int, int], tuple[float, int]] = {}
    notes = []
    for t, on, ch, key, vel in events:
        if on:
            pending[(ch, key)] = (t, vel)
        else:
            start = pending.pop((ch, key), None)
            if start is not None:
                ot, ov = start
                notes.append((ot, max(0.03, t - ot), ch, key, ov))
    return notes


def apply_legato(notes):
    """Lengthen sustain-length notes to overlap the next note in the same voice
    when they're nearly contiguous, so lyrical lines connect instead of sounding
    detached. Staccato-length notes and repeated pitches are left alone (the latter
    would just retrigger). Input/output: [(onset_s, dur_s, chan, key, vel)]."""
    by_ch: dict[int, list] = {}
    for i, (onset, dur, ch, key, vel) in enumerate(notes):
        by_ch.setdefault(ch, []).append(i)
    dur_out = [n[1] for n in notes]
    for idxs in by_ch.values():
        idxs.sort(key=lambda i: notes[i][0])
        for a, b in zip(idxs, idxs[1:]):
            oa, da, _, ka, _ = notes[a]
            ob = notes[b][0]
            kb = notes[b][3]
            gap = ob - (oa + da)
            if 0.0 <= gap <= LEGATO_GAP_S and kb != ka and da >= ARTIC_THRESHOLD_S:
                dur_out[a] = (ob - oa) + LEGATO_OVERLAP_S
    return [(o, dur_out[i], ch, key, vel)
            for i, (o, dur, ch, key, vel) in enumerate(notes)]


def orchestra_loop(state: State, score_path: str, stop_event, backend: FluidSynthBackend,
                   instruments: dict[int, int] | None = None, debug: bool = False,
                   status: bool = True, dyn_cc: int = 11, scale_velocity: bool = True,
                   humanize: bool = True, auto: bool = False, out=None):
    """Conduct a score: the theremin's pitch hand sets tempo, the volume hand sets
    dynamics. Runs as a daemon thread, mirroring the other *_loop input threads.

    Reads target_freq/target_amp (NOT cur_freq/cur_amp -- those are smoothed inside
    the wind audio callback, which doesn't run in orchestra mode) and does its own
    smoothing + presence gate. When nobody is playing (input idle, or the live
    reading sits in the calibrated rest corner) the playhead freezes: the orchestra
    holds, sustaining whatever was sounding, and resumes when a hand returns.

    Step 2 maps tempo continuously from hand height; the ictus beat-tracker
    (step 3) replaces that mapping while keeping everything else here intact.
    """
    out = out or sys.stdout
    events, length_s, chan_info = load_score(score_path)
    used_channels = sorted({ch for _, _, ch, _, _ in events})
    assignment = assign_sections(chan_info)  # channel -> section name or None

    if hasattr(backend, "configure_routing"):
        # Carla: route each channel to its instrument's plugin.
        backend.configure_routing({ch: SECTION_INDEX[name] for ch, name in assignment.items()
                                   if name in SECTION_INDEX})
    else:
        # GM backends (fluidsynth / midi-out): set each channel's GM program from
        # the file so the right instruments play; piano/none falls back to strings.
        for ch in used_channels:
            prog = chan_info.get(ch, {}).get("program")
            backend.program(ch, prog if prog else GM["strings"])
            backend.cc(ch, 7, 100)
    if debug:
        desc = ", ".join(f"ch{ch}:{assignment.get(ch)}" for ch in used_channels)
        print(f"[orchestra] {os.path.basename(score_path)}: {len(events)} events, "
              f"{length_s:.1f}s, {len(used_channels)} channels -> {desc}", file=out, flush=True)

    log_fc = math.log(FREQ_HI) - math.log(FREQ_LO)

    # Always work from paired notes so every event carries its note length (the
    # backend needs it to pick staccato vs sustain). The humanizer perturbs whole
    # notes (onset/length/velocity) + drifts sections apart, re-rolled each cycle so
    # loops aren't identical; with humanize off the notes pass through unchanged.
    rng = random.Random()
    # Connect lyrical lines (legato) once on the base notes, then jitter per cycle.
    notes = apply_legato(pair_notes(events))
    # Each channel's family drives its onset character (strings late & loose, winds
    # tight); unrouted/GM channels fall back to the None profile.
    ch_family = {ch: SECTION_FAMILY.get(assignment.get(ch)) for ch in used_channels}

    def build_events():
        chan_off = ({ch: rng.gauss(0.0, FAMILY_TIMING.get(ch_family.get(ch), FAMILY_TIMING[None])[2])
                     for ch in used_channels} if humanize else {})
        evs = []
        for onset, dur, ch, key, vel in notes:
            if humanize:
                lag, jit, _ = FAMILY_TIMING.get(ch_family.get(ch), FAMILY_TIMING[None])
                o = max(0.0, onset + lag + rng.gauss(0.0, jit) + chan_off.get(ch, 0.0))
                d = max(0.03, dur * (1.0 + rng.gauss(0.0, HUMANIZE_DUR)))
                v = int(max(1, min(127, round(vel + rng.gauss(0.0, HUMANIZE_VEL)))))
            else:
                o, d, v = onset, dur, vel
            evs.append((o, True, ch, key, v, d))      # note-on carries duration
            evs.append((o + d, False, ch, key, 0, 0.0))
        evs.sort(key=lambda e: e[0])
        return evs

    events = build_events()

    playhead = 0.0           # position in the score, in seconds
    idx = 0                  # next event to dispatch
    tempo_mult = 1.0         # smoothed
    dyn = 0.0                # smoothed dynamics 0..1
    rubato_state = 0.0       # slow random-walk tempo wander (micro-rubato)
    was_present = False      # edge-detect the play->hold transition (cut, don't drone)
    last_expr = {ch: -1 for ch in used_channels}  # last CC11 sent, to throttle

    last_wall = time.monotonic()
    last_msg_count = -1
    last_change_wall = last_wall
    last_status_wall = last_wall

    while not stop_event.is_set():
        now = time.monotonic()
        dt = now - last_wall
        last_wall = now

        with state.lock:
            tf = state.target_freq
            ta = state.target_amp
            msg_count = state.msg_count
            note = state.note
            rest_amp, rest_note = state.rest_amp, state.rest_note
            calibrating = state.calibrating
            autoplay_on = state.autoplay_on

        # Presence: fresh input within IDLE_TIMEOUT_S, and not parked in the rest
        # corner (loud + low = no hands). Mirrors audio.py's gate. Autoplay is a
        # legitimate self-player whose gestures look like the rest corner, so skip
        # the rest test while it drives (see audio.py for the same carve-out).
        if msg_count != last_msg_count:
            last_msg_count = msg_count
            last_change_wall = now
        idle = (now - last_change_wall) > IDLE_TIMEOUT_S
        resting = (
            not autoplay_on
            and rest_amp is not None
            and ta >= rest_amp - REST_AMP_MARGIN
            and (rest_note is None or note is None or note <= rest_note + REST_NOTE_MARGIN)
        )
        present = not idle and not resting and not calibrating

        # Tempo target from the pitch hand's log position; 0 (hold) when not present.
        tilt = max(0.0, min(1.0, (math.log(max(FREQ_LO, min(FREQ_HI, tf))) - math.log(FREQ_LO)) / log_fc))
        tempo_target = (TEMPO_MIN_MULT * (TEMPO_MAX_MULT / TEMPO_MIN_MULT) ** tilt) if present else 0.0
        # Dynamics follow the volume hand only while present; frozen on pause so a
        # hand pulled off the instrument (volume reads loud) can't crescendo the hold.
        dyn_target = max(0.0, min(1.0, ta)) if present else dyn

        # Auto-conduct (exhibition demo): ignore the controller and play the piece at
        # its written tempo and full dynamics -- the score's own velocities give the
        # shape, humanization gives the life. A good performance with nobody there.
        if auto:
            present = True
            tempo_target = 1.0
            dyn_target = 1.0

        # Going play -> hold: cut the notes that are currently sounding. The playhead
        # freezes below, so their note-offs (which lie in the frozen future) would
        # never fire -- and VPO sustain samples loop, so a held note would drone /
        # repeat forever even after the hand is gone. Resume re-attacks fresh notes.
        if was_present and not present:
            backend.all_notes_off()
        was_present = present

        a_tempo = 1.0 - math.exp(-dt / TEMPO_TAU_S)
        a_dyn = 1.0 - math.exp(-dt / DYN_TAU_S)
        tempo_mult += (tempo_target - tempo_mult) * a_tempo
        dyn += (dyn_target - dyn) * a_dyn

        # Micro-rubato: a slow random-walk wobble on the effective tempo (the pulse
        # breathing), applied to the playhead advance only -- not to tempo_mult, so
        # the conductor's hand stays in full control. Skipped when not humanizing.
        rubato_mod = 1.0
        if humanize:
            ra = 1.0 - math.exp(-dt / RUBATO_TAU_S)
            rubato_state = (1.0 - ra) * rubato_state + ra * rng.gauss(0.0, 1.0)
            norm = math.sqrt((2.0 - ra) / ra) if ra > 0 else 1.0
            rubato_mod = 1.0 + RUBATO_DEPTH * math.tanh(rubato_state * norm * 0.7)

        # Advance only while present: on hold the playhead must not creep, or the
        # tempo_mult ritard tail would keep dispatching note-ons into the silence.
        if present:
            playhead += dt * tempo_mult * rubato_mod

        # Dispatch every event the playhead has reached.
        while idx < len(events) and events[idx][0] <= playhead:
            _, on, ch, key, vel, dur = events[idx]
            if on:
                # scale_velocity off (e.g. VPO Performance): leave the score's
                # velocity intact so the library can read it as an articulation cue,
                # and express dynamics purely through dyn_cc below.
                v = int(round(vel * (DYN_FLOOR + (1.0 - DYN_FLOOR) * dyn))) if scale_velocity else vel
                backend.noteon(ch, key, max(1, min(127, v)), dur)  # dur picks staccato/sustain
            else:
                backend.noteoff(ch, key)
            idx += 1

        # Loop the score for the exhibition: clear hanging notes and restart. Re-roll
        # the humanization so each repeat has fresh, different imperfections.
        if idx >= len(events):
            backend.all_notes_off()
            if humanize:
                events = build_events()  # fresh imperfections each repeat
            playhead = 0.0
            idx = 0

        # Ride the dynamics CC (11=expression for GM/Standard; 1=mod wheel for VPO
        # Performance) so sustained notes swell with the volume hand.
        expr = int(round(dyn * 127))
        for ch in used_channels:
            if expr != last_expr[ch]:
                backend.cc(ch, dyn_cc, expr)
                last_expr[ch] = expr

        # Live one-line status (no curses; a carriage-return readout) so the player
        # gets feedback without the wind TUI. PLAY/HOLD shows the presence gate.
        if status and (now - last_status_wall) >= 0.1:
            last_status_wall = now
            bar = "#" * int(dyn * 20)
            print(f"\r[orchestra] {'PLAY' if present else 'HOLD'}  "
                  f"tempo {tempo_mult:4.2f}x  dyn {dyn:4.2f} |{bar:<20}|  "
                  f"{playhead:5.1f}/{length_s:.0f}s   ", end="", file=out, flush=True)

        time.sleep(SEQ_TICK_S)

    if status:
        print(file=out)
    backend.all_notes_off()


def _smoke_test():
    """Play a short tutti so we can hear that the soundfont + driver work:
    a string chord, a horn line over it, a flute figure, and a timpani hit."""
    print("starting fluidsynth backend...")
    be = FluidSynthBackend()
    print(f"  driver={be.driver}  soundfont={be.soundfont}  sfid={be.sfid}")

    # one channel per section
    ch_strings, ch_horns, ch_flute, ch_timp = 0, 1, 2, 3
    be.program(ch_strings, GM["strings"])
    be.program(ch_horns, GM["horns"])
    be.program(ch_flute, GM["flute"])
    be.program(ch_timp, GM["timpani"])

    # C major triad in the strings (C3 E3 G3 C4), swelling in
    chord = [48, 52, 55, 60]
    print("strings: C major swell")
    for k in chord:
        be.noteon(ch_strings, k, 70)
    time.sleep(2.0)

    # horn entrance over the held chord
    print("horns: rising line")
    for k in (55, 57, 60):
        be.noteon(ch_horns, k, 90)
        time.sleep(0.5)
        be.noteoff(ch_horns, k)

    # flute figure
    print("flute: figure")
    for k in (72, 76, 79, 84):
        be.noteon(ch_flute, k, 80)
        time.sleep(0.25)
        be.noteoff(ch_flute, k)

    # timpani punctuation + release the chord
    print("timpani + release")
    be.noteon(ch_timp, 36, 110)
    time.sleep(0.2)
    be.noteoff(ch_timp, 36)
    time.sleep(1.5)
    for k in chord:
        be.noteoff(ch_strings, k)
    time.sleep(1.0)

    print("done.")
    be.close()


if __name__ == "__main__":
    _smoke_test()
