"""Synth tuning constants and defaults.

User-facing defaults live here. The TUI exposes most of these as live knobs;
CLI flags override the booleans. DSP-internal coefficients (pink-noise filter
poles etc.) live alongside their generator in `audio.py`.
"""

SR = 48000
BLOCK = 512                  # ~10.7 ms per callback
NOTE_LO, NOTE_HI = 36, 96
FREQ_LO, FREQ_HI = 150.0, 5000.0
RUMBLE_CUTOFF = 90.0
SMOOTH_MS = 12.0  # one-pole tau on target freq/amp; 60 ms felt laggy in --fake mode

# Auto-wind presence gate. The firmware STOPS sending MIDI when no hand is near the
# instrument, so "nobody playing" = no messages for IDLE_TIMEOUT_S. (While playing,
# the antennas always jitter, so messages keep flowing even for a held note.) When
# idle, a presence envelope releases over RELEASE_S so the sound fades out smoothly;
# the slow release also bridges brief gaps so a momentary dropout doesn't cut. When
# input resumes the envelope attacks over ATTACK_S, so the sound spins up from zero
# like a wind turbine rather than popping on.
ATTACK_S = 0.4          # spin-up time when input resumes (seconds; TUI knob)
RELEASE_S = 0.6         # fade-out time once input stops (seconds; TUI knob)
IDLE_TIMEOUT_S = 0.4    # no MIDI for this long -> start fading
AMP_EPS = 1e-3          # snap presence to 0 below this (truly silent)

# Volume antenna polarity is "hand far = loud", so a hand pulled off the instrument
# sweeps the volume toward full right before the firmware goes quiet -- which used to
# fire a wind blast as people walked away. To stop that, amplitude RISES are slew-
# limited to this time constant (and only chase the target while fresh MIDI keeps
# arriving). Falls stay fast (SMOOTH_MS) so the wind can still be cut by hand. Pitch
# is unaffected. With this, a yanked hand never reaches full before input goes quiet.
AMP_RISE_S = 0.6        # seconds for the wind to swell toward a louder hand position

# Wind-machine restart inertia. After sitting idle the synth spins back up slowly,
# like a real fan overcoming inertia from a standstill -- the longer it was idle, the
# heavier the restart. Idle accumulates while nobody plays (capped at
# INERTIA_IDLE_FULL_S); on resume the presence spin-up time is ATTACK_S plus up to
# INERTIA_MAX_ADD_S of extra lag, scaled by how long it sat. Once it has spun up
# (presence reaches full) the stored inertia is spent and play is fully responsive
# again -- you can swing between amplitude extremes freely until the next long idle.
INERTIA_IDLE_FULL_S = 10.0   # idle this long -> maximum restart inertia
INERTIA_MAX_ADD_S = 1.2      # extra spin-up time constant added at full inertia (s)

# Rest-corner calibration. The instrument's resting posture (no hands near) sits at
# the corner of the control space: loudest volume + lowest pitch (both antennas read
# "hand far"), and the firmware keeps streaming it -- so without this the synth boots
# into a full-blast low wind. calibrate.py samples that corner (automatically
# ~CALIB_STARTUP_DELAY_S after launch -- step back while it does -- and on the TUI 'c'
# key); the audio gate then treats any reading within these margins of the corner as
# "nobody playing" and stays silent. To make sound the player must leave the corner:
# raise the pitch OR lower the volume. Only the extreme "lowest note at full blast"
# gesture is sacrificed (not a real playing gesture).
CALIB_STARTUP_DELAY_S = 2.0   # silence + wait this long after launch, then auto-sample
CALIB_SAMPLE_S = 1.5          # how long to watch the resting reading while sampling
REST_AMP_MARGIN = 0.07        # volume within this of the resting max still counts as rest
REST_NOTE_MARGIN = 5.0        # note within this many semitones of the resting low = rest

# Auto-recalibration. The theremin drifts as it warms up and with the room, so a
# rest corner sampled once goes stale and the idle wind creeps back -- and nobody
# is there to press 'c' during the exhibition. So we follow the drift: while real
# MIDI streams, calibrate.py tracks a rolling window of readings and, when they
# stay within a tight band for AUTO_RECAL_WINDOW_S in the loud rest region, adopts
# that steady reading as the new rest corner. The long window is the safety: a
# playing hand always jitters and moves, so only the no-hands rest posture (loudest
# volume + lowest note, held dead-steady) can pass it.
AUTO_RECAL_WINDOW_S = 25.0    # readings must stay this stable to count as "at rest"
AUTO_RECAL_AMP_SPAN = 0.06    # max target-amp spread over the window to count as steady
AUTO_RECAL_NOTE_SPAN = 2.0    # max note spread (semitones) over the window
AUTO_RECAL_MIN_AMP = 0.60     # only adopt a rest point when the steady volume is this loud
AUTO_RECAL_INTERVAL_S = 8.0   # minimum time between auto-recalibrations

