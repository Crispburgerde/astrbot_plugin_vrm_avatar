"""Stage timing instrumentation for the performance pipeline.

One :class:`StageTimer` per pipeline run records monotonic timestamps at
milestones along "trigger → LLM request → reply ready → director → TTS →
alignment → broadcast". The timer travels with the triggering event
(stored in the event's extras by the code that starts the run, e.g. the
WebSocket interaction receive loop) so it survives the hop into the
pipeline's own task, where ``on_decorating_result`` retrieves it and
activates it as a ContextVar for the performance build — deep helpers
(TTS, alignment) can then call :func:`mark_stage` without any new
plumbing. Whether the run completes or aborts at any milestone, a final
summary line is logged at debug level showing the delta between each
consecutive pair of milestones, so the dominant latency stage can be
read off directly when diagnostics are needed.
"""

import time
from contextvars import ContextVar, Token

from astrbot.api import logger

_current_timer: ContextVar["StageTimer | None"] = ContextVar(
    "vrm_avatar_stage_timer", default=None
)


class StageTimer:
    """Milestone recorder for one pipeline run.

    ``mark`` records (stage name, monotonic time); the summary prints
    the delta from each milestone to the next plus the total from timer
    creation to the last milestone. Marks after the summary has been
    logged are ignored so a late-arriving stage cannot corrupt a run
    that already finished.
    """

    def __init__(self, label: str) -> None:
        self.label = label
        self._created_at = time.monotonic()
        self._marks: list[tuple[str, float]] = []
        self._summary_logged = False

    def mark(self, stage: str) -> None:
        """Record that the run has reached ``stage`` at this instant."""
        if self._summary_logged:
            return
        now = time.monotonic()
        previous = self._marks[-1][1] if self._marks else self._created_at
        self._marks.append((stage, now))
        logger.debug(f"[Timing] {self.label}: {stage} (+{now - previous:.3f}s)")

    def log_summary(self) -> None:
        """Log the per-stage deltas and total for this run (once)."""
        if self._summary_logged:
            return
        self._summary_logged = True
        parts: list[str] = []
        previous = self._created_at
        for stage, at in self._marks:
            parts.append(f"{stage} +{at - previous:.3f}s")
            previous = at
        total = previous - self._created_at
        if parts:
            logger.debug(
                f"[Timing] {self.label}: total {total:.3f}s | " + " | ".join(parts)
            )
        else:
            logger.debug(f"[Timing] {self.label}: no milestones reached")


def mark_stage(stage: str) -> None:
    """Mark a milestone on the currently active timer, if any.

    Called from deep pipeline helpers (TTS, alignment) that have no
    access to the triggering event. With no active timer this is a
    no-op, so callers need not check whether timing is running.
    """
    timer = _current_timer.get()
    if timer is not None:
        timer.mark(stage)


def activate_stage_timer(timer: StageTimer) -> Token["StageTimer | None"]:
    """Make ``timer`` the active timer for the current task.

    Returns the reset token for :func:`deactivate_stage_timer`. Deep
    helpers in the same task then reach it via :func:`mark_stage`.
    """
    return _current_timer.set(timer)


def deactivate_stage_timer(token: Token["StageTimer | None"]) -> None:
    """Undo a previous :func:`activate_stage_timer`."""
    _current_timer.reset(token)
