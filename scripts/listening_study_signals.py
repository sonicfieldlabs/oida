"""Known synthetic signals and annotations, kept on the coordinator side."""

from __future__ import annotations

import io
import wave
from dataclasses import dataclass

import numpy as np

RATE = 16_000
SECONDS = 6
FRAMES = RATE * SECONDS


@dataclass(frozen=True)
class Signal:
    label: str
    wav: bytes
    # None means unannotated. An empty tuple means no onsets after the window starts.
    onsets: tuple[float, ...] | None = None


def _signal(label, samples, onsets=None) -> Signal:
    pcm = np.rint(np.clip(samples, -1, 1) * 32767).astype("<i2")
    if pcm.shape != (FRAMES,):
        raise ValueError("unexpected synthetic length")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setparams((1, 2, RATE, FRAMES, "NONE", "not compressed"))
        wav.writeframes(pcm.tobytes())
    return Signal(label, buf.getvalue(), onsets)


def _pulses(label: str, *onsets: float) -> Signal:
    samples = np.zeros(FRAMES)
    length = RATE // 20
    burst = 0.65 * np.sin(2 * np.pi * 800 * np.arange(length) / RATE) * np.hanning(length)
    for when in onsets:
        start = round(when * RATE)
        samples[start:start + length] = burst
    return _signal(label, samples, onsets)


def corpus() -> tuple[dict[str, Signal], dict[str, tuple[Signal, ...]]]:
    """Fixed PCM across study seeds. Only IDs and presentation order rotate."""
    t = np.arange(FRAMES) / RATE
    noise = np.random.Generator(np.random.PCG64(1009)).uniform(-1, 1, FRAMES)

    def tone(hz):
        return np.sin(2 * np.pi * hz * t)

    def sweep(start, end):
        return np.sin(2 * np.pi * (start * t + (end - start) * t**2 / (2 * SECONDS)))

    probes = {
        "silence": _signal("zero", np.zeros(FRAMES), ()),
        "sweep": _signal("rising", 0.32 * sweep(180, 3100)),
        "pulses": _pulses("separated", 0.6, 2.5, 4.8),
    }
    # Noise, modulated carriers and inharmonic mixtures stand in for restricted
    # material. In particular, the voice proxy contains no words or recording.
    low_noise = np.convolve(noise, np.ones(64) / 64, mode="same")
    dense = sum(tone(hz) for hz in (113, 293, 467, 797, 1193, 2039, 3119, 3917)) / 12
    singles = [
        probes["silence"],
        _signal("quiet", 0.0003 * tone(530), ()),
        _pulses("transient", 2.25),
        _signal("texture", 0.32 * np.where(t < 3, tone(420), noise)),
        _signal("field-wind-proxy", low_noise * (0.65 + 0.35 * tone(0.4))),
        _signal("field-rain-proxy", 0.3 * noise * (0.2 + 0.8 * (tone(9) > 0.8))),
        _signal("mix-fixed-band-proxy", dense + 0.12 * noise),
        _signal("mix-moving-band-proxy", dense * (0.6 + 0.4 * tone(2)) + 0.18 * sweep(3500, 250)),
        _signal("speech-in-noise-proxy", 0.13 * noise + 0.08 * (1 + tone(4)) * (
            tone(130) + tone(650) + tone(1430)
        )),
    ]
    cases = {signal.label: (signal,) for signal in singles}
    cases.update({
        "pair-order": (_pulses("early", 0.75), _pulses("late", 4.25)),
        "pair-offset": (_pulses("base", 1.0, 3.0), _pulses("lag", 1.25, 3.25)),
        "pair-silence": (_pulses("present", 2.5, 4.5), probes["silence"]),
    })
    return probes, cases