# Volume response curve. The theremin sends a 0..127 volume value; we raise the
# normalized value to this power before it becomes amplitude. >1 spends more of the
# input travel in the quiet region, so small hand movements give fine control over
# soft "breeze" levels and the loud range is reached only near the top. 1 = linear.
VOL_CURVE = 3.0

BAUD = 31250  # MrDham firmware in "true DIN MIDI" mode (Serial.begin(31250))

# --stream mode: the custom OpenTheremin V4 firmware (OpenThereminV4/, build.h
# SERIAL_PORT_MODE_STREAM) emits ASCII "P<pitch> V<vol> M<mute>\n" at ~200 Hz over
# 115200 baud instead of MIDI. pitch/vol are the firmware's linearized values, so
# we get continuous high-resolution control with no MIDI quantization. The full-scale
# constants map those raw ranges onto the synth's 0..1 control range and want tuning
# against the actual instrument (play the loudest / highest you reach -> set to that).
STREAM_BAUD = 115200
STREAM_PITCH_FULL = 8000.0    # streamPitch reading mapped to the top of the note range
STREAM_VOL_FULL = 4095.0      # streamVol reading mapped to full volume (firmware clamps here)

# Auto-play (demo) mode (--autoplay / 'a'): a background thread wanders the pitch
# and volume the way a hand would on the instrument, so the synth plays itself with
# no theremin. It eases between random "gesture" waypoints with occasional lulls, and
# drives them through State.fake_xy (which bumps msg_count, so the presence gate stays
# open). Meant for the exhibition: simulate someone playing without a person there.
AUTOPLAY_RATE_HZ = 30.0       # how often the simulated hand position updates
AUTOPLAY_MIN_GESTURE_S = 1.2  # shortest glide from one waypoint to the next
AUTOPLAY_MAX_GESTURE_S = 4.5  # longest glide (slow, sustained wind)
AUTOPLAY_PITCH_STEP = 0.45    # max change in pitch position (0..1) per gesture
AUTOPLAY_AMP_LO = 0.45        # quietest "playing" volume (pre vol-curve, 0..1)
AUTOPLAY_AMP_HI = 1.0         # loudest gust
AUTOPLAY_REST_PROB = 0.2      # chance a gesture is a near-silent lull instead
AUTOPLAY_REST_AMP = 0.08      # volume during a lull (eases the wind down, not fully out)

# DMX output (Enttec DMX USB Pro, opt-in via --dmx): drive curtain fans on a
# power dimmer while the synth makes sound. The dimmer (DDS-405) is addressed at
# DMX_CHANNEL, its four outlets landing on DMX_CHANNEL..DMX_CHANNEL+3.
DMX_BAUD = 57600        # FTDI side; the Pro generates DMX timing itself, so this is nominal
DMX_CHANNEL = 100       # dimmer base address: outlet 1 = this DMX channel (1..512)
DMX_ON_LEVEL = 255      # channel value at full (switch mode = on; dim mode = loudest wind)
DMX_FRAME_HZ = 40       # how often we refresh the DMX frame
DMX_RAMP_S = 0.25       # smooth the channel value toward its target (gentle on the dimmer)

# Two-tier fan engagement. Each stage integrates "loudness" into its own charge
# in [0,1] that rises (time constant attack_s) while sound_level >= loud_at and
# decays (decay_s) when it's quieter; the stage engages when its charge crosses
# engage_at and only releases once it falls back below disengage_at (hysteresis).
# This gives the "loud-ish for a moment, keeps blowing through a short stop"
# inertia, per outlet. Fields:
#   (label, outlet, loud_at, attack_s, decay_s, engage_at, disengage_at)
#   - "play"  : normal playing wakes the curtain          -> outlet 2 (DMX 101)
#   - "storm" : only sustained very loud wind adds a gust  -> outlet 4 (DMX 103)
# `outlet` is 1-based relative to DMX_CHANNEL. Outlets 1 and 3 are left dark.
DMX_STAGES = [
    ("play",  2, 0.08, 0.001, 0.001, 0.5, 0.5),  # TEST: zero inertia (instant on/off at loud_at)
    ("storm", 4, 0.45, 4.0, 5.0, 0.85, 0.40),
]
# Proportional ("dim") mode: map wind intensity to fan speed. A fan on a triac
# dimmer won't start spinning below some voltage, so when engaged we never go
# below DMX_MIN_LEVEL; the loudest wind (sound level >= DMX_FULL_AT) reaches
# DMX_ON_LEVEL. Tune DMX_MIN_LEVEL with `dmx_test.py 100 <n>` to where your fan
# reliably starts.
DMX_MIN_LEVEL = 80      # lowest level that still spins the fan (0..255)
DMX_FULL_AT = 0.7       # sound level that maps to DMX_ON_LEVEL

