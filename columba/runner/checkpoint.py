"""The checkpoint watcher (story 7.5 D2, C8): a thread beside the session.

Every `session.CHECKPOINT_POLL_SECONDS` it reads `out/notes.json`,
`findings.json` and `e2e.json` (those present, regular files, not links,
at most 1 MB each), the invocation ids of `out/tests.jsonl` and of the
carried attempts, the declared checks of the current generation and
`changes_modules` from env.json. When the set is coherent
(`schemas.checkpoint_problems` empty) and differs from the current
generation's, it becomes the next generation (`columba.checkpoint`). The
first one that opens the static gate ends the `reading` phase. A
broken write, a dangling reference or an unchanged set is left alone: the
current generation stands. The bring-up's static gate, the controller's
collection and a resume all read the current generation only.
"""

from __future__ import annotations

import contextlib
import json
import logging
import threading
from collections.abc import Collection
from pathlib import Path
from typing import Any

from columba import checkpoint as cp
from columba import phases, schemas, session
from columba.runner.odoo_env import static_gate_open

log = logging.getLogger(__name__)


class Watcher:
    def __init__(
        self,
        out: Path,
        *,
        attempt: int,
        env_path: Path,
        carried: Collection[str] = (),
        poll_seconds: float = session.CHECKPOINT_POLL_SECONDS,
        previous: cp.PreviousReview | None = None,
    ) -> None:
        self.out = out
        self.attempt = attempt
        self.env_path = env_path
        self.carried = frozenset(carried)
        self.poll_seconds = poll_seconds
        self.previous = previous
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self.taken = 0  # generations written by this watcher
        self._reading: str | None = None  # since when, until the gate opens

    def changes(self) -> bool:
        try:
            env = json.loads(self.env_path.read_bytes())
            schemas.validate_env(env)
        except (OSError, ValueError, RecursionError):
            return False
        return cp.changes_modules(env)

    def invocations(self) -> set[str]:
        return cp.invocations_of(self.out) | set(self.carried)

    def poll(self) -> cp.Generation | None:
        """One round: the new generation, or None when nothing was taken."""
        with self._lock:
            try:
                return self._poll()
            except Exception as error:  # noqa: BLE001 - the current one stands
                log.warning("checkpoint not taken (%s)", type(error).__name__)
                return None

    def _poll(self) -> cp.Generation | None:
        files = cp.read_set(self.out)
        if not files:
            return None
        current = cp.current(self.out)
        if current is not None and current.files == files:
            return None
        if session.NOTES not in files:
            return None
        if schemas.error_paths("notes", files[session.NOTES]):
            return None
        required = cp.declared(
            current.required if current is not None else [],
            files[session.NOTES],
            attempt=self.attempt,
            seq=cp.next_seq(self.out),
        )
        changes = self.changes()
        invocations = self.invocations()
        if cp.problems(
            files,
            invocations=invocations,
            required=required,
            changes=changes,
            previous=self.previous,
        ):
            return None
        carried = current.meta.get("carried_from") if current is not None else None

        def check(generation: cp.Generation) -> list[str]:
            return cp.problems(
                generation.files,
                invocations=invocations,
                required=generation.required,
                changes=changes,
                previous=self.previous,
            )

        taken = cp.write_generation(
            self.out,
            files,
            attempt=self.attempt,
            required=required,
            carried_from=carried,
            check=check,
        )
        self.taken += 1
        self._end_reading(taken.meta["taken_at"])
        return taken

    def _end_reading(self, at: str) -> None:
        if self._reading is not None and static_gate_open(self.out):
            event = phases.Event("reading", self._reading, at, "ok")
            phases.append(self.out, event)
            self._reading = None

    # --- the thread -------------------------------------------------------------

    def start(self) -> None:
        self._reading = started = phases.now()
        phases.append(self.out, phases.Event("reading", started))
        self._end_reading(started)  # a resumed attempt's gate is open already
        self._thread = threading.Thread(
            target=self._main, name="checkpoint", daemon=True
        )
        self._thread.start()

    def _main(self) -> None:
        while not self._stop.wait(self.poll_seconds):
            self.poll()

    def stop(self) -> Any:
        """Stop the thread, then take a last checkpoint of what is there."""
        self._stop.set()
        if self._thread is not None:
            with contextlib.suppress(RuntimeError):
                self._thread.join(self.poll_seconds + 30)
        return self.poll()
