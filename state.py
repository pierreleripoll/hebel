"""Shared mutable state between the input thread, audio callback, and TUI.

Everything that crosses thread boundaries lives here, guarded by `State.lock`.
The audio callback snapshots all values it needs once per block under the lock,
then synthesizes without holding it.
"""
import threading

from config import (
    AFS_MAX_DEPTH, AFS_MAX_NOTCHES, AFS_ON, AFS_SENSITIVITY,
    AMP_RISE_S, ATTACK_S, DRIVE, FREQ_HI, FREQ_LO, GUST_DEPTH, GUST_LAYERS, GUST_TAU_S,
    EOLIAN_DEPTH, HIGH_BAND_GAIN, HIGH_FC, HIGH_Q, INERTIA_MAX_ADD_S, LOW_FC, LOW_Q, MID_FC_HI, MID_FC_LO,
    MIC_SHIFT_HZ, MID_Q_MAX, NOTE_HI, NOTE_LO, ORGAN_AIR, ORGAN_BRIGHTNESS,
    ORGAN_FALL_S, ORGAN_HOLD, ORGAN_LEVEL, ORGAN_NOTE, ORGAN_OCTAVE, ORGAN_RISE_S, ORGAN_THRESHOLD,
    MIC_DAMPING, MIC_EQ_BANDS, MIC_GAIN, MIC_GATE, MIC_ROOM, MIC_SEND,
    ORGAN_WIND, Q_DRIFT_DEPTH, Q_DRIFT_TAU_S, RELEASE_S,
    REVERB_BASS, REVERB_DAMPING, REVERB_MIX, REVERB_ROOM,
    STEREO_WIDTH, STORM, STREAM_PITCH_FULL, STREAM_VOL_FULL, SUBSONIC_HP_HZ,
    WIND_GAIN, TREM_DEPTH, TREM_PITCH, TREM_RATE, VOL_CURVE,
)