# DMX light: a Colorbeam 7 RGBW projector on the dimmer's DMX-out (same universe
# as the fans), at DMX_LIGHT_CHANNEL. It glows a warm "ember" that breathes with
# the breath -- brightness follows sound_level (smoothed: fast-ish swell, slow
# ember-like fall) between a resting floor and a peak, so the projector stays warm
# at rest and rises when the wind is played. The colour is fixed; only the level
# breathes. Channels are R,G,B,W on consecutive addresses (Colorbeam DMX-MODE 3 =
# 4 channels). In 8-channel mode (DMX-MODE 4) the fixture also gates on its master
# at base+7, which we hold full -- harmless in 4-channel mode. Pick the colour with
# `color_picker.py` (trackpad). On by default with --dmx; disable with --no-dmx-light.
DMX_LIGHT_CHANNEL = 1                 # R address; G/B/W follow on +1/+2/+3
DMX_LIGHT_COLOR = (255, 140, 0, 74)   # warm amber RGBW at full intensity
DMX_LIGHT_FLOOR = 0.55                # resting brightness (fraction of colour), no breath
DMX_LIGHT_PEAK = 0.75                 # brightness at full breath (level >= DMX_LIGHT_FULL_AT)
DMX_LIGHT_FULL_AT = 0.7               # sound level that reaches DMX_LIGHT_PEAK
DMX_LIGHT_RISE_S = 0.8                # swell time as the breath grows (follows the gesture)
DMX_LIGHT_FALL_S = 3.0                # ember decay time as the breath eases (slow)

# 3-band synth: fixed low/high band centers, mid band tracks theremin pitch.
LOW_FC, LOW_Q = 110.0, 0.7
HIGH_FC, HIGH_Q = 3200.0, 6.0
MID_FC_LO, MID_FC_HI = 250.0, 2200.0   # mid band center range (Hz, log)

# Gust LFO: slow random-walk amplitude modulator.
GUST_DEPTH = 0.30          # ±30% amplitude swing
GUST_TAU_S = 1.6           # ~1.6 s correlation time

# Fractal gust: stack extra faster, shallower random-walk layers an octave apart
# (tau/2, tau/4, tau/8) on top of the main gust, with 1/f-decaying depth, summed as
# deviations around 1. Real moving air is turbulent across many timescales at once;
# one LFO reads as a single smooth wobble, so the layers make the breath gust like
# real wind. 1 = just the single slow swell (legacy); 2-4 add turbulence detail.
GUST_LAYERS = 1

# Eolian pitch coupling (Strouhal relation): a real edge/aperture tone rises in
# pitch with wind speed. So a gust above the wind's mean lifts the mid + high
# formant centers (3-band mode), making the whistle "lift" as a gust swells. The
# played pitch is untouched; only the formants ride the gust. 0 = fixed formants.
EOLIAN_DEPTH = 0.0

# Q drift: slow random-walk on bandpass resonance. Theremin doesn't control Q,
# so this fills a gap rather than competing with hand gestures.
Q_DRIFT_DEPTH = 0.15       # ±15% Q wobble
Q_DRIFT_TAU_S = 2.0        # ~2 s correlation time

# Drive: pre-tanh saturation gain. 1.2 = transparent (legacy), >3 = warm grit,
# >8 = aggressive overdrive ("horror" tone).
DRIVE = 1.2

# High-band gain (multiplier on the tilt^3 mix coef). 0 = no top-end "sizzle".
HIGH_BAND_GAIN = 0.45

# Mid-band Q amp ramp. mid_Q = 1.2 + MID_Q_MAX * amp^0.6, so larger -> louder
# play means narrower (more whistly) mid band. 0 disables the ramp entirely.
MID_Q_MAX = 4.0

