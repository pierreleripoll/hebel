"""Anti-Larsen for the sung-voice mic (--mic only): an automatic notch feedback
suppressor and a frequency shifter. Both act on the gated voice block, after the
parametric EQ and before it splits into the dry add and the reverb send, so they
protect both paths (the reverb send is the main feedback amplifier).

FeedbackSuppressor is the dbx-AFS / Behringer-FBQ approach (NOT adaptive
cancellation): each block we FFT-analyse the mic input and look for a peak that is
narrow, far above the local spectral floor, and SUSTAINED over several analyses --
the signature of an acoustic ring. A sung vowel is broadband and transient, so it
never qualifies. A confirmed ring gets a narrow notch that deepens while it persists
and lifts slowly once it goes quiet. The mic input already reflects the room (and
thus whether our notch is killing the loop), so the same spectrum drives both
placement and release.

FrequencyShifter shifts the whole voice spectrum up a few Hz by single-sideband
modulation (a windowed Hilbert FIR for the quadrature component plus a persistent
quadrature oscillator). The small shift breaks the phase coherence of the
speaker->mic loop, so a ring walks up the spectrum instead of building -- worth
~6 dB of extra gain before feedback, and near-inaudible on a reverberant voice.

This module is a leaf (imported by audio.py); it deliberately does not import audio
to avoid a cycle, so the RBJ notch coefficients are computed here directly -- the
same maths as audio.build_peaking_biquad with a negative gain.
"""
import math

import numpy as np
from scipy.signal import lfilter

from config import (
    AFS_BIN_TOL, AFS_DEPTH_STEP_DB, AFS_FREQ_HI, AFS_FREQ_LO, AFS_MAX_DEPTH_DB,
    AFS_MED_BINS, AFS_N_NOTCHES, AFS_NOTCH_Q, AFS_PERSIST_K, AFS_PMR_DB,
    AFS_HARMONIC_RATIO, AFS_RELEASE_BLOCKS, AFS_SHARP_BINS, AFS_SHARPNESS,
    AFS_WIN, AFS_ANALYZE_EVERY,
)


def _notch_biquad(fc: float, q: float, gain_db: float, sr: int):
    """RBJ peaking biquad with negative gain_db = a notch of |gain_db| at fc.
    Mirrors audio.build_peaking_biquad (kept local to avoid an import cycle)."""
    A = 10.0 ** (gain_db / 40.0)
    w0 = 2.0 * math.pi * min(fc, sr * 0.45) / sr
    cos_w0 = math.cos(w0)
    alpha = math.sin(w0) / (2.0 * max(q, 1e-4))
    b = np.array([1.0 + alpha * A, -2.0 * cos_w0, 1.0 - alpha * A], dtype=np.float64)
    a = np.array([1.0 + alpha / A, -2.0 * cos_w0, 1.0 - alpha / A], dtype=np.float64)
    return b / a[0], a / a[0]


