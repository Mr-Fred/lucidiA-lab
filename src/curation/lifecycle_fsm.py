"""Pure 16-state content lifecycle finite state machine (`EC-12`).

Enforces deterministic transitions across Context A (discovery, deduplication,
pre-filtering, LLM triage, HITL Gate 1) and Context B (storyboarding, HITL
Gate 2, rendering, and publishing), including evergreen re-checks and permanent
404/410 dead-lettering.
"""

from __future__ import annotations

import logging

from src.curation.content_models import ContentState
from src.curation.exceptions import ContentStateError

logger = logging.getLogger(__name__)

# Complete directed transition graph aligned with docs/ARCHITECTURE.md §4.
_ALLOWED_TRANSITIONS: dict[ContentState, frozenset[ContentState]] = {
    # Entry state: a fetch outcome decides skip, retry, dead-letter, or progress.
    ContentState.DISCOVERED: frozenset(
        {
            ContentState.UNCHANGED_SKIPPED,
            ContentState.FETCH_FAILED_RETRYABLE,
            ContentState.DEAD_LETTER,
            ContentState.FETCHED,
        }
    ),
    # Evergreen hubs may re-enter DISCOVERED on subsequent polling runs.
    ContentState.UNCHANGED_SKIPPED: frozenset({ContentState.DISCOVERED}),
    ContentState.FETCH_FAILED_RETRYABLE: frozenset(
        {
            ContentState.DISCOVERED,
            ContentState.DEAD_LETTER,
        }
    ),
    # Terminal states below have no outgoing edges, so they can never be revived.
    ContentState.DEAD_LETTER: frozenset(),
    ContentState.FETCHED: frozenset(
        {
            ContentState.DUPLICATE_CLUSTERED,
            ContentState.PREFILTERED_OUT,
            ContentState.TRIAGE_PENDING,
        }
    ),
    ContentState.DUPLICATE_CLUSTERED: frozenset(),
    ContentState.PREFILTERED_OUT: frozenset(),
    ContentState.TRIAGE_PENDING: frozenset(
        {
            ContentState.REJECTED_LOW_SIGNAL,
            ContentState.TRIAGED_CANDIDATE,
        }
    ),
    ContentState.REJECTED_LOW_SIGNAL: frozenset(),
    ContentState.TRIAGED_CANDIDATE: frozenset(
        {
            ContentState.ARCHIVED_BY_HUMAN,
            ContentState.APPROVED_FOR_SYNTHESIS,
        }
    ),
    ContentState.ARCHIVED_BY_HUMAN: frozenset(),
    # Context B begins here: only Gate-1-approved items may be storyboarded.
    ContentState.APPROVED_FOR_SYNTHESIS: frozenset({ContentState.STORYBOARD_DRAFTED}),
    ContentState.STORYBOARD_DRAFTED: frozenset({ContentState.STORYBOARD_APPROVED}),
    ContentState.STORYBOARD_APPROVED: frozenset({ContentState.RENDERED_PREVIEW}),
    ContentState.RENDERED_PREVIEW: frozenset({ContentState.PUBLISHED}),
    ContentState.PUBLISHED: frozenset(),
}


def can_transition(current: ContentState, target: ContentState) -> bool:
    """Return whether transitioning from `current` to `target` is legal.

    Args:
        current: The item's current lifecycle state.
        target: The desired next lifecycle state.

    Returns:
        True if the transition edge exists in the FSM graph, False otherwise.
    """
    # Unknown states fall back to an empty edge set, so lookups fail closed.
    return target in _ALLOWED_TRANSITIONS.get(current, frozenset())


def validate_transition(current: ContentState, target: ContentState) -> ContentState:
    """Validate and return `target` if the transition is legal, else raise.

    Args:
        current: The item's current lifecycle state.
        target: The desired next lifecycle state.

    Returns:
        The validated `target` state.

    Raises:
        ContentStateError: If the transition edge is not permitted by the FSM.
    """
    if not can_transition(current, target):
        # Emit lazy structured warning before failing closed on illegal edges.
        logger.warning("Blocked illegal lifecycle transition: %s -> %s", current, target)
        raise ContentStateError(
            f"Illegal content lifecycle transition: {current.value} -> {target.value}"
        )
    return target
