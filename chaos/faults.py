"""Named crash points inside the agents.

`crash(point, case_id)` is a no-op unless CHAOS_PROFILE has a crash probability
and CHAOS_STATE_DIR is set. When it fires, the process SIGKILLs itself: no
`finally` blocks, no flushing, the same as `kill -9`.

Whether a (seed, point, case) crashes is a pure function of those three, so the
crash schedule is reproducible. It fires at most once (a marker file records
it), otherwise a restarted agent would die at the same place forever.
"""

from __future__ import annotations

import hashlib
import os
import signal
from pathlib import Path

from chaos.profiles import get_profile

# Every point, prefixed at run time with the role ("payer.after_llm").
POINTS = (
    "before_commit",  # inside receive's transaction, after the handler
    "after_commit_receive",  # message committed, ack not yet returned
    "after_llm",  # model answered, proposal not yet stored
    "after_decision",  # proposal stored, not yet applied
    "after_commit_work",  # state change committed, reply not yet sent
    "after_send",  # peer answered, outcome not yet recorded
)


def chance(seed: str, *parts: str) -> float:
    """A stable number in [0, 1) for these inputs, the same in every process."""
    digest = hashlib.sha256("|".join((seed, *parts)).encode()).digest()
    return int.from_bytes(digest[:8], "big") / 2**64


def should_crash(point: str, case_id: str) -> bool:
    """True once per (point, case) that the seed selects. Records that it has fired."""
    name, state_dir = os.environ.get("CHAOS_PROFILE"), os.environ.get("CHAOS_STATE_DIR")
    if not name or not state_dir:
        return False
    seed = os.environ.get("CHAOS_SEED", "0")
    if chance(seed, point, case_id) >= get_profile(name).crash:
        return False
    Path(state_dir).mkdir(parents=True, exist_ok=True)
    marker = Path(state_dir) / hashlib.sha256(f"{point}|{case_id}".encode()).hexdigest()
    try:
        fd = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return False
    os.write(fd, f"{point} {case_id}\n".encode())
    os.fsync(fd)
    os.close(fd)
    return True


def crash(point: str, case_id: str) -> None:
    if should_crash(point, case_id):
        os.kill(os.getpid(), signal.SIGKILL)