class FeedbackSuppressor:
    """A pool of auto-placed narrow notch filters that hunt acoustic feedback.

    Lives entirely in the audio callback (single-threaded); only its outputs
    (active_freqs) cross to the TUI. All buffers are preallocated in __init__ so the
    per-block path allocates nothing beyond the FFT temporaries.
    """

    def __init__(self, sr, block, n_notches=AFS_N_NOTCHES, q=AFS_NOTCH_Q,
                 win=AFS_WIN, f_lo=AFS_FREQ_LO, f_hi=AFS_FREQ_HI,
                 pmr_db=AFS_PMR_DB, persist_k=AFS_PERSIST_K, bin_tol=AFS_BIN_TOL,
                 depth_step_db=AFS_DEPTH_STEP_DB, max_depth_db=AFS_MAX_DEPTH_DB,
                 release_blocks=AFS_RELEASE_BLOCKS, med_bins=AFS_MED_BINS,
                 analyze_every=AFS_ANALYZE_EVERY, sharpness=AFS_SHARPNESS,
                 sharp_bins=AFS_SHARP_BINS, harmonic_ratio=AFS_HARMONIC_RATIO):
        self.sr = sr
        self.win = win
        self.q = q
        self.pmr_db = pmr_db
        self.sharpness = sharpness
        self.sharp_bins = sharp_bins
        self.harmonic_ratio = harmonic_ratio
        self.persist_k = persist_k
        self.bin_tol = bin_tol
        self.depth_step_db = depth_step_db
        self.max_depth_db = max_depth_db
        self.release_blocks = release_blocks
        self.med_bins = med_bins
        self.analyze_every = max(1, analyze_every)
        self.max_active = n_notches

        self.ring = np.zeros(win)
        self.window = np.hanning(win)
        self.fft_freqs = np.fft.rfftfreq(win, 1.0 / sr)
        self.df = sr / win
        nbins = self.fft_freqs.size
        self.bin_lo = max(1, int(np.searchsorted(self.fft_freqs, f_lo)))
        self.bin_hi = min(nbins - 1, int(np.searchsorted(self.fft_freqs, f_hi)))

        n = n_notches
        self.freq = np.zeros(n)
        self.depth_db = np.zeros(n)       # 0 = inactive; active notches are < 0
        self.active = np.zeros(n, dtype=bool)
        self.idle = np.zeros(n, dtype=int)
        self.locked = np.zeros(n, dtype=bool)   # soundcheck-frozen: never ages out
        self.b = np.zeros((n, 3))
        self.a = np.zeros((n, 3))
        self.a[:, 0] = 1.0
        self.zi = [np.zeros(2) for _ in range(n)]

        self.hot_bin = -1     # candidate bin currently accumulating persistence
        self.hot_count = 0
        self.since = 0

    def set_params(self, sensitivity, max_depth_db, max_active):
        """One operator dial: sensitivity 0..1 maps to the detection threshold and
        the persistence count (high = notches faster and on smaller rings)."""
        s = float(np.clip(sensitivity, 0.0, 1.0))
        self.pmr_db = 30.0 - 14.0 * s   # 30 dB (prudent) .. 16 dB (aggressive)
        self.persist_k = max(1, int(round(8.0 - 5.0 * s)))
        self.max_depth_db = max(1.0, float(max_depth_db))
        self.max_active = int(max(1, round(max_active)))

    def _pmr_at(self, spec, k):
        """Peak-to-local-median ratio (dB) at bin k, the local floor estimated over
        med_bins around k (a feedback tone towers over its neighbours; a vowel
        formant sits close to the local median)."""
        lo = max(self.bin_lo, k - self.med_bins // 2)
        hi = min(self.bin_hi, k + self.med_bins // 2 + 1)
        med = float(np.median(spec[lo:hi]))
        return 20.0 * np.log10((spec[k] + 1e-12) / (med + 1e-12))

    def _sharp(self, spec, k):
        """Level-free narrowness test: a Larsen ring is a spike (peak >> skirt), a
        sung vowel is a vibrato-broadened plateau (peak ~ skirt)."""
        o = self.sharp_bins
        skirt = max(spec[max(0, k - o)], spec[min(spec.size - 1, k + o)])
        return spec[k] >= self.sharpness * (skirt + 1e-12)

    def _harmonic(self, spec, k):
        """True if the peak belongs to a harmonic series (a sung note): a strong
        partner sits at f/2, f/3 (it is an overtone) or 2f, 3f (it is a fundamental
        with overtones). A Larsen tone is isolated, so it has none."""
        f = self.fft_freqs[k]
        peak = spec[k] + 1e-12
        o = self.bin_tol
        for r in (0.5, 1.0 / 3.0, 2.0, 3.0):
            kt = int(round(f * r / self.df))
            if kt < 1 or kt >= spec.size - 1:
                continue
            partner = spec[max(0, kt - o):kt + o + 1].max()
            if partner >= self.harmonic_ratio * peak:
                return True
        return False

    def _refine(self, spec, k):
        """Parabolic interpolation on log-magnitude for a sub-bin frequency."""
        a = np.log(spec[k - 1] + 1e-12)
        b = np.log(spec[k] + 1e-12)
        c = np.log(spec[k + 1] + 1e-12)
        denom = a - 2.0 * b + c
        p = 0.5 * (a - c) / denom if abs(denom) > 1e-12 else 0.0
        p = float(np.clip(p, -0.5, 0.5))
        return self.fft_freqs[k] + p * self.df

    def _build(self, i):
        self.b[i], self.a[i] = _notch_biquad(self.freq[i], self.q, self.depth_db[i], self.sr)

    def _place(self, f_est):
        """Allocate a new notch at f_est, or steal the shallowest unlocked one if the
        pool is full (the shallowest is the least-confirmed)."""
        free = np.where(~self.active)[0]
        if free.size:
            i = int(free[0])
        else:
            cand = np.where(~self.locked)[0]
            if cand.size == 0:
                return  # all locked: leave it
            i = int(cand[np.argmin(np.abs(self.depth_db[cand]))])
        self.freq[i] = f_est
        self.depth_db[i] = -self.depth_step_db
        self.active[i] = True
        self.locked[i] = False
        self.idle[i] = 0
        self.zi[i][:] = 0.0
        self._build(i)

    def _deepen(self, i):
        self.depth_db[i] = max(self.depth_db[i] - self.depth_step_db, -self.max_depth_db)
        self.idle[i] = 0
        self._build(i)

    def _lift(self, i):
        self.depth_db[i] = min(self.depth_db[i] + self.depth_step_db, 0.0)
        self.idle[i] = 0
        if self.depth_db[i] >= -1.0:
            self.active[i] = False
            self.depth_db[i] = 0.0
        else:
            self._build(i)

    def _analyze(self):
        spec = np.abs(np.fft.rfft(self.ring * self.window))
        seg = spec[self.bin_lo:self.bin_hi]
        if seg.size == 0:
            return
        k = self.bin_lo + int(np.argmax(seg))
        matched = -1
        if (self._pmr_at(spec, k) >= self.pmr_db and self._sharp(spec, k)
                and not self._harmonic(spec, k)):
            f_est = self._refine(spec, k)
            # snap to an existing active notch -> a known ring still alive: deepen it.
            tol = f_est / 12.0
            act = np.where(self.active)[0]
            if act.size:
                j = int(act[np.argmin(np.abs(self.freq[act] - f_est))])
                if abs(self.freq[j] - f_est) <= tol:
                    matched = j
            if matched >= 0:
                self._deepen(matched)
                self.hot_bin, self.hot_count = -1, 0
            else:
                # a new candidate must persist before it earns a notch (a vowel
                # peak wanders and dies within a few analyses; a ring holds).
                if self.hot_bin >= 0 and abs(k - self.hot_bin) <= self.bin_tol:
                    self.hot_count += 1
                else:
                    self.hot_bin, self.hot_count = k, 1
                if self.hot_count >= self.persist_k:
                    self._place(f_est)
                    self.hot_bin, self.hot_count = -1, 0
        else:
            self.hot_bin, self.hot_count = -1, 0

        # age every active notch that wasn't the live ring this analysis; lift one
        # step per release window so a notch mostly stays deep and only probes
        # occasionally (re-deepens at once if the ring comes back). Locked stays.
        for i in np.where(self.active)[0]:
            if i == matched or self.locked[i]:
                continue
            self.idle[i] += 1
            if self.idle[i] >= self.release_blocks:
                self._lift(int(i))

        # enforce the live cap: drop the shallowest extras over max_active.
        act = np.where(self.active & ~self.locked)[0]
        if act.size > self.max_active:
            order = act[np.argsort(np.abs(self.depth_db[act]))]
            for i in order[: act.size - self.max_active]:
                self.active[i] = False
                self.depth_db[i] = 0.0

    def process(self, block):
        block = np.asarray(block, dtype=np.float64)
        n = block.size
        if n >= self.win:
            self.ring[:] = block[-self.win:]
        else:
            self.ring[:-n] = self.ring[n:]
            self.ring[-n:] = block
        self.since += 1
        if self.since >= self.analyze_every:
            self.since = 0
            self._analyze()
        out = block
        for i in np.where(self.active)[0]:
            out, self.zi[i] = lfilter(self.b[i], self.a[i], out, zi=self.zi[i])
        return out

    def freeze(self):
        """Lock every currently-active notch (soundcheck): they stop ageing, so the
        rings found during sound-check stay nailed while the free slots keep floating."""
        self.locked[self.active] = True

    def unfreeze_all(self):
        self.locked[:] = False

    def active_freqs(self):
        """Centre frequencies of the active notches, sorted -- for the TUI readout."""
        return sorted(float(f) for f in self.freq[self.active])


class FrequencyShifter:
    """Single-sideband upward frequency shift by a few Hz (anti-Larsen). State
    persists across blocks so the shift is click-free; shift_hz is live (per block)."""

    def __init__(self, sr, taps):
        self.sr = sr
        m = (taps - 1) // 2
        self.delay = m
        n = np.arange(-m, m + 1)
        h = np.zeros(taps)
        odd = (n % 2) != 0
        h[odd] = 2.0 / (np.pi * n[odd])     # ideal Hilbert kernel, odd taps only
        self.h = h * np.blackman(taps)      # windowed -> finite, smooth passband
        self.hilb_zi = np.zeros(taps - 1)
        # pure m-sample delay of the in-phase path to align with the Hilbert group delay
        d = np.zeros(m + 1)
        d[m] = 1.0
        self.delay_b = d
        self.delay_zi = np.zeros(m)
        self.phase = 0.0

    def process(self, block, shift_hz):
        block = np.asarray(block, dtype=np.float64)
        if shift_hz <= 0.0:
            return block
        frames = block.size
        quad, self.hilb_zi = lfilter(self.h, [1.0], block, zi=self.hilb_zi)
        inph, self.delay_zi = lfilter(self.delay_b, [1.0], block, zi=self.delay_zi)
        w = 2.0 * np.pi * shift_hz / self.sr
        phi = self.phase + w * np.arange(frames)
        self.phase = (self.phase + w * frames) % (2.0 * np.pi)
        return inph * np.cos(phi) - quad * np.sin(phi)


if __name__ == "__main__":
    # Offline smoke test (no audio hardware), like dmx_test.py. Verifies that a
    # steady tone gets notched, a sung-vowel-like signal does NOT, and the shifter
    # moves a tone by the requested few Hz.
    from config import SR, BLOCK, MIC_SHIFT_TAPS

    rng = np.random.default_rng(0)

    def run_blocks(sup, gen, n_blocks):
        for i in range(n_blocks):
            sup.process(gen(i))

    # 1) steady 3.2 kHz ring + faint broadband floor -> a notch lands near 3200 Hz.
    afs = FeedbackSuppressor(SR, BLOCK)
    t0 = 0
    def ring_block(_):
        global t0
        t = (t0 + np.arange(BLOCK)) / SR
        t0 += BLOCK
        return 0.5 * np.sin(2 * np.pi * 3200.0 * t) + 0.01 * rng.standard_normal(BLOCK)
    run_blocks(afs, ring_block, 60)
    freqs = afs.active_freqs()
    ok_notch = any(abs(f - 3200.0) < 25.0 for f in freqs)
    deepest = float(afs.depth_db.min())
    print(f"[1] ring 3200 Hz -> notches={['%.0f' % f for f in freqs]} "
          f"deepest={deepest:.1f} dB  {'OK' if ok_notch else 'FAIL'}")

    # 2) sung-vowel-like signal (harmonic stack + vibrato + breath) -> NO notch.
    afs2 = FeedbackSuppressor(SR, BLOCK)
    p = 0.0
    def vowel_block(_):
        global p
        n = np.arange(BLOCK)
        t = (p + n) / SR
        p += BLOCK
        f0 = 220.0 * (1.0 + 0.02 * np.sin(2 * np.pi * 5.0 * t))  # ~5 Hz vibrato
        sig = np.zeros(BLOCK)
        for h, amp in [(1, 1.0), (2, 0.6), (3, 0.5), (4, 0.3), (5, 0.25), (6, 0.2)]:
            sig += amp * np.sin(2 * np.pi * h * f0 * t)
        sig = 0.3 * sig / 2.85 + 0.05 * rng.standard_normal(BLOCK)  # + breath
        return sig
    run_blocks(afs2, vowel_block, 80)
    ok_vowel = len(afs2.active_freqs()) == 0
    print(f"[2] sung vowel -> notches={afs2.active_freqs()}  "
          f"{'OK' if ok_vowel else 'FAIL'}")

    # 3) frequency shifter: a 1000 Hz tone should come out near 1005 Hz at +5 Hz.
    fs = FrequencyShifter(SR, MIC_SHIFT_TAPS)
    nblk = 16
    out = []
    ph = 0.0
    for _ in range(nblk):
        t = (ph + np.arange(BLOCK)) / SR
        ph += BLOCK
        out.append(fs.process(np.sin(2 * np.pi * 1000.0 * t), 5.0))
    y = np.concatenate(out)[fs.delay:]          # drop the FIR warm-up
    mag = np.abs(np.fft.rfft(y * np.hanning(y.size)))
    f_peak = np.fft.rfftfreq(y.size, 1.0 / SR)[np.argmax(mag)]
    ok_shift = abs(f_peak - 1005.0) < 3.0
    print(f"[3] shift 1000 Hz +5 Hz -> peak={f_peak:.1f} Hz  "
          f"{'OK' if ok_shift else 'FAIL'}")

    print("ALL OK" if (ok_notch and ok_vowel and ok_shift) else "SOME FAILED")
