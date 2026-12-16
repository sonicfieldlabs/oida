"""Listening tasks shared by route, capture and planning requests."""

from typing import Literal, get_args

ListeningTask = Literal[
    "tag_events", "track_beats", "transcribe", "speech_quality",
    "bioacoustics", "audio_flamingo", "music_flamingo", "omni_3b", "omni_7b",
]
SPECIALIST_TASKS = get_args(ListeningTask)
MAX_SPECIALISTS = 3
