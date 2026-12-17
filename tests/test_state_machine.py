from __future__ import annotations

import itertools

import pytest

from protocol.state_machine import TERMINAL, TRANSITIONS, Event, InvalidTransition, State, is_terminal, next_state


def run(events, start=None):
    s = start
    for e in events:
        s = next_state(s, e)
    return s


def test_payer_happy_path():
    E = Event
    path = [E.SUBMIT, E.BEGIN_REVIEW, E.PEND, E.PROVIDE_INFO, E.BEGIN_REVIEW, E.APPROVE]
    assert run(path) == State.APPROVED


def test_provider_happy_path_skips_under_review():
    assert run([Event.SUBMIT, Event.PEND, Event.PROVIDE_INFO, Event.APPROVE]) == State.APPROVED


def test_direct_decisions():
    assert run([Event.SUBMIT, Event.BEGIN_REVIEW, Event.DENY]) == State.DENIED
    assert run([Event.SUBMIT, Event.DENY]) == State.DENIED  # provider view


def test_second_pend_allowed():
    assert run([Event.SUBMIT, Event.PEND, Event.PROVIDE_INFO, Event.PEND]) == State.PENDED


@pytest.mark.parametrize("state", [s for s in State if s not in TERMINAL])
def test_escalate_from_every_live_state(state):
    assert next_state(state, Event.ESCALATE) == State.ESCALATED


@pytest.mark.parametrize("state", sorted(TERMINAL))
@pytest.mark.parametrize("event", list(Event))
def test_terminal_states_have_no_exits(state, event):
    with pytest.raises(InvalidTransition):
        next_state(state, event)


# Every (state, event) pair not in the table must raise. Listing the allowed set
# explicitly here (not deriving it from TRANSITIONS) means an accidental table
# change shows up as a test failure.
ALLOWED = {
    (None, Event.SUBMIT),
    (State.SUBMITTED, Event.BEGIN_REVIEW),
    (State.INFO_RECEIVED, Event.BEGIN_REVIEW),
    (State.UNDER_REVIEW, Event.PEND),
    (State.UNDER_REVIEW, Event.APPROVE),
    (State.UNDER_REVIEW, Event.DENY),
    (State.PENDED, Event.PROVIDE_INFO),
    (State.SUBMITTED, Event.PEND),
    (State.SUBMITTED, Event.APPROVE),
    (State.SUBMITTED, Event.DENY),
    (State.INFO_RECEIVED, Event.PEND),
    (State.INFO_RECEIVED, Event.APPROVE),
    (State.INFO_RECEIVED, Event.DENY),
} | {(s, Event.ESCALATE) for s in State if s not in TERMINAL}


def test_table_matches_allowed_set():
    assert set(TRANSITIONS) == ALLOWED


@pytest.mark.parametrize("state,event", list(itertools.product([None, *State], Event)))
def test_every_pair(state, event):
    if (state, event) in ALLOWED:
        next_state(state, event)
    else:
        with pytest.raises(InvalidTransition) as exc:
            next_state(state, event)
        assert exc.value.state == state and exc.value.event == event


def test_is_terminal():
    assert is_terminal(State.APPROVED) and not is_terminal(State.PENDED) and not is_terminal(None)