class State:
    def __init__(self):
        self.lock = threading.Lock()
        # MIDI-driven
        self.target_freq = 800.0
        self.target_amp = 0.0
        self.cur_freq = 800.0
        self.cur_amp = 0.0
        self.attack_s = ATTACK_S  # auto-wind spin-up time (TUI knob)
        self.release_s = RELEASE_S  # auto-wind fade-out time (TUI knob)
        # Inertia on amplitude RISES (TUI knobs). amp_rise_s is the anti-blast slew on
        # louder hand positions (config.py AMP_RISE_S); inertia_add_s is the extra
        # wind-machine spin-up lag added after a long idle (INERTIA_MAX_ADD_S). Both
        # default to the exhibition values; lower them for snappy live play.
        self.amp_rise_s = AMP_RISE_S
        self.inertia_add_s = INERTIA_MAX_ADD_S
        self.vol_curve = VOL_CURVE  # exponent shaping the 0..127 volume into amplitude
        self.note: int | None = None
        self.pitch_bend = 0  # signed: -8192..+8191
        self.last_cc: tuple[int, int] | None = None
        self.msg_count = 0  # bumped per MIDI message; the audio gate watches it for idle
        # rest-corner calibration (calibrate.py): the sampled resting reading (loudest
        # volume + lowest note = no hands). None until calibrated; the audio gate
        # silences the wind while the live reading sits within a margin of this corner.
        self.rest_amp: float | None = None
        self.rest_note: float | None = None
        self.calibrate_request = False  # TUI 'c' -> resample the rest point
        self.calibrating = False        # True while sampling (holds the synth silent)
        # feature toggles (TUI-editable)
        self.use_3band = True
        self.use_gust = True
        self.use_fifth = False
        self.third_mode = 0  # 0=off, 1=minor (6:5), 2=major (5:4)
        self.organ_mode = False  # additive pipe-organ voice (replaces the wind voice)
        self.autoplay_on = False  # demo mode: a background thread plays the synth for you
        self.autoplay_max = False  # maxautoplay: autoplay but volume pinned full, only pitch moves
        self.muted = False  # silence the audio output while still driving sound_level (dashboard-only)
        self.mic_available = False  # set True by --mic; gates the TUI mic toggle
        self.mic_on = True  # --mic only: when off, the mic block is dropped (no dry add, no reverb, no EQ)
        self.afs_on = AFS_ON  # automatic anti-Larsen notch bank (--mic only)
        self.afs_freeze_request = False  # TUI 'F' sets it; the audio callback consumes it
        self.afs_notches: list[float] = []  # active notch centre freqs, published by the callback
        # solo: isolate one or more audio layers to learn what each knob does.
        # Keys: "low"/"mid"/"high" (the 3 wind bands), "bourdon", "organ". Empty set
        # = everything plays. The audio callback mixes only the soloed components.
        self.solo: set[str] = set()
        # knobs (TUI-editable)
        self.low_fc = LOW_FC
        self.low_q = LOW_Q
        self.high_fc = HIGH_FC
        self.high_q = HIGH_Q
        self.mid_fc_lo = MID_FC_LO
        self.mid_fc_hi = MID_FC_HI
        self.gust_depth = GUST_DEPTH
        self.gust_tau_s = GUST_TAU_S
        self.gust_layers = GUST_LAYERS  # fractal turbulence layers (1 = single slow swell)
        self.eolian_depth = EOLIAN_DEPTH  # gust lifts the formant pitch (Strouhal); 0 = fixed
        self.q_drift_depth = Q_DRIFT_DEPTH
        self.q_drift_tau_s = Q_DRIFT_TAU_S
        self.drive = DRIVE
        self.high_band_gain = HIGH_BAND_GAIN
        self.mid_q_max = MID_Q_MAX
        # storm macro: depth of how strongly the played volume morphs the wind's
        # character (breeze <-> storm). Plain scalar -- the per-block scaling lives in
        # the audio callback (it depends on the live amp, which setters can't see).
        self.storm = STORM
        self.tone_level = 0.0  # bourdon voice (pitched-wind intervals) added on top of wind
        self.bourdon_q = 12.0  # higher = narrower whistle, more pitched; lower = airier
        # organ mode knobs (only active when organ_mode is on)
        self.organ_hold = ORGAN_HOLD      # hold one fixed note (organ_note) instead of tracking the theremin
        self.organ_note = ORGAN_NOTE      # the held note as a MIDI number (used when organ_hold is on)
        self.organ_octave = ORGAN_OCTAVE  # octave of the lowest organ note (-3 = deep pedal)
        self.organ_brightness = ORGAN_BRIGHTNESS  # 0 = dark/bassy, 1 = full bright chorus
        self.organ_air = ORGAN_AIR        # resonant "air in the metal tube" amount
        self.organ_wind = ORGAN_WIND      # how strongly the wind's gusting drives the organ
        self.organ_level = ORGAN_LEVEL    # overall organ loudness vs the wind (lower = discreet)
        self.organ_threshold = ORGAN_THRESHOLD  # wind level the swell must exceed to wake the organ
        self.organ_rise_s = ORGAN_RISE_S  # how long strong wind must hold before the organ arrives
        self.organ_fall_s = ORGAN_FALL_S  # how long the organ lingers after the wind eases
        self.trem_depth = TREM_DEPTH      # gentle periodic tremulant amplitude
        self.trem_rate = TREM_RATE        # tremulant rate (Hz)
        self.trem_pitch = TREM_PITCH      # periodic pitch vibrato (fractional)
        # Newer wind-organ knobs (see wind_organ/params.py for what each one does).
        # The defaults are the Params defaults, so the sound stays the same.
        self.gust_bright = 0.0
        self.gust_sweep_s = 0.0
        self.buffet_depth = 0.0
        self.buffet_hz = 12.0
        self.whistles = 0
        self.whistle_level = 0.5
        self.whistle_q = 30.0
        self.whistle_track = 0.5
        self.wind_chord = 0.0
        self.wind_chord_q = 40.0
        self.organ_gate = 1.0
        self.organ_chord = ""
        self.organ_fade_s = 1.0
        self.organ_ranks = 1
        self.organ_beat_hz = 0.3
        self.organ_spread = 0.0
        self.organ_harm7 = 0.0
        self.organ_tone_hz = 0.0
        self.organ_follow = 1.0
        self.organ_organic = 0.0
        self.organ_cavity = 0.0
        self.reverb_ir = ""
        # spatial mode: pitch antenna keeps its normal pitch role; volume antenna (CC)
        # drives stereo pan position. Amplitude stays at the note-on velocity level.
        self.spatial_mode = False
        self.target_position = 0.5  # 0..1, 0 = full left, 1 = full right
        self.cur_position = 0.5
        self.pan_floor = 0.15  # minimum gain on the "off" side; 0 = hard pan, 0.5 = barely panned
        # stereo width: drive L/R with independent noise (correlated by 1-width) so
        # the wind becomes an enveloping field (0 = dual mono, 1 = fully decorrelated).
        self.stereo_width = STEREO_WIDTH
        # reverb (stereo 16-line FDN on the output bus, after drive). mix=0 bypasses.
        self.reverb_mix = REVERB_MIX        # wet/dry blend (0 = off)
        self.reverb_room = REVERB_ROOM      # decay length / room size
        self.reverb_damping = REVERB_DAMPING  # high-freq damping of the tail
        self.reverb_bass = REVERB_BASS        # low-end bloom: lows ring longer (0 = neutral)
        # master gain on the wind bus only (post-drive/reverb, pre-mic), so the wind
        # can be balanced against the sung voice without touching the mic level/reverb.
        self.wind_gain = WIND_GAIN
        # subsonic high-pass cutoff on the final output bus (speaker protection): raise
        # it to strip more inaudible sub-bass that over-drives the woofer ("cone flutter"
        # at loud, low pitch). The audible wind body sits at LOW_FC=110 Hz, so up to ~80
        # Hz stays clean; higher trades body for excursion safety.
        self.subsonic_hp_hz = SUBSONIC_HP_HZ
        # microphone (sung voice), only live with --mic. Added clean (never through the
        # wind's tanh drive), with its OWN reverb instance: same room/damping as the
        # wind but an independent wet level. mic_gain=0 -> reverb-only, for use with the
        # interface's zero-latency hardware monitoring of the dry voice.
        self.mic_gain = MIC_GAIN            # dry voice level (0 = none / hardware monitoring)
        self.mic_send = MIC_SEND            # voice reverb wet level (independent of reverb_mix)
        self.mic_room = MIC_ROOM            # voice reverb room size (independent of the wind)
        self.mic_damping = MIC_DAMPING      # voice reverb damping (darker tail tames howl)
        self.mic_gate = MIC_GATE            # noise gate threshold on the mic (anti-Larsen)
        # Anti-Larsen: automatic notch suppressor + frequency shifter (both --mic only).
        self.afs_sensitivity = AFS_SENSITIVITY  # one dial -> detection threshold + persistence
        self.afs_max_depth = AFS_MAX_DEPTH      # deepest notch (dB)
        self.afs_max_notches = AFS_MAX_NOTCHES  # max simultaneously active notches
        self.mic_shift_hz = MIC_SHIFT_HZ        # SSB voice frequency shift (0 = off)
        # Parametric EQ on the mic (4 peaking bands, each Fc/Q/gain dB). Flat (0 dB)
        # = transparent. Stored as flat attrs so the TUI knob list and preset save
        # pick them up unchanged; mic_eq_bands() gathers them for the audio callback.
        for i, (fc, q, g) in enumerate(MIC_EQ_BANDS, start=1):
            setattr(self, f"mic_eq{i}_fc", fc)
            setattr(self, f"mic_eq{i}_q", q)
            setattr(self, f"mic_eq{i}_gain", g)
        # macros: setting these writes through to the fine knobs above.
        # Defaults of 1.0 reproduce the historical "stormy" sound; 1.0 maps to the
        # same fine-knob values just assigned, so direct-set bypasses the setter.
        self._brightness = 1.0
        self._whistle = 1.0
        # exposed for the TUI; written by the audio callback each block.
        self.cur_tilt = 0.0
        # DMX fan output (opt-in via --dmx). The audio callback writes sound_level
        # (gated output amplitude) each block; the DMX thread reads it to decide
        # whether the fan is on. dmx_available is set once the thread is running;
        # dmx_on is the live TUI toggle ('d') gating actual output.
        self.sound_level = 0.0
        self.dmx_available = False
        self.dmx_on = False
        # Raw mic input RMS (full-duplex only), published by the audio callback before
        # any gate/EQ/gain so the TUI can show an at-a-glance "is the mic capturing?"
        # meter independent of mic_gain/mic_send. 0 when output-only.
        self.mic_level = 0.0

    @property
    def brightness(self) -> float:
        return self._brightness

    @brightness.setter
    def brightness(self, v: float):
        # 0 = dark/calm, 1 = bright/stormy. Maps to high_band_gain and drive.
        self._brightness = v
        self.high_band_gain = HIGH_BAND_GAIN * v
        self.drive = 0.5 + (DRIVE - 0.5) * v

    @property
    def whistle(self) -> float:
        return self._whistle

    @whistle.setter
    def whistle(self, v: float):
        # 0 = no resonance/howl, 1 = full whistle ramp. Maps to high_q and mid_q_max.
        self._whistle = v
        self.high_q = 1.0 + (HIGH_Q - 1.0) * v
        self.mid_q_max = MID_Q_MAX * v

    def mic_eq_bands(self) -> list[tuple[float, float, float]]:
        """The mic parametric-EQ bands as (Fc, Q, gain dB). Call under State.lock
        (the audio callback snapshots it inside its lock block)."""
        return [(getattr(self, f"mic_eq{i}_fc"), getattr(self, f"mic_eq{i}_q"),
                 getattr(self, f"mic_eq{i}_gain")) for i in range(1, len(MIC_EQ_BANDS) + 1)]

    def _shape_amp(self, norm: float) -> float:
        """Map a normalized 0..1 volume (from MIDI velocity / CC) to amplitude via
        the vol_curve exponent, so soft levels get most of the input travel."""
        return max(0.0, min(1.0, norm)) ** self.vol_curve

    def recompute_freq(self):
        if self.note is None:
            return
        bend_semis = self.pitch_bend / 8192.0 * 2.0  # default ±2 semitones
        n = max(NOTE_LO, min(NOTE_HI, self.note + bend_semis))
        ratio = (n - NOTE_LO) / (NOTE_HI - NOTE_LO)
        self.target_freq = FREQ_LO * (FREQ_HI / FREQ_LO) ** ratio

    def note_on(self, note: int, vel: int):
        self.note = note
        self.recompute_freq()
        if self.target_amp == 0.0:
            self.target_amp = self._shape_amp(vel / 127.0)

    def note_off(self, note: int):
        if self.note == note:
            self.note = None
            self.target_amp = 0.0

    def pitch_wheel(self, lsb: int, msb: int):
        self.pitch_bend = ((msb << 7) | lsb) - 8192
        self.recompute_freq()

    def cc(self, num: int, val: int):
        self.last_cc = (num, val)
        if num in (120, 123):  # All Sound Off / All Notes Off -> the mute button
            self.note = None
            self.target_amp = 0.0
            return
        if num in (1, 7, 11, 74):
            if self.spatial_mode:
                # left hand = pan; amp stays at its note-on value.
                self.target_position = val / 127.0
            else:
                self.target_amp = self._shape_amp(val / 127.0)

    def stream_input(self, pitch_raw: int, vol_raw: int, playing: bool):
        """Continuous-value input from the custom --stream firmware (stream.py).

        pitch_raw/vol_raw are the firmware's linearized pitch/volume. We map them
        onto the same note/target_amp pipeline the MIDI path uses, so rest-corner
        calibration (calibrate.py) and the audio gate work unchanged: at rest the
        hands are far -> volume reads loud and pitch reads low, which is exactly the
        corner calibrate.py samples. `playing` is the instrument's mute button."""
        # A live reading is presence, like an incoming MIDI message: bump msg_count.
        self.msg_count += 1
        if self.autoplay_on:
            # autoplay owns the synth; ignore the live theremin (see midi.py).
            return
        ratio = max(0.0, min(1.0, pitch_raw / STREAM_PITCH_FULL))
        # Store a continuous "note" so recompute_freq + the rest-corner gate (which
        # compares note <= rest_note + margin) keep working without a real MIDI note.
        self.note = NOTE_LO + ratio * (NOTE_HI - NOTE_LO)
        self.pitch_bend = 0
        self.recompute_freq()
        if not playing:
            self.target_amp = 0.0
            return
        self.target_amp = self._shape_amp(vol_raw / STREAM_VOL_FULL)

    def fake_xy(self, x_norm: float, y_norm: float):
        """Trackpad fake-input: x ∈ [0,1] → freq (log). Y is amp normally;
        in spatial mode Y → pan position and amp is held constant while touching."""
        x_norm = max(0.0, min(1.0, x_norm))
        y_norm = max(0.0, min(1.0, y_norm))
        # A finger on the trackpad is "presence" the same way incoming MIDI is: bump
        # msg_count so the auto-wind idle gate (audio.py) keeps the sound alive while
        # touching, and lets it fade once the finger lifts (trackpad sets amp to 0).
        self.msg_count += 1
        self.target_freq = FREQ_LO * (FREQ_HI / FREQ_LO) ** x_norm
        if self.spatial_mode:
            self.target_position = y_norm
            self.target_amp = 0.7
        else:
            self.target_amp = self._shape_amp(y_norm)
