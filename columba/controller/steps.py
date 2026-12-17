"""The page of a running review's check (story 9.4): its recorded facts in,
the check's title and summary out. Pure: `live_page.py` reads the facts and
sends the page.

The repositories are public, so the page is. Everything it can say is the
fixed text of this module, whole numbers, times, and the names of modules the
PR itself changes (`Facts.modules`, the controller's own record). A fact the
container wrote only chooses among them: the worst it can do is show a wrong
step. The page never says that something failed (D5): the agent is still
sorting what is the PR's fault from what is not.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from enum import IntEnum

from columba.controller.render import duration_text
from columba.phases import Event


class Step(IntEnum):
    PREPARE = 1
    READ = 2
    SET_UP = 3
    TEST = 4
    WRITE = 5
    PUBLISH = 6


# --- every phrase the page can hold ---------------------------------------------

# A step's row, and the title while it is the current one.
NAMES = {
    Step.PREPARE: (
        "Prepare the code and databases",
        "Preparing the code and databases",
    ),
    Step.READ: ("Read the changes", "Reading the changes"),
    Step.SET_UP: ("Set up the test databases", "Setting up the test databases"),
    Step.TEST: ("Test the changes", "Testing the changes"),
    Step.WRITE: ("Write the findings", "Writing the findings"),
    Step.PUBLISH: ("Publish the review", "Publishing the review"),
}
WITHOUT_TESTS = {**NAMES, Step.PREPARE: ("Prepare the code", "Preparing the code")}
del WITHOUT_TESTS[Step.SET_UP], WITHOUT_TESTS[Step.TEST]
# What runs now, from a recorded phase (`columba.phases`).
DOING = {
    "environment": "preparing the databases",
    "cleanup": "removing the test databases",
    "check": "checking the findings",
    "publish": "posting the review",
    "catch_up": "bringing the copy up to date",
    "upgrade": "upgrading the modules",
    "install": "installing the modules from nothing",
    "fixtures": "adding test data",
    "rehearsal": "rehearsing the migration",
    "order": "trying a deployment order",
    "test": "running tests",
}
# What no record shows, from the agent's label (`launcher.progress_label`):
# the step it belongs to, and the text.
SAYS = {
    "preparing the databases": (Step.SET_UP, "preparing the databases"),
    "reading the rules": (Step.READ, "reading the rules"),
    "reading the diff": (Step.READ, "reading the diff"),
    "reviewing an area": (Step.READ, "reviewing an area"),
    "checking how the areas interact": (Step.READ, "checking how the areas interact"),
    "upgrading the test databases": (Step.SET_UP, "preparing the databases"),
    "running the modules' tests": (Step.TEST, "running tests"),
    "browser checks": (Step.TEST, "checking in the browser"),
    "reproducing a finding": (Step.TEST, "reproducing a finding"),
    "trying a deployment order": (Step.TEST, "trying a deployment order"),
    "asking a second opinion": (None, "asking a second opinion"),
    "writing findings": (Step.WRITE, "writing the findings"),
    "finishing the planned checks": (None, "finishing the planned checks"),
}
REVIEWING = "reviewing "  # and a module of the PR
# What a step does when neither says.
OTHERWISE = {
    Step.PREPARE: "fetching the code",
    Step.READ: "reading the changes",
    Step.SET_UP: "preparing the databases",
    Step.TEST: "running tests",
    Step.WRITE: "writing the findings",
    Step.PUBLISH: "checking the findings",
}
DONE, SKIPPED, NOT_REPEATED = "done", "skipped", "not repeated"
MAX_MODULES = 3  # named in a row

# --- the facts ------------------------------------------------------------------

SETTING_UP = ("catch_up", "upgrade", "install", "fixtures", "rehearsal")
TESTING = ("test", "order")
# Between two set-up steps a database is reset, isolated or probed, which no
# record shows: only a longer pause ends the set-up.
PAUSE = timedelta(minutes=1)


@dataclass(frozen=True)
class Span:
    phase: str
    start: datetime
    end: datetime | None = None  # None: not ended, or never recorded

    @classmethod
    def of(cls, event: Event) -> Span:
        return cls(
            event.phase,
            datetime.fromisoformat(event.started_at),
            datetime.fromisoformat(event.finished_at) if event.finished_at else None,
        )


@dataclass(frozen=True)
class Facts:
    started: datetime  # the claim
    phases: Sequence[Span] = ()  # the controller's, since the claim
    steps: Sequence[Span] = ()  # the container's
    gate: datetime | None = None  # the static gate open
    labels: Sequence[tuple[datetime, str]] = ()  # the agent's, as received
    e2e: bool = True
    tests: Mapping[str, int] = field(default_factory=dict)  # run, per module
    modules: Collection[str] = ()  # the PR's own, as the controller computed them
    last_call: datetime | None = None  # the model's
    usual: tuple[float, float] | None = None  # seconds, recent reviews
    attempt: int = 1
    # An open step older than this was killed before it could say it ended.
    longest_step: timedelta = timedelta(minutes=20)


@dataclass(frozen=True)
class Page:
    title: str
    summary: str
    # The step and what runs: a change is shown at once, a time is not one.
    news: tuple[Step, str]


# --- the page -------------------------------------------------------------------


def page(facts: Facts, now: datetime) -> Page:
    names = NAMES if facts.e2e else WITHOUT_TESTS
    steps = [  # the container's times, kept inside the claim's
        replace(span, end=span.end and min(span.end, now))
        for span in facts.steps
        if facts.started <= span.start <= now
    ]
    running = [
        span
        for span in steps
        if span.end is None
        and span.phase in DOING
        and now - span.start <= facts.longest_step
    ]
    reached = _reached(facts, steps, running, now)
    current = max(reached)
    doing = _doing(facts, running, reached)
    rows = ["| Step | State | Time |", "|---|---|---|"]
    for step, (name, _) in names.items():
        later = [when for other, when in reached.items() if other > step]
        end = min(later, default=now)
        state = time = ""
        if step == current:
            name = f"**{name}**"
            state = doing + _extras(facts, step, steps, end, doing)
            time = f"{_minutes(end - reached[step])} so far"
            news = state
        elif step < current:
            state = _state(facts, step, reached) + _extras(facts, step, steps, end)
            time = _minutes(end - reached[step]) if step in reached else ""
        rows.append(f"| {name} | {state} | {time} |".replace("  ", " "))
    total = _minutes(now - facts.started)
    place = f"step {list(names).index(current) + 1} of {len(names)}"
    attempt = (
        f"This is attempt {facts.attempt}, after an interruption.\n"
        if facts.attempt > 1
        else ""
    )
    last = _last_activity(facts, steps, running, now).astimezone(UTC)
    return Page(
        f"{names[current][1]} ({place}), {total}",
        "\n".join(rows)
        + f"\n\n{attempt}{_usual(facts, now)}Last activity: {last:%H:%M} UTC.\n"
        "This page is updated about every minute.",
        (current, news),
    )


def _reached(
    facts: Facts, steps: Sequence[Span], running: Collection[Span], now: datetime
) -> dict[Step, datetime]:
    """When each step was first reached. A step first seen after a later one
    was passed over and is left out, so the number never goes back."""
    first: dict[Step, list[datetime]] = {Step.PREPARE: [facts.started]}
    first[Step.PUBLISH] = [
        span.start for span in facts.phases if span.phase in ("check", "publish")
    ]
    session = next((span for span in facts.phases if span.phase == "review"), None)
    if session is not None:
        first[Step.READ] = [session.start]
        if session.end is not None:
            first[Step.PUBLISH].append(session.end)
        first[Step.WRITE] = [s.start for s in steps if s.phase == "final_turn"]
        # Until the gate opens the agent reads: a catch-up runs beside it, and
        # the findings it writes then are those of its reading.
        gate = facts.gate if facts.e2e else session.start
        if gate is not None:
            gate = max(gate, session.start)
            said = [
                (when, _said(label)[0]) for when, label in facts.labels if when >= gate
            ]
            first[Step.WRITE] += [w for w, step in said if step == Step.WRITE]
            if facts.e2e:
                setting_up = [s for s in steps if s.phase in SETTING_UP]
                first[Step.SET_UP] = [
                    max(s.start, gate)
                    for s in setting_up
                    if s.end is None or s.end > gate
                ]
                first[Step.TEST] = [
                    s.start for s in steps if s.phase in TESTING and s.start >= gate
                ]
                first[Step.TEST] += [
                    free
                    for when, step in said
                    if step == Step.TEST
                    and (free := _set_up_by(when, setting_up, running, now))
                ]
    reached: dict[Step, datetime] = {}
    for step in reversed(Step):
        when = min(first.get(step, ()), default=None)
        if when is not None and when <= min(reached.values(), default=when):
            reached[step] = when
    return reached


def _set_up_by(
    when: datetime,
    setting_up: Iterable[Span],
    running: Collection[Span],
    now: datetime,
) -> datetime | None:
    """`when` the agent said it tests, or the end of the set-up it had to wait
    for; None while that goes on."""
    for span in sorted(setting_up, key=lambda span: span.start):
        if span.start > when + PAUSE:
            break
        if span in running:
            return None
        when = max(when, span.end or span.start)
    return when if now - when >= PAUSE else None


def _said(label: str, modules: Collection[str] = ()) -> tuple[Step | None, str]:
    """The step and the text of a label; an area is named when it is one of
    `modules`, and a label not known here says nothing of its own."""
    area = label.removeprefix(REVIEWING)
    if area != label and area in modules:
        return Step.READ, f"{REVIEWING}`{area}`"
    return SAYS.get(label, SAYS["reviewing an area"])


def _doing(
    facts: Facts, running: Sequence[Span], reached: Mapping[Step, datetime]
) -> str:
    """What runs now: a recorded step, else what the agent said last."""
    current = max(reached)
    recorded = running
    if current in (Step.PREPARE, Step.PUBLISH):
        recorded = [s for s in facts.phases if s.end is None and s.phase in DOING]
    latest = max(recorded, key=lambda span: span.start, default=None)
    doing = DOING[latest.phase] if latest is not None else None
    if current in (Step.PREPARE, Step.PUBLISH):
        return doing or OTHERWISE[current]
    said = None
    if facts.labels:
        when, label = facts.labels[-1]
        step, text = _said(label, facts.modules)
        if step == current or when >= reached[current]:
            said = text
    if current == Step.READ and doing is not None:
        return f"{said or OTHERWISE[current]}, meanwhile {doing}"
    return doing or said or OTHERWISE[current]


def _state(facts: Facts, step: Step, reached: Mapping[Step, datetime]) -> str:
    """A past step's state. One passed over may have run later, or in an
    attempt before this one."""
    if step in reached or step not in (Step.SET_UP, Step.TEST):
        return DONE
    if step == Step.TEST and sum(facts.tests.values()):
        return DONE
    return SKIPPED if facts.attempt == 1 else NOT_REPEATED


def _extras(
    facts: Facts, step: Step, steps: Iterable[Span], end: datetime, doing: str = ""
) -> str:
    """What was counted in a step; `doing` in the current one."""
    if step == Step.SET_UP:
        runs = sum(s.phase == "install" and s.start < end for s in steps)
        if runs < 2:
            return ""
        if doing == DOING["install"]:
            return f" (run {runs})"
        return f", install run {'twice' if runs == 2 else f'{runs} times'}"
    total = sum(facts.tests.values())
    if step != Step.TEST or not total:
        return ""
    tests = "" if doing == DOING["test"] else " test" if total == 1 else " tests"
    text = f", {total}{tests} run"
    if doing:
        text += " so far"
    own = sorted(m for m, count in facts.tests.items() if count and m in facts.modules)
    if own:
        named = [f"`{module}`" for module in own[:MAX_MODULES]]
        if len(named) < sum(count > 0 for count in facts.tests.values()):
            named.append("other modules")
        *most, last = named
        text += f" in {', '.join(most)} and {last}" if most else f" in {last}"
    return text


def _last_activity(
    facts: Facts, steps: Iterable[Span], running: Collection[Span], now: datetime
) -> datetime:
    if running or any(
        span.end is None and span.phase != "review" for span in facts.phases
    ):
        return now
    times = [facts.started, facts.last_call]
    for span in (*facts.phases, *steps):
        times += [span.start, span.end]
    return min(now, max(when for when in times if when is not None))


def _usual(facts: Facts, now: datetime) -> str:
    if facts.usual is None:
        return ""
    low, high = facts.usual
    fast, slow = round(low / 60), round(high / 60)
    took = f"{fast} to {slow}" if fast < slow else f"about {slow}"
    late = (now - facts.started).total_seconds() > high
    more = "; this one takes longer than usual" if late else ""
    return f"Recent reviews took {took} min once started{more}. "


def _minutes(span: timedelta) -> str:
    minutes = int(span.total_seconds() / 60 + 0.5)
    return duration_text(minutes * 60) if minutes > 0 else "under 1 min"
