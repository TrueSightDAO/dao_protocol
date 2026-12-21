"""Fakes for the native package tests (KAN-281 unit 2)."""

from __future__ import annotations

from typing import Any

from truesight_dao_client.server.native.base import FlowSpec


class RecordingHandler:
    """A handler that records the contexts it was called with."""

    def __init__(self, exc: BaseException | None = None) -> None:
        self.calls: list[Any] = []
        self._exc = exc

    def __call__(self, ctx: Any) -> None:
        self.calls.append(ctx)
        if self._exc is not None:
            raise self._exc


class RecordingProbe:
    """A dedupe probe whose answers are scripted, and whose calls are counted."""

    def __init__(self, *answers: bool) -> None:
        self._answers = list(answers)
        self.calls = 0

    def __call__(self, text: str) -> bool:
        self.calls += 1
        if len(self._answers) > 1:
            return self._answers.pop(0)
        return self._answers[0] if self._answers else False


def make_spec(
    name: str = "sales",
    *,
    tags: tuple[str, ...] = ("[SALES EVENT]",),
    spreadsheet_id: str = "sheet-1",
    handler: Any = None,
    seen: Any = None,
    dedupe_key: Any = None,
    claim: Any = None,
    release: Any = None,
    replaces_actions: tuple[str, ...] = (),
) -> FlowSpec:
    return FlowSpec(
        name=name,
        event_tags=tags,
        spreadsheet_id=spreadsheet_id,
        handler=handler,
        seen=seen,
        dedupe_key=dedupe_key,
        claim=claim,
        release=release,
        replaces_actions=replaces_actions,
    )


class Recorder:
    """A claim/release hook that records the metas it saw, optionally raising."""

    def __init__(
        self, exc: BaseException | None = None, log: list | None = None, tag: str = ""
    ) -> None:
        self.calls: list[Any] = []
        self._exc = exc
        self._log = log
        self._tag = tag

    def __call__(self, meta: Any) -> None:
        self.calls.append(meta)
        if self._log is not None:
            self._log.append(self._tag)
        if self._exc is not None:
            raise self._exc
