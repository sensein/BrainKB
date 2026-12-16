"""Submission states and the transitions between them.

Follows "Ingestion, Part 1: from submission to data in the graph" (the BrainKB
plans document, revised 2026-12-09). States say where a submission is; processes
move it from one state to the next. Every allowed move is listed in TRANSITIONS,
and nothing else may change a submission's status.
"""

from __future__ import annotations

from enum import Enum
from typing import Dict, FrozenSet, Tuple


class State(str, Enum):
    # Running (automatic)
    CHECKING_FILE = "checking_file"
    SCREENING = "screening"
    VALIDATING_MODEL = "validating_model"
    VALIDATING_DATA = "validating_data"
    CONNECTING = "connecting"
    LOADING = "loading"
    # Waiting for a person
    AWAITING_SUBMITTER = "awaiting_submitter"
    IN_REVIEW = "in_review"
    # Needs an admin
    LOAD_FAILED = "load_failed"
    # Parked
    ORPHANED = "orphaned"
    # End states
    INGESTED = "ingested"
    VALIDATION_FAILED = "validation_failed"
    SCREENING_FAILED = "screening_failed"
    STOPPED_BY_SUBMITTER = "stopped_by_submitter"
    REMOVED = "removed"
    CHANGES_REQUESTED = "changes_requested"
    REJECTED = "rejected"
    LOAD_CANCELLED = "load_cancelled"


RUNNING: FrozenSet[State] = frozenset({
    State.CHECKING_FILE, State.SCREENING, State.VALIDATING_MODEL,
    State.VALIDATING_DATA, State.CONNECTING, State.LOADING,
})
WAITING: FrozenSet[State] = frozenset({State.AWAITING_SUBMITTER, State.IN_REVIEW})
END_STATES: FrozenSet[State] = frozenset({
    State.INGESTED, State.VALIDATION_FAILED, State.SCREENING_FAILED,
    State.STOPPED_BY_SUBMITTER, State.REMOVED, State.CHANGES_REQUESTED,
    State.REJECTED, State.LOAD_CANCELLED,
})

# States in which the staging graph exists (from Data validation on, until an end state).
HAS_STAGING: FrozenSet[State] = frozenset({
    State.CONNECTING, State.LOADING, State.IN_REVIEW, State.LOAD_FAILED, State.ORPHANED,
})

S = State

# (from, to) -> the process that makes the move. Process names follow the document's
# process table (1-13); "pipeline" marks a move between two automatic steps.
TRANSITIONS: Dict[Tuple[State, State], str] = {
    # 2 File check
    (S.CHECKING_FILE, S.SCREENING): "file_check",
    (S.CHECKING_FILE, S.VALIDATION_FAILED): "file_check",
    # 3 Screen
    (S.SCREENING, S.VALIDATING_MODEL): "screen",
    (S.SCREENING, S.VALIDATING_DATA): "screen",
    (S.SCREENING, S.AWAITING_SUBMITTER): "screen",
    (S.SCREENING, S.SCREENING_FAILED): "screen",
    # 4a Model validation
    (S.VALIDATING_MODEL, S.VALIDATING_DATA): "model_validation",
    (S.VALIDATING_MODEL, S.IN_REVIEW): "model_validation",
    (S.VALIDATING_MODEL, S.LOADING): "model_validation",
    (S.VALIDATING_MODEL, S.AWAITING_SUBMITTER): "model_validation",
    (S.VALIDATING_MODEL, S.VALIDATION_FAILED): "model_validation",
    # 4b Data validation
    (S.VALIDATING_DATA, S.CONNECTING): "data_validation",
    (S.VALIDATING_DATA, S.VALIDATION_FAILED): "data_validation",
    # 5 Enrich and connect
    (S.CONNECTING, S.IN_REVIEW): "enrich",
    (S.CONNECTING, S.LOADING): "enrich",
    (S.CONNECTING, S.AWAITING_SUBMITTER): "enrich",
    # 6 Respond to flags and suggestions: continue to the step after the one that asked
    (S.AWAITING_SUBMITTER, S.VALIDATING_MODEL): "respond",
    (S.AWAITING_SUBMITTER, S.VALIDATING_DATA): "respond",
    (S.AWAITING_SUBMITTER, S.IN_REVIEW): "respond",
    (S.AWAITING_SUBMITTER, S.LOADING): "respond",
    (S.AWAITING_SUBMITTER, S.STOPPED_BY_SUBMITTER): "respond",
    # 7 Review (curated spaces)
    (S.IN_REVIEW, S.LOADING): "review",
    (S.IN_REVIEW, S.CHANGES_REQUESTED): "review",
    (S.IN_REVIEW, S.REJECTED): "review",
    (S.IN_REVIEW, S.STOPPED_BY_SUBMITTER): "withdraw",
    # 8 Load
    (S.LOADING, S.INGESTED): "load",
    (S.LOADING, S.LOAD_FAILED): "load",
    # 9-13 Admin
    (S.AWAITING_SUBMITTER, S.ORPHANED): "mark_orphaned",
    (S.ORPHANED, S.AWAITING_SUBMITTER): "unorphan",
    (S.ORPHANED, S.REMOVED): "remove_orphaned",
    (S.LOAD_FAILED, S.LOADING): "retry_load",
    (S.LOAD_FAILED, S.LOAD_CANCELLED): "cancel_load",
}


class InvalidTransition(ValueError):
    pass


def check_transition(current: State, new: State) -> str:
    """Return the process name for ``current -> new``, or raise InvalidTransition."""
    current, new = State(current), State(new)
    try:
        return TRANSITIONS[(current, new)]
    except KeyError:
        raise InvalidTransition(f"a submission can't go from {current.value} to {new.value}") from None


def is_end(state: State) -> bool:
    return State(state) in END_STATES


def after_screen(has_model: bool) -> State:
    return S.VALIDATING_MODEL if has_model else S.VALIDATING_DATA


def after_model_validation(has_data: bool, curated: bool) -> State:
    if has_data:
        return S.VALIDATING_DATA
    return S.IN_REVIEW if curated else S.LOADING


def after_enrich(curated: bool) -> State:
    return S.IN_REVIEW if curated else S.LOADING


def after_response(asked_by: State, has_model: bool, has_data: bool, curated: bool) -> State:
    """The step after the one that asked the submitter (process 6, "continue")."""
    asked_by = State(asked_by)
    if asked_by == S.SCREENING:
        return after_screen(has_model)
    if asked_by == S.VALIDATING_MODEL:
        return after_model_validation(has_data, curated)
    if asked_by == S.CONNECTING:
        return after_enrich(curated)
    raise InvalidTransition(f"{asked_by.value} never waits for the submitter")
