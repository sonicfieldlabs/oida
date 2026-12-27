"""Fail-closed local speech screening, independent of optional route selection.

Only a negative decision over the entire bounded input permits listening.
No model downloads, worker requests, text, or audio files are involved here.
"""

from __future__ import annotations

import io
import math

import numpy as np
import soundfile as sf
from scipy.signal import resample_poly


class SpeechRefusal(Exception):
    def __init__(self, category: str):
        self.category = category
        super().__init__(category)


def _has_speech(samples: np.ndarray, rate: int) -> bool:
    import webrtcvad

    # Never mix opposing channels down to silence. Use a fresh detector per
    # channel and pad the final partial 20 ms frame so no tail is skipped.
    divisor = math.gcd(rate, 16000)
    for channel in samples.T:
        detector = webrtcvad.Vad(2)
        signal = resample_poly(channel, 16000 // divisor, rate // divisor)
        pcm = np.clip(np.rint(signal * 32768), -32768, 32767).astype("<i2")
        for start in range(0, len(pcm), 320):
            frame = pcm[start : start + 320].tobytes().ljust(640, b"\0")
            decision = detector.is_speech(frame, 16000)
            if decision is True:
                return True
            if decision is not False:
                raise ValueError("missing detector decision")
    return False


def screen(wav: bytes) -> None:
    """Screen exactly the WAV bytes that would be used for listening."""
    try:
        with sf.SoundFile(io.BytesIO(wav)) as audio:
            if (
                audio.format != "WAV"
                or audio.subtype not in {"PCM_16", "PCM_24", "PCM_32", "FLOAT"}
                or not 8000 <= audio.samplerate <= 192000
                or not 1 <= audio.channels <= 2
                or not 0 < audio.frames <= 60 * audio.samplerate
            ):
                raise ValueError("unsupported screening input")
            samples = audio.read(dtype="float32", always_2d=True)
            if len(samples) != audio.frames or not np.isfinite(samples).all():
                raise ValueError("invalid screening input")
            detected = _has_speech(samples, audio.samplerate)
    except Exception:
        # Detector/import/decoder failures are uncertainty. Never propagate
        # decoder messages (which may contain private input) into a receipt.
        raise SpeechRefusal("detector_unavailable") from None
    if detected is not False:
        raise SpeechRefusal(
            "withhold_speech_privacy" if detected is True else "detector_unavailable"
        )
