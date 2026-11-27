"""The always-listening loop: microphone blocks -> utterances -> HandsFree controller."""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from .handsfree import HandsFree, Outcome

if TYPE_CHECKING:  # numpy-backed: only needed for the annotation, so keep_warm works without the voice extra
    from .segmenter import Segmenter


def run_listener(
    stream: Any,
    segmenter: Segmenter,
    controller: HandsFree,
    stop: threading.Event,
    on_outcome: Callable[[Outcome], None] = lambda o: None,
    alerts: Any = None,
) -> None:
    for block in stream.blocks(stop):
        idle = controller.tick()  # before the mute check: the idle timeout must not be delayed by a playing cue
        if idle is not None:
            on_outcome(idle)
        if alerts is not None:  # agent alerts (alerts.py): never spoken over you or while dictating
            speaking = getattr(segmenter, "in_speech", None)
            busy = bool(getattr(getattr(controller, "session", None), "active", False)) or bool(
                callable(speaking) and speaking())
            try:
                shown = alerts.step(busy)
            except Exception:  # noqa: BLE001  an alert must never end always-listening mode
                shown = None
            if shown:
                on_outcome(Outcome("alert", shown))
        if controller.fb.muted():  # our own cue or spoken reply is playing
            segmenter.reset()
            continue
        if block is None:
            continue
        for utterance in segmenter.feed(block):
            try:
                on_outcome(controller.on_utterance(utterance))
            except Exception as e:  # noqa: BLE001  one bad utterance must not end always-listening mode
                on_outcome(controller.abort(f"{type(e).__name__}"))  # class name only: messages may hold heard text
            segmenter.reset()  # anything heard while we were busy is stale
            stream.flush()


def keep_warm(agent: Any, stop: threading.Event, interval_s: float, check_s: float | None = None) -> None:
    """Re-prime the model's prompt cache while the assistant sits idle, so a command after a quiet spell does not pay
    a cold prefill. Run in a daemon thread; performance depends on the selected provider and model."""
    while not stop.wait(check_s if check_s is not None else max(5.0, interval_s / 3)):
        if agent.idle_for() >= interval_s:
            agent.warm_up()