# Storm macro: how strongly the PLAYED volume (amp) morphs the wind's character,
# from a soft poetic breeze (quiet) to a violent broadband storm (loud). 0 = old
# behavior (amp only changes loudness); 1 = dramatic breeze<->storm swing. The morph
# amount is biased toward the loud end (amp^1.5) so soft play stays calm -- which
# matches VOL_CURVE=3 and the DMX "storm" fan that only wakes after sustained loud play.
# STORM is the single user dial (TUI knob); the STORM_* coefficients are the fixed
# shape of the morph (like ORGAN_WIND_BRIGHT etc.).
STORM = 0.7                 # default depth: breeze->storm effect audible out of the box
STORM_GUST_DEPTH = 1.5      # loud -> up to +150% gust depth (bigger gusts)
STORM_GUST_TAU = 0.5        # loud -> gusts up to 50% faster (shorter correlation)
STORM_HIGH = 2.0            # loud -> up to +200% high-band gain (top-end howl)
STORM_DRIVE = 1.5           # loud -> up to +150% drive (saturation grit)
STORM_MIDQ = 1.0            # loud -> up to +100% on the mid-Q ramp (whistlier)
STORM_SOFT_DARK = 0.6       # very soft -> high band rolled down up to 60% (muffled breeze)
STORM_SOFT_BODY = 0.25      # very soft -> up to +25% low-band body (rounded breeze)

# Stereo decorrelation (the "stereo width" knob). The synth is built mono; this
# widens it into an enveloping stereo field by driving the left and right channels
# with two INDEPENDENT noise realisations (correlated by rho = 1 - width) through
# the same filters: identical timbre on both sides, independent grain. Unlike a
# phase-based (allpass) widener, mixing independent noises never comb-filters -- the
# spectrum stays flat at every width, in stereo AND folded to mono (mono only loses
# up to 3 dB of level, never gains a notch). The organ's tonal partials stay mono
# (centred); only the noisy breath spreads. width=0 = dual mono, width=1 = fully
# decorrelated. Mono-safe, so a non-zero default is fine.
STEREO_WIDTH = 0.6

# Reverb (stereo 16-line FDN on the output bus, after the drive saturation). Adds a
# decaying tail with no latency on the dry signal -- the dry passes through
# untouched. Built as a shared bus so a future sung-voice mic can run through the
# same tail. mix=0 bypasses it entirely (no CPU spent). See reverb.py for the
# algorithm (Hadamard feedback matrix, Jot decay, per-line damping, chorus-modulated
# delays, plus pre-delay + early reflections for the church-volume cue).
REVERB_MIX = 0.25          # wet/dry blend: 0 = dry only (off), 1 = fully wet
REVERB_ROOM = 0.7          # room size / decay length: 0 = small/tight, 1 = long hall
REVERB_DAMPING = 0.5       # high-frequency damping in the tail: 0 = bright, 1 = dark
# Bass bloom: makes the low end ring longer than the broadband tail (the warm low-mid
# bloom of a stone room). A low-shelf inside the FDN feedback, hard-capped so the loop
# stays stable. 0 = neutral (no bloom, identical to before); 1 = strongest warmth.
REVERB_BASS = 0.0

# Master gain on the wind/theremin bus only (after drive + its reverb, BEFORE the
# sung-voice mic joins), so the wind can be boosted or trimmed relative to the mic
# without touching the mic's level or its reverb. 1.0 = unity (no change). Above 1
# the wind clips into the tanh ceiling, so use it to balance, not to overdrive.
WIND_GAIN = 1.0

# Speaker protection on the FINAL output bus (after everything, mic included). Two
# protective (not tonal) stages, added because a loud wind at very low pitch was
# pushing woofers into audible over-excursion ("cone forcing/flutter"):
#   1. A subsonic high-pass removes the inaudible sub-bass a broadband wind dumps
#      below the audible range -- energy you can't hear but that drives big cone
#      excursion. A 4th-order (24 dB/oct) high-pass actually REDUCES excursion below
#      the cutoff rather than just flattening it. It sits well under the wind's body
#      (LOW_FC=110 Hz), so the audible voice is untouched.
#   2. A brick-wall limiter holds the peak just under the DAC ceiling so a loud gust
#      can never hard-clip (clipping injects HF that cooks tweeters). It only engages
#      on peaks above OUTPUT_CEILING; normal levels pass through unchanged. A final
#      hard clip at OUTPUT_HARD_CEIL is an absolute backstop that should rarely fire.
SUBSONIC_HP_HZ = 30.0      # subsonic rumble-filter cutoff (Hz)
SUBSONIC_HP_ORDER = 4      # 24 dB/oct: reduces, not just flattens, excursion below cutoff
OUTPUT_CEILING = 0.89      # limiter target peak (~ -1 dBFS)
OUTPUT_HARD_CEIL = 0.99    # absolute hard-clip backstop (last resort)
LIMITER_RELEASE_S = 0.1    # how fast the limiter gain recovers after a peak passes

