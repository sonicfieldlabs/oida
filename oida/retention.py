"""One decision for derived records, including history and declined listens."""

from typing import Any


def may_retain(
    privacy_mode: str | None, policy: Any, *, incognito: bool = False
) -> bool:
    # 'ephemeral' governs raw capture lifetime. Derived storage is governed
    # separately. An absent/unknown mode never grants permission.
    return (
        not incognito
        and privacy_mode in ("ephemeral", "session", "saved")
        and not (policy and policy.forbids_retention("memory"))
    )


def has_full_event(event: dict[str, Any]) -> bool:
    return (
        bool(event.get("id"))
        and not event.get("representation")
        and event.get("privacy_mode") in ("ephemeral", "session", "saved", "incognito")
        and event.get("raw_audio_policy")
        in ("not_stored", "temp", "external_ref", "saved")
        and all(
            isinstance(event.get(key), dict)
            for key in (
                "listening_context",
                "listening_provenance",
                "source",
                "segment",
                "aggregate",
            )
        )
        and isinstance(event.get("routes"), list)
    )
