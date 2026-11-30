"""Real-time audio: the theremin side of the synth.

The sound itself (wind, bourdon, organ, reverb, speaker protection) comes from the
wind-organ engine (github.com/pierreleripoll/wind-organ). This module wraps it with
everything that belongs to the instrument:

    theremin targets -> smoothing + amplitude-rise slew
    -> presence gate (idle timeout, rest corner, calibration) + restart inertia
    -> WindOrgan.voice()   wind + bourdon + organ, saturated
    -> WindOrgan.room()    reverb, wind_gain
    -> + sung-voice mic (gate, EQ, anti-Larsen, its own reverb), --mic only
    -> WindOrgan.protect() subsonic high-pass + limiter
    -> optional stereo pan (spatial mode)

The knobs live on State under the same names as wind_organ.Params; the callback
copies them into a Params once per block, under the lock.
"""
import math
import sys
from dataclasses import fields

import numpy as np
from scipy.signal import lfilter
from wind_organ import Params, StereoReverb, WindOrgan

from config import (
    AMP_EPS, BLOCK, IDLE_TIMEOUT_S,
    INERTIA_IDLE_FULL_S, MIC_GATE_ATTACK_S, MIC_GATE_RELEASE_S,
    MIC_SHIFT_TAPS, REST_AMP_MARGIN,
    REST_NOTE_MARGIN, SMOOTH_MS, SR,
)
from feedback import FeedbackSuppressor, FrequencyShifter
from state import State

PARAM_NAMES = [f.name for f in fields(Params) if f.name != "solo"]

# Voice-reverb high-cut driven by mic_damping (anti-Larsen). A one-pole low-pass on
# the signal feeding the voice reverb, ON TOP of the reverb's own internal damping, so
# mic_damping is a strong "darkness" control: it kills the top end where Larsen howls
# without touching the dry voice. mic_damping=0 -> ~no cut; 1 -> aggressive (FC_LO).
MIC_DAMP_FC_HI = 18000.0
MIC_DAMP_FC_LO = 900.0


def pan_gains(position: float, n_channels: int, floor: float = 0.0) -> tuple[float, ...]:
    """Per-channel gains for a mono source panned to `position` ∈ [0, 1].

    Stereo: equal-power L/R pan (cos/sin), then clamped from below by `floor`
    so neither earbud ever goes silent at extreme pan. Surround layouts
    (quad / 5.1) would extend this with VBAP over a speaker-angle table.
    """
    p = max(0.0, min(1.0, position))
    if n_channels == 2:
        return (max(floor, math.cos(p * math.pi / 2.0)),
                max(floor, math.sin(p * math.pi / 2.0)))
    return tuple(1.0 / math.sqrt(n_channels) for _ in range(n_channels))


def build_peaking_biquad(fc: float, Q: float, gain_db: float, sr: int):
    """RBJ peaking (bell) EQ: a boost/cut of gain_db at fc with bandwidth set by Q.
    gain_db = 0 is the identity filter (flat). Used by the mic parametric EQ."""
    A = 10.0 ** (gain_db / 40.0)
    w0 = 2.0 * math.pi * min(fc, sr * 0.45) / sr
    cos_w0 = math.cos(w0)
    alpha = math.sin(w0) / (2.0 * max(Q, 1e-4))
    b = np.array([1.0 + alpha * A, -2.0 * cos_w0, 1.0 - alpha * A], dtype=np.float64)
    a = np.array([1.0 + alpha / A, -2.0 * cos_w0, 1.0 - alpha / A], dtype=np.float64)
    return b / a[0], a / a[0]