# Microphone input (opt-in via --mic): a sung-voice mic enters through the sound
# card input. The voice is NOT run through the wind's tanh drive (that would distort
# it) -- it is added clean. It gets its OWN reverb instance (same room/damping as the
# wind, so one shared space, but an independent wet LEVEL). Its dry and reverb paths
# are independent too: keep mic_gain=0 to monitor the dry voice with zero latency
# through the interface's own direct monitoring and take ONLY the reverb from software
# (a delay on the wet is inaudible, unlike on the dry).
MIC_GAIN = 0.0     # dry voice level added to the output. Default 0: the singer monitors
                   # the dry voice live through the interface (zero latency); software
                   # adds only the reverb. Raise it for a software dry voice too.
MIC_SEND = 1.0     # voice reverb wet level, independent of the wind's reverb_mix (0 = dry voice)
MIC_ROOM = 0.7     # voice reverb room size / decay, independent of the wind's reverb size
MIC_DAMPING = 0.75 # voice reverb damping: higher = darker tail. Drives both the reverb's
                   # internal damping AND a high-cut on the voice reverb send, so raising
                   # it strongly kills the high-frequency Larsen (audio.py MIC_DAMP_FC_*).
# Noise gate on the mic input (anti-Larsen): below this input RMS the mic is muted, so
# the reverb tail can't re-enter the mic and run away during silence. It is the main
# guard against feedback for a live-monitored voice; 0 = gate off. Raise it just above
# the room/noise floor but below the quietest singing. Attack/release are fixed below.
MIC_GATE = 0.02
MIC_GATE_ATTACK_S = 0.005   # how fast the gate opens when singing starts
MIC_GATE_RELEASE_S = 0.15   # how slowly it closes after (avoids chopping word tails)

# Parametric EQ on the sung-voice mic (--mic only). Applied to the gated voice
# BEFORE it splits into the dry add and the reverb send, so it shapes both. Four
# fully parametric peaking bands -- each (centre Hz, Q, gain dB). All default to
# 0 dB (flat / identity), so the EQ is transparent until a band is dialed; a band
# at 0 dB is skipped (no CPU). Boost to find a voice's presence, or pull a narrow
# notch (high Q, negative gain) onto a ringing Larsen frequency to kill it.
MIC_EQ_BANDS = [
    (120.0,  0.7, 0.0),   # low body
    (500.0,  1.0, 0.0),   # low-mid (boxiness / mud)
    (2500.0, 1.0, 0.0),   # presence
    (7000.0, 0.7, 0.0),   # air / sibilance
]

# Automatic feedback suppressor (AFS, anti-Larsen notch bank), --mic only. A pool
# of narrow notch filters that auto-place onto ringing feedback frequencies. This
# is the dbx-AFS / Behringer-FBQ approach (NOT adaptive cancellation): each block we
# FFT-analyse the gated voice, and a peak that is narrow, far above the local
# spectral floor, AND sustained over several analyses is a Larsen ring (a sung vowel
# is broadband and transient, so it never qualifies). A notch is then dropped on it
# and deepened progressively while it persists, and lifted again once it goes quiet.
# Default ON so the unattended exhibition is protected without an operator.
AFS_ON = True
AFS_N_NOTCHES = 8          # notch pool size (a few soundcheck-locked + several floating)
AFS_NOTCH_Q = 8.65         # ~1/10-octave notch (narrow; minimal tonal damage)
AFS_WIN = 2048             # analysis FFT length -> ~23.4 Hz bins at 48 kHz
AFS_ANALYZE_EVERY = 1      # run detection every N blocks (1 = every ~10.7 ms)
AFS_FREQ_LO = 150.0        # do not police below this (protect sung fundamentals/body)
AFS_FREQ_HI = 12000.0      # nor above this
AFS_MED_BINS = 64          # local-median window (bins) around the peak
AFS_PMR_DB = 23.0          # peak-to-local-median ratio to call a bin a ring (dB). A
                           # Larsen tone towers ~60 dB over the floor; a sung vowel
                           # (vibrato-broadened) only ~14 dB, so this cleanly rejects it.
