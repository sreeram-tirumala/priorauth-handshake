"""Named fault profiles. Probabilities are per message attempt (network) or per (crash point, case)."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Profile:
    name: str
    drop_request: float = 0.0  # message never reaches the receiver
    drop_response: float = 0.0  # receiver processed it, sender never hears back
    duplicate: float = 0.0  # delivered a second time shortly after
    delay: float = 0.0  # held up to max_delay_s, which reorders concurrent messages
    max_delay_s: float = 0.2
    replay: float = 0.0  # captured bytes sent again 0.5-3 s later
    forge: float = 0.0  # an extra forged message (bad signature, wrong sender or stale)
    crash: float = 0.0  # kill the agent at a named point (at most once per point and case)


_NET = dict(drop_request=0.15, drop_response=0.10, duplicate=0.20, delay=0.30, replay=0.05, forge=0.05)

PROFILES = {
    p.name: p
    for p in (
        Profile("none"),
        Profile("drop_dup", **_NET),
        Profile("crashes", crash=0.02),
        Profile("drop_dup_crashes", **_NET, crash=0.02),
    )
}


def get_profile(name: str) -> Profile:
    key = name.replace("+", "_").replace("-", "_")
    if key not in PROFILES:
        raise ValueError(f"unknown profile {name!r}; expected one of {', '.join(PROFILES)}")
    return PROFILES[key]