def make_audio_callback(state: State, with_input: bool = False):
    """Audio callback. Reads feature flags + knobs from State each block, so a
    TUI thread can mutate them live.

    with_input=True returns a full-duplex callback (sd.Stream): it receives the
    sound-card input (a sung-voice mic) and mixes it clean into the output, with
    its own reverb. with_input=False returns the output-only callback
    (sd.OutputStream)."""
    # Each Params field needs a State attribute. Check it here, before the stream
    # starts: an error inside the callback only aborts the stream, and the curses
    # TUI hides the traceback, so you would just get silence.
    missing = [n for n in PARAM_NAMES if not hasattr(state, n)]
    if missing:
        raise RuntimeError(f"State has no attribute for these wind-organ Params: "
                           f"{', '.join(missing)}. Add them to state.py.")

    # The wind/organ voice, its reverb and the speaker protection. The sung voice
    # gets its OWN reverb instance, with an independent room/damping and wet level.
    synth = WindOrgan(SR)
    mic_reverb = StereoReverb(SR) if with_input else None
    # Anti-Larsen on the sung voice: an automatic notch suppressor and a frequency
    # shifter, both live only with --mic (see feedback.py). Like mic_reverb, they
    # live in this closure so they are single-threaded with the audio callback.
    afs = FeedbackSuppressor(SR, BLOCK) if with_input else None
    fshift = FrequencyShifter(SR, MIC_SHIFT_TAPS) if with_input else None

    tau_blocks = (SMOOTH_MS / 1000.0) * SR / BLOCK
    alpha_smooth = 1.0 - math.exp(-1.0 / max(tau_blocks, 1.0))
    # The amplitude-RISE slew (anti-blast) and restart inertia are live TUI knobs
    # (state.amp_rise_s / state.inertia_add_s), so alpha_amp_up is recomputed per
    # block from the snapshot below rather than fixed here.
    # mic noise-gate envelope (anti-Larsen), carried across blocks; fast attack, slow
    # release so word tails aren't chopped. 0 = closed (muted), 1 = open.
    gate_env = 0.0
    gate_atk_alpha = 1.0 - math.exp(-(BLOCK / SR) / max(MIC_GATE_ATTACK_S, 1e-4))
    gate_rel_alpha = 1.0 - math.exp(-(BLOCK / SR) / max(MIC_GATE_RELEASE_S, 1e-4))
    mic_lp_zi = np.zeros(1)  # one-pole high-cut state for the voice reverb send
    # Per-band biquad state for the mic parametric EQ, carried across blocks so a
    # live knob change doesn't click. Mono voice -> length-2 zi per band.
    mic_eq_zi = [np.zeros(2) for _ in range(4)] if with_input else []

    # auto-wind presence gate (see config.py): the firmware stops sending MIDI when
    # no hand is near, so we fade the output out once messages stop arriving.
    presence = 0.0
    last_msg_count = 0
    blocks_since_msg = 0
    idle_secs = 0.0  # accumulated idle time -> restart inertia (see config.py)

    def _process(outdata, frames, mic):
        """Synthesize one block into outdata. mic is the input block (frames, mono)
        for full-duplex, or None when output-only."""
        nonlocal presence, last_msg_count, blocks_since_msg, idle_secs, gate_env, mic_lp_zi

        with state.lock:
            p = Params(**{n: getattr(state, n) for n in PARAM_NAMES},
                       solo=frozenset(state.solo))
            tf, ta = state.target_freq, state.target_amp
            attack_s = state.attack_s
            release_s = state.release_s
            amp_rise_s = state.amp_rise_s
            inertia_add_s = state.inertia_add_s
            msg_count = state.msg_count
            note = state.note
            rest_amp, rest_note = state.rest_amp, state.rest_note
            calibrating = state.calibrating
            autoplay_on = state.autoplay_on
            spatial_mode = state.spatial_mode
            mic_gain = state.mic_gain
            mic_send = state.mic_send
            mic_room = state.mic_room
            mic_damping = state.mic_damping
            mic_gate = state.mic_gate
            mic_on = state.mic_on
            if mic is not None and not mic_on:
                mic = None  # toggled off: drop the whole mic block (dry, reverb, EQ)
            mic_eq = state.mic_eq_bands() if mic is not None else None
            afs_on = state.afs_on
            afs_sensitivity = state.afs_sensitivity
            afs_max_depth = state.afs_max_depth
            afs_max_notches = state.afs_max_notches
            mic_shift_hz = state.mic_shift_hz
            afs_freeze = state.afs_freeze_request
            state.afs_freeze_request = False  # consume the one-shot 'F' request
            muted = state.muted
            tp = state.target_position
            pan_floor = state.pan_floor

        # idle = no new MIDI messages for IDLE_TIMEOUT_S (firmware went quiet).
        fresh_msg = msg_count != last_msg_count
        if fresh_msg:
            last_msg_count = msg_count
            blocks_since_msg = 0
        else:
            blocks_since_msg += 1
        idle = blocks_since_msg >= IDLE_TIMEOUT_S * SR / BLOCK

        # Rest-corner gate: at rest (no hands) the instrument streams max volume +
        # lowest note -- the corner of the control space. Once calibrated, a reading
        # within a margin of that corner means nobody is playing, so we silence the
        # wind the same way the idle timeout does (the firmware doesn't go quiet at
        # rest, so the idle gate alone never catches this). `calibrating` holds it
        # silent while the rest point is sampled, including the first seconds after
        # launch -- which is what stops the synth blasting on boot.
        # Autoplay is a legitimate self-player: its loud+low gestures (and pinned-full
        # maxautoplay) look exactly like the rest corner, and fake_xy never refreshes
        # `note` so it stays frozen low -- so the rest gate would wrongly silence the
        # demo. While autoplay drives the synth, skip the rest gate entirely; presence
        # is kept alive by fake_xy bumping msg_count (the idle gate still applies).
        resting = (
            not autoplay_on
            and rest_amp is not None
            and ta >= rest_amp - REST_AMP_MARGIN
            and (rest_note is None or note is None or note <= rest_note + REST_NOTE_MARGIN)
        )
        gated_off = resting or calibrating

        # amplitude-rise slew from the live knob (0 s = instant rise, no anti-blast).
        rise_blocks = amp_rise_s * SR / BLOCK
        alpha_amp_up = 1.0 - math.exp(-1.0 / max(rise_blocks, 1.0))

        state.cur_freq += (tf - state.cur_freq) * alpha_smooth
        # Asymmetric amplitude slew. The volume antenna reads "hand far = loud", so
        # pulling a hand off the instrument (or just standing away) spikes the target
        # toward full. Amplitude only rises slowly (alpha_amp_up) and only while fresh
        # MIDI keeps arriving AND we aren't gated off -- so a yanked hand can't reach
        # full, a stale loud target can't keep pushing the wind up across an input gap,
        # and the resting corner never charges cur_amp toward max behind the gate.
        # Falling (hand nearing the volume antenna = quieter) stays fast so the wind
        # can still be cut by hand.
        if ta > state.cur_amp:
            if fresh_msg and not gated_off:
                state.cur_amp += (ta - state.cur_amp) * alpha_amp_up
        else:
            state.cur_amp += (ta - state.cur_amp) * alpha_smooth
        state.cur_position += (tp - state.cur_position) * alpha_smooth

        if idle or gated_off:
            # nobody playing: fade out, and bank idle time as restart inertia.
            idle_secs = min(idle_secs + BLOCK / SR, INERTIA_IDLE_FULL_S)
            rel_tau_blocks = max(release_s, 0.05) * SR / BLOCK
            presence += (0.0 - presence) * (1.0 - math.exp(-1.0 / rel_tau_blocks))
            if presence < AMP_EPS:
                presence = 0.0  # truly silent
        else:
            # spin up from zero like a wind machine overcoming inertia: the longer it
            # sat idle, the slower the restart (ATTACK_S + up to INERTIA_MAX_ADD_S).
            # Once spun up (presence ~ full) the banked inertia is spent, so play is
            # fully responsive again until the next long idle.
            inertia = min(idle_secs / INERTIA_IDLE_FULL_S, 1.0)
            eff_attack_s = attack_s + inertia_add_s * inertia
            att_tau_blocks = max(eff_attack_s, 0.01) * SR / BLOCK
            presence += (1.0 - presence) * (1.0 - math.exp(-1.0 / att_tau_blocks))
            if presence >= 1.0 - AMP_EPS:
                idle_secs = 0.0

        f = max(60.0, min(SR * 0.45, state.cur_freq))
        amp = max(0.0, min(1.0, state.cur_amp)) * presence
        state.sound_level = float(amp)  # read by the DMX thread to gate the fan

        sat = synth.voice(frames, f, amp, p)
        state.cur_tilt = synth.tilt

        # Dashboard-only / mute: sound_level + cur_freq are already written above, so
        # the kiosk still animates; just emit silence to the speakers.
        if muted:
            outdata[:] = 0.0
            return

        # Sung-voice mic (full-duplex only): a clean mono voice, centred. The voice
        # never goes through the wind's tanh drive, so it stays undistorted. A noise
        # gate (anti-Larsen) mutes it below mic_gate so the reverb tail can't re-enter
        # the mic and run away during silence -- the env opens fast, closes slowly, and
        # is ramped within the block so gating never clicks.
        voice = None
        if mic is not None:
            voice = np.asarray(mic, dtype=np.float64).reshape(-1)  # mono, gated below
            level = math.sqrt(float(np.mean(voice * voice)))
            target = 1.0 if level > mic_gate else 0.0
            prev = gate_env
            gate_env += (target - gate_env) * (gate_atk_alpha if target > gate_env
                                               else gate_rel_alpha)
            voice = voice * np.linspace(prev, gate_env, frames)

            # Parametric EQ on the gated voice, before it splits into the dry add
            # and the reverb send (so it shapes both). Each peaking band runs only
            # when it isn't flat (0 dB = identity), keeping a transparent EQ free.
            for i, (fc, q, g) in enumerate(mic_eq):
                if abs(g) < 0.05:
                    continue
                if i >= len(mic_eq_zi):
                    mic_eq_zi.append(np.zeros(2))
                eb, ea = build_peaking_biquad(fc, q, g, SR)
                voice, mic_eq_zi[i] = lfilter(eb, ea, voice, zi=mic_eq_zi[i])

            # Anti-Larsen, applied here so it protects BOTH the dry add and the reverb
            # send below (the reverb is the main feedback amplifier): an auto notch bank
            # nails ringing frequencies, then a few-Hz SSB shift breaks the loop's phase
            # coherence. Both stages live under afs_on (the 'L' toggle), so turning
            # anti-Larsen off leaves the voice completely unprocessed -- the SSB shift
            # detunes a sung voice audibly, so it must go off with the rest.
            # afs_notches is published for the TUI readout.
            if afs is not None and afs_on:
                if afs_freeze:
                    afs.freeze()
                afs.set_params(afs_sensitivity, afs_max_depth, afs_max_notches)
                voice = afs.process(voice)
                state.afs_notches = afs.active_freqs()
                if fshift is not None and mic_shift_hz > 0.0:
                    voice = fshift.process(voice, mic_shift_hz)
            elif afs is not None:
                state.afs_notches = []

        # Wind reverb, then the master gain on the wind bus only, BEFORE the sung voice
        # joins, so the wind can be balanced against the mic without touching the mic
        # level/reverb. >1 pushes the wind into the master ceiling (clipped below once
        # the voice adds, or here when there's no mic).
        out = synth.room(sat, p)
        if p.wind_gain != 1.0 and voice is None:
            np.clip(out, -1.0, 1.0, out)

        # Voice: its OWN reverb (independent room/damping AND level, mic_room/mic_damping/
        # mic_send) plus an optional dry add (mic_gain; keep 0 to monitor the dry voice
        # through the interface at zero latency).
        if voice is not None:
            if mic_send > 0.0:
                # high-cut the reverb send by mic_damping (on top of the reverb's own
                # damping) so the tail darkens hard and the high Larsen can't build --
                # the dry voice (below) skips this filter, so it stays clear.
                fc = MIC_DAMP_FC_HI * (MIC_DAMP_FC_LO / MIC_DAMP_FC_HI) ** mic_damping
                a_lp = 1.0 - math.exp(-2.0 * math.pi * min(fc, SR * 0.45) / SR)
                vlp, mic_lp_zi = lfilter([a_lp], [1.0, -(1.0 - a_lp)], voice, zi=mic_lp_zi)
                vwet = mic_reverb.process(np.broadcast_to(vlp[:, None], (frames, 2)),
                                          mic_room, mic_damping)
                out = out + vwet * mic_send
            if mic_gain > 0.0:
                out = out + voice[:, None] * mic_gain
            np.clip(out, -1.0, 1.0, out)  # master ceiling once the voice contributes

        # Speaker protection (final bus, mic included): subsonic high-pass + limiter.
        out = synth.protect(out, p)

        n_ch = outdata.shape[1]
        # out is a decorrelated stereo pair. On a stereo device, emit it directly.
        # Spatial mode is a hand-controlled point source, not a diffuse field, so it
        # folds to mono and pans; mono/surround devices fold down and replicate.
        if spatial_mode and n_ch >= 2:
            mono = out.mean(axis=1).astype(np.float32)
            gains = np.asarray(pan_gains(state.cur_position, n_ch, pan_floor),
                               dtype=np.float32)
            outdata[:] = mono[:, None] * gains
        elif n_ch == 2:
            outdata[:] = out.astype(np.float32)
        else:
            outdata[:] = out.mean(axis=1).astype(np.float32)[:, None]

    # Wrap _process in the signature PortAudio expects for each stream type.
    if with_input:
        def callback(indata, outdata, frames, time_info, status):
            if status:
                print(f"[audio] {status}", file=sys.stderr)
            mic = indata[:, 0] if indata.ndim == 2 and indata.shape[1] else indata.reshape(-1)
            # Raw input level (pre-gate/EQ/gain) for the TUI's "mic in" meter, so it
            # shows the device is delivering signal even when mic_gain/mic_send are 0.
            state.mic_level = math.sqrt(float(np.mean(mic * mic))) if mic.size else 0.0
            _process(outdata, frames, mic)
    else:
        def callback(outdata, frames, time_info, status):
            if status:
                print(f"[audio] {status}", file=sys.stderr)
            _process(outdata, frames, None)
    return callback
