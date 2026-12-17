"""Case state machine: an explicit transitions table. Anything not listed raises.

One table serves both agents. The provider and payer see the same case from
different sides:

- UNDER_REVIEW exists only on the payer. It means "review started, LLM call may
  be in flight". The provider never observes it (no message announces it), so
  the provider moves straight from SUBMITTED to PENDED / APPROVED / DENIED.
- INFO_RECEIVED on the provider means "info sent"; on the payer, "info arrived".
  From there the payer starts a new review (BEGIN_REVIEW); the provider waits
  for the next pend or the decision.

Invariant 2 only compares *final* states, which are identical on both sides.

ESCALATED (human queue) is reachable from any non-terminal state and is
terminal for the protocol. Auto-deny on deadline is deliberately absent.
"""

from __future__ import annotations

from enum import StrEnum


class State(StrEnum):
    SUBMITTED = "SUBMITTED"
    UNDER_REVIEW = "UNDER_REVIEW"
    PENDED = "PENDED"
    INFO_RECEIVED = "INFO_RECEIVED"
    APPROVED = "APPROVED"
    DENIED = "DENIED"
    ESCALATED = "ESCALATED"


class Event(StrEnum):
    SUBMIT = "SUBMIT"  # case created (provider sends / payer receives submit_request)
    BEGIN_REVIEW = "BEGIN_REVIEW"  # payer only
    PEND = "PEND"
    PROVIDE_INFO = "PROVIDE_INFO"
    APPROVE = "APPROVE"
    DENY = "DENY"
    ESCALATE = "ESCALATE"


class InvalidTransition(ValueError):
    def __init__(self, state: State | None, event: Event):
        self.state = state
        self.event = event
        super().__init__(f"event {event} not allowed from state {state}")


TERMINAL: frozenset[State] = frozenset({State.APPROVED, State.DENIED, State.ESCALATED})

S, E = State, Event
TRANSITIONS: dict[tuple[State | None, Event], State] = {
    (None, E.SUBMIT): S.SUBMITTED,
    # payer
    (S.SUBMITTED, E.BEGIN_REVIEW): S.UNDER_REVIEW,
    (S.INFO_RECEIVED, E.BEGIN_REVIEW): S.UNDER_REVIEW,
    (S.UNDER_REVIEW, E.PEND): S.PENDED,
    (S.UNDER_REVIEW, E.APPROVE): S.APPROVED,
    (S.UNDER_REVIEW, E.DENY): S.DENIED,
    # both
    (S.PENDED, E.PROVIDE_INFO): S.INFO_RECEIVED,
    # provider's view (never sees UNDER_REVIEW)
    (S.SUBMITTED, E.PEND): S.PENDED,
    (S.SUBMITTED, E.APPROVE): S.APPROVED,
    (S.SUBMITTED, E.DENY): S.DENIED,
    (S.INFO_RECEIVED, E.PEND): S.PENDED,
    (S.INFO_RECEIVED, E.APPROVE): S.APPROVED,
    (S.INFO_RECEIVED, E.DENY): S.DENIED,
    # escalation from any live state
    **{(s, E.ESCALATE): S.ESCALATED for s in State if s not in TERMINAL},
}
del S, E


def next_state(state: State | None, event: Event) -> State:
    """Return the state after `event`, or raise InvalidTransition. `None` means the case doesn't exist yet."""
    try:
        return TRANSITIONS[(state, event)]
    except KeyError:
        raise InvalidTransition(state, event) from None


def is_terminal(state: State | None) -> bool:
    return state in TERMINAL