AFS_SHARPNESS = 6.0        # peak must be this much taller than its skirt (level-free
                           # narrowness test): a ring is a spike, a vowel is a plateau.
AFS_SHARP_BINS = 3         # how far out (bins) the skirt is measured for sharpness
AFS_HARMONIC_RATIO = 0.2   # reject a candidate that has a strong partner at f/2, f/3,
                           # 2f or 3f (>= this fraction of the peak): that is a voiced
                           # harmonic series (a sung note), not an isolated Larsen tone.
AFS_PERSIST_K = 5          # same bin hot this many analyses before notching
AFS_BIN_TOL = 2            # bins of wobble still counted as the same candidate
AFS_DEPTH_STEP_DB = 3.0    # progressive deepen per confirmed analysis
AFS_MAX_DEPTH_DB = 18.0    # deepest a single notch will go
AFS_RELEASE_BLOCKS = 140   # idle blocks (~1.5 s) before a notch starts lifting
# Live knobs: one "sensitivity" dial maps to the PMR threshold + persistence count.
AFS_SENSITIVITY = 0.5      # 0 = conservative (rarely notches), 1 = aggressive
AFS_MAX_DEPTH = 18.0       # live cap on notch depth (dB)
AFS_MAX_NOTCHES = 8        # live cap on simultaneously active notches

# Frequency shifter on the sung voice (--mic only), the other classic anti-Larsen
# trick: shift the whole voice spectrum up a few Hz by SSB modulation (Hilbert pair
# + quadrature oscillator). It breaks the phase coherence of the speaker->mic loop so
# a ring "walks" up the spectrum instead of building, buying ~6 dB of gain before
# feedback. At 3-8 Hz it is near-inaudible on a reverberant voice. 0 = off.
MIC_SHIFT_HZ = 5.0
MIC_SHIFT_TAPS = 127       # Hilbert FIR length (odd; group delay = (taps-1)/2 samples)

# Pipe organ mode (toggle with 'o'): an additive harmonic stack (the way an organ
# stacks pipe ranks) blended with pink noise resonating in the "tube", so it sounds
# like wind howling through metal pipes (aeolian) rather than a clean electronic organ.
# Hold mode (toggle 'O'): instead of tracking the theremin pitch (compressed onto a
# bass range), the pipe holds ONE fixed note chosen by ORGAN_NOTE -- the wind just
# blows through that single resonant tube. The waver, vibrato, gust overblow and air
# still apply, so the held note stays alive and breathes with the wind. The volume
# antenna still drives the swell (blow harder -> louder/brighter/slightly sharper).
ORGAN_HOLD = False         # True = hold ORGAN_NOTE; False = track the theremin (sweep)
ORGAN_NOTE = 38            # held note as a MIDI number when ORGAN_HOLD is on (38 = D2 ~ 73 Hz)
ORGAN_OCTAVE = -2.0        # octave of the lowest organ note (-3 = very deep pedal bass)
ORGAN_BRIGHTNESS = 0.35    # tilts the upper partials: 0 = dark/bassy, 1 = full bright chorus
ORGAN_AIR = 0.45           # resonant "air in the metal tube" (pitched breath through the pipe)
ORGAN_WIND = 0.7           # how strongly the wind's gusting drives the organ (swell/bright/pitch)
# The organ is a background colour, not a lead voice: it should stay discreet and
# only rise when the wind is strong AND has been strong for a while (inertia). A slow
# envelope ("swell") follows how far the wind exceeds ORGAN_THRESHOLD, building over
# ORGAN_RISE_S and fading over ORGAN_FALL_S, and gates the whole organ. Below the
# threshold the organ never wakes; ORGAN_LEVEL scales its overall presence.
ORGAN_LEVEL = 0.55         # overall organ loudness relative to the wind (lower = more discreet)
ORGAN_THRESHOLD = 0.55     # wind intensity (0..1) the swell must exceed before the organ builds
ORGAN_RISE_S = 6.0         # how long strong wind must hold before the organ is fully present
ORGAN_FALL_S = 2.5         # how long the organ lingers after the wind eases
TREM_DEPTH = 0.05          # gentle periodic tremulant on top of the swell (amplitude)
TREM_RATE = 5.5            # tremulant rate (Hz; classic organ tremulant is 5-6 Hz)
TREM_PITCH = 0.003         # periodic pitch vibrato, fractional (~5 cents)
