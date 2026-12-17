"""Story 9.4: the page of a running review, from its recorded facts."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

import pytest

from columba import phases, session
from columba.controller import launcher, steps
from columba.controller.steps import Facts, Span, Step

MODULE = "my_compassion"


def at(text: str) -> datetime:
    hour, minute, second = (*map(int, text.split(":")), 0)[:3]
    return datetime(2026, 12, 17, hour, minute, second, tzinfo=UTC)


class Timeline:
    """What a review had recorded at any moment of its life."""

    def __init__(self, started, *, phases, steps=(), gate=None, labels=(), tests=()):
        self.started = at(started)
        self.phases = [self.span(*row) for row in phases]
        self.steps = [self.span(*row) for row in steps]
        if gate:  # the end of the reading, which starts with the session
            (review,) = (s for s in self.phases if s.phase == "review")
            self.steps.append(Span("reading", review.start, at(gate)))
        self.labels = [(at(when), label) for when, label in labels]
        self.tests = [(at(when), module, count) for when, module, count in tests]

    @staticmethod
    def span(phase, start, end=None):
        return Span(phase, at(start), at(end) if end else None)

    def facts(self, now, **extra):
        def known(spans):
            return [
                Span(s.phase, s.start, s.end if s.end and s.end <= now else None)
                for s in spans
                if s.start <= now
            ]

        counts: dict[str, int] = {}
        for when, module, count in self.tests:
            if when <= now:
                counts[module] = counts.get(module, 0) + count
        return Facts(
            started=self.started,
            phases=known(self.phases),
            steps=known(self.steps),
            labels=[row for row in self.labels if row[0] <= now],
            tests=counts,
            **{"modules": {MODULE}, **extra},
        )

    def page(self, now, **extra):
        return steps.page(self.facts(at(now), **extra), at(now))


def rows(page):
    """{step: (state, time)} and the current step."""
    found, current = {}, None
    for line in page.summary.splitlines()[2:]:
        if not line.startswith("|"):
            break
        name, state, time = (cell.strip() for cell in line.strip("|").split("|"))
        if name.startswith("**"):
            name = current = name.strip("*")
        found[name] = (state, time)
    return found, current


# CompassionCH/compassion-website#470, as its records have it.
PR_470 = Timeline(
    "14:30:25",
    phases=[
        ("prepare", "14:30:30", "14:30:40"),
        ("environment", "14:30:41", "14:36:55"),
        ("review", "14:36:56", "15:02:00"),
        ("cleanup", "15:02:00", "15:02:20"),
        ("check", "15:02:21", "15:02:22"),
        ("publish", "15:02:22", "15:02:30"),
    ],
    steps=[
        ("catch_up", "14:36:57", "14:42:28"),
        ("upgrade", "14:42:28", "14:43:36"),
        ("install", "14:43:40", "14:47:30"),
        ("install", "14:47:47", "14:52:56"),
        ("fixtures", "14:52:56", "14:53:40"),
        ("test", "14:53:47", "14:54:59"),
    ],
    gate="14:38:50",
    labels=[
        ("14:37:01", "reading the diff"),
        ("14:38:47", "upgrading the test databases"),
        ("14:53:45", "running the modules' tests"),
        ("14:58:10", "writing findings"),
    ],
    tests=[("14:54:59", MODULE, 2)],
)


def test_the_page_of_470_as_the_story_shows_it():
    page = PR_470.page("14:57", last_call=at("14:56:50"), usual=(23 * 60, 40 * 60))
    assert page.title == "Testing the changes (step 4 of 6), 27 min"
    assert page.summary == (
        "| Step | State | Time |\n"
        "|---|---|---|\n"
        "| Prepare the code and databases | done | 7 min |\n"
        "| Read the changes | done | 2 min |\n"
        "| Set up the test databases | done, install run twice | 15 min |\n"
        "| **Test the changes** | running tests, 2 run so far in `my_compassion`"
        " | 3 min so far |\n"
        "| Write the findings | | |\n"
        "| Publish the review | | |\n"
        "\n"
        "Recent reviews took 23 to 40 min once started. Last activity: 14:56 UTC.\n"
        "This page is updated about every minute."
    )


@pytest.mark.parametrize(
    ("now", "title", "state"),
    [
        ("14:30:32", "Preparing the code and databases (step 1 of 6), under 1 min",
         "fetching the code"),
        ("14:34", "Preparing the code and databases (step 1 of 6), 4 min",
         "preparing the databases"),
        ("14:38", "Reading the changes (step 2 of 6), 8 min",
         "reading the diff, meanwhile bringing the copy up to date"),
        # the gate is open: the upgrade waits for the catch-up, and so do we
        ("14:40", "Setting up the test databases (step 3 of 6), 10 min",
         "bringing the copy up to date"),
        ("14:43", "Setting up the test databases (step 3 of 6), 13 min",
         "upgrading the modules"),
        ("14:45", "Setting up the test databases (step 3 of 6), 15 min",
         "installing the modules from nothing"),
        ("14:47:40", "Setting up the test databases (step 3 of 6), 17 min",
         "preparing the databases"),
        ("14:50", "Setting up the test databases (step 3 of 6), 20 min",
         "installing the modules from nothing (run 2)"),
        ("14:53:10", "Setting up the test databases (step 3 of 6), 23 min",
         "adding test data, install run twice"),
        ("14:54", "Testing the changes (step 4 of 6), 24 min", "running tests"),
        ("14:59", "Writing the findings (step 5 of 6), 29 min",
         "writing the findings"),
        ("15:02:10", "Publishing the review (step 6 of 6), 32 min",
         "cleaning up"),
        ("15:02:25", "Publishing the review (step 6 of 6), 32 min",
         "posting the review"),
    ],
)  # fmt: skip
def test_470_from_start_to_end(now, title, state):
    page = PR_470.page(now)
    assert page.title == title
    found, current = rows(page)
    assert found[current][0] == state
    assert page.news[1] == state


def test_the_times_add_up_and_the_step_never_goes_back():
    before, when = 0, at("14:30:25")
    while when < at("15:02:30"):
        facts = PR_470.facts(when)
        page = steps.page(facts, when)
        assert page.news[0] >= before
        before = page.news[0]
        found, _ = rows(page)
        times = [time.split()[0] for _, time in found.values() if time]
        minutes = sum(0 if time == "under" else int(time) for time in times)
        assert abs(minutes - (when - facts.started).total_seconds() / 60) <= 3
        when += timedelta(seconds=5)


# A review that went back to testing (CompassionCH/compassion-website#467).
PR_467 = Timeline(
    "17:00",
    phases=[("environment", "17:00:10", "17:06"), ("review", "17:06", "18:30")],
    steps=[
        ("catch_up", "17:06", "17:09"),
        ("upgrade", "17:11", "17:13"),
        ("install", "17:13", "17:20"),
        ("test", "17:26", "17:40"),
        ("test", "18:21", "18:24"),
    ],
    gate="17:11",
    labels=[
        ("17:06:30", "reading the diff"),
        ("17:25", "running the modules' tests"),
        ("18:19", "writing findings"),
        ("18:20", "finishing the planned checks"),
    ],
    tests=[("17:40", MODULE, 12), ("18:24", MODULE, 3)],
)


def test_a_review_back_to_testing_stays_at_its_findings():
    page = PR_467.page("18:22")
    assert page.title == "Writing the findings (step 5 of 6), 1 h 22 min"
    found, current = rows(page)
    assert (current, found[current]) == (
        "Write the findings",
        ("running tests", "3 min so far"),
    )
    assert found["Test the changes"] == (
        f"done, 12 tests run in `{MODULE}`",
        "54 min",
    )
    after, _ = rows(PR_467.page("18:26"))
    assert after["Write the findings"][0] == "finishing the planned checks"
    assert after["Test the changes"][0] == f"done, 15 tests run in `{MODULE}`"


def test_without_end_to_end_tests_it_counts_four_steps():
    """A conflict with the base, or no stack: no database, no gate needed."""
    timeline = Timeline(
        "10:00",
        phases=[("review", "10:01", "10:20"), ("publish", "10:20", "10:21")],
        labels=[("10:02", "reading the diff"), ("10:15", "writing findings")],
    )
    page = timeline.page("10:10", e2e=False)
    assert page.title == "Reading the changes (step 2 of 4), 10 min"
    found, _ = rows(page)
    assert list(found) == [
        "Prepare the code",
        "Read the changes",
        "Write the findings",
        "Publish the review",
    ]
    assert timeline.page("10:16", e2e=False).title == (
        "Writing the findings (step 3 of 4), 16 min"
    )
    assert timeline.page("10:20:30", e2e=False).title == (
        "Publishing the review (step 4 of 4), 21 min"
    )


def test_a_resumed_review_says_so_and_starts_its_steps_again():
    """Its databases are made again; the gate its first attempt opened is."""
    timeline = Timeline(
        "12:00",
        phases=[("resume", "12:00", "12:00"), ("environment", "12:00:20", "12:05"),
                ("review", "12:05")],
        steps=[("catch_up", "12:05", "12:10"), ("upgrade", "12:10", "12:11")],
        gate="12:05",  # since the attempt before
    )  # fmt: skip
    page = timeline.page("12:03", attempt=2)
    assert page.title == "Preparing the code and databases (step 1 of 6), 3 min"
    assert "This is attempt 2, after an interruption.\n" in page.summary
    page = timeline.page("12:08", attempt=2)
    assert page.title == "Setting up the test databases (step 3 of 6), 8 min"
    assert rows(page)[0]["Read the changes"] == ("done", "under 1 min")


def test_a_result_published_after_an_interruption_runs_nothing_before_it():
    timeline = Timeline("12:00", phases=[("publish", "12:00")])
    page = timeline.page("12:02", attempt=3)
    found, _ = rows(page)
    assert page.title == "Publishing the review (step 6 of 6), 2 min"
    assert found["Set up the test databases"] == ("not repeated", "")
    assert found["Write the findings"] == ("done", "")


def test_a_review_that_tests_nothing_passes_over_those_steps():
    timeline = Timeline(
        "10:00",
        phases=[("review", "10:05")],
        gate="10:15",
        labels=[
            ("10:14", "writing findings"),  # those of its reading
            ("10:20", "writing findings"),
        ],
    )
    assert timeline.page("10:16").news == (Step.READ, "writing the findings")
    page = timeline.page("10:21")
    found, _ = rows(page)
    assert page.title == "Writing the findings (step 5 of 6), 21 min"
    assert found["Read the changes"] == ("done", "15 min")
    assert found["Test the changes"] == ("skipped", "")


def test_tests_of_the_base_while_the_agent_reads_are_no_step_of_their_own():
    timeline = Timeline(
        "10:00",
        phases=[("review", "10:05")],
        steps=[("catch_up", "10:05", "10:08"), ("test", "10:09", "10:12")],
        gate="10:20",
        labels=[("10:06", "reading the diff"), ("10:09", "running the modules' tests")],
    )
    page = timeline.page("10:10")
    assert page.title == "Reading the changes (step 2 of 6), 10 min"
    assert timeline.page("10:21").news[0] == Step.READ


def test_a_testing_label_waits_for_the_databases_it_needs():
    """Browser checks have no record: only the agent says them. It says so
    before the command that waits for the upgrade."""
    timeline = Timeline(
        "10:00",
        phases=[("review", "10:05")],
        steps=[
            ("catch_up", "10:05", "10:22"),
            ("upgrade", "10:22:20", "10:25"),
        ],
        gate="10:20",
        labels=[("10:21", "browser checks")],
    )
    assert timeline.page("10:21:30").news[0] == Step.SET_UP
    assert timeline.page("10:22:10").news[0] == Step.SET_UP  # between two steps
    assert timeline.page("10:24").news == (Step.SET_UP, "upgrading the modules")
    page = timeline.page("10:30")
    assert page.news == (Step.TEST, "checking in the browser")
    assert rows(page)[0]["Set up the test databases"] == ("done", "5 min")


def test_the_final_turn_writes_the_findings():
    timeline = Timeline(
        "10:00",
        phases=[("review", "10:05")],
        steps=[("upgrade", "10:10", "10:12"), ("test", "10:13", "10:40"),
               ("final_turn", "11:50", "11:50")],
        gate="10:10",
        labels=[("10:13", "running the modules' tests")],
    )  # fmt: skip
    assert timeline.page("11:51").news == (Step.WRITE, "writing the findings")


def test_a_step_killed_before_its_end_stops_running():
    """D8: else a dead command would look alive for ever."""
    timeline = Timeline(
        "10:00",
        phases=[("review", "10:05")],
        steps=[("upgrade", "10:10")],
        gate="10:09",
    )
    page = timeline.page("10:25")
    assert page.news == (Step.SET_UP, "upgrading the modules")
    assert "Last activity: 10:25 UTC." in page.summary
    page = timeline.page("10:40", last_call=at("10:12"))
    assert page.news == (Step.SET_UP, "preparing the databases")
    assert "Last activity: 10:12 UTC." in page.summary


def test_how_long_it_usually_takes():
    usual = (23 * 60 + 10, 40 * 60 - 20)
    assert "Recent reviews took 23 to 40 min once started. Last" in (
        PR_470.page("14:57", usual=usual).summary
    )
    late = PR_467.page("18:22", usual=usual)
    assert (
        "Recent reviews took 23 to 40 min once started;"
        " this one takes longer than usual. Last" in late.summary
    )
    assert "Recent reviews took about 30 min once started." in (
        PR_470.page("14:57", usual=(1800, 1810)).summary
    )
    assert "Recent" not in PR_470.page("14:57").summary


# --- D4, D10: what it can say -------------------------------------------------------

SILENT = {"queue", "prepare", "review", "resume"}
SILENT |= {"reading", "final_turn", "wait_tasks"}


def test_every_phase_and_every_label_has_its_phrase():
    """D10: nothing is dropped without a trace."""
    assert set(steps.DOING) | SILENT == set(phases.PHASES)
    assert not set(steps.DOING) & SILENT
    for label in (*session.PROGRESS_LABELS, "cross_area", "required_checks"):
        shown = launcher.progress_label(label)
        assert shown in steps.SAYS, label


def live(*running, labels=(), **extra):
    """A page at 10:30, the gate open since 10:10."""
    facts = Facts(
        started=at("10:00"),
        phases=[Span("review", at("10:05"))],
        steps=[Span("reading", at("10:05"), at("10:10")), *running],
        labels=labels,
        **extra,
    )
    return steps.page(facts, at("10:30"))


def every_page():
    for phase in phases.CONTAINER_PHASES:
        yield live(Span(phase, at("10:29")))
    for phase in phases.CONTROLLER_PHASES:
        for started in ("10:01", "10:29"):
            for e2e in (True, False):
                facts = Facts(
                    started=at("10:00"), phases=[Span(phase, at(started))], e2e=e2e
                )
                yield steps.page(facts, at("10:30"))
    for label in (*steps.SAYS, f"reviewing {MODULE}", "reviewing (root)"):
        for when in ("10:06", "10:20"):
            yield live(labels=[(at(when), label)], modules={MODULE})
    for count in range(1, 4):
        installs = [
            Span("install", at(f"10:1{n}"), at(f"10:1{n}:30")) for n in range(count)
        ]
        yield live(*installs)
        yield live(*installs, Span("install", at("10:29")))
        yield live(*installs, Span("test", at("10:29")), tests={"other": count})


WORDS = {text for pair in steps.NAMES.values() for text in pair}
WORDS |= {text for pair in steps.WITHOUT_TESTS.values() for text in pair}
WORDS |= {*steps.DOING.values(), *steps.OTHERWISE.values()}
WORDS |= {text for _, text in steps.SAYS.values()}
WORDS |= {steps.DONE, steps.SKIPPED, steps.NOT_REPEATED}
COUNTED = (
    r"(, (meanwhile [a-z ]+|install run (twice|\d+ times)"
    r"|\d+( tests?)? run( so far)?( in `[a-z0-9_]+`)?)| \(run \d+\))*"
)


def test_every_page_is_made_of_the_fixed_phrases():
    texts = "|".join(sorted(map(re.escape, WORDS), key=len, reverse=True))
    duration = r"(under 1 min|\d+ min|\d+ h( \d+ min)?)"
    title = re.compile(rf"({texts}) \(step \d of [46]\), {duration}")
    row = re.compile(
        rf"\| (\*\*)?({texts})(\*\*)? \|"
        rf" (({texts}|reviewing `{MODULE}`){COUNTED} )?\| ({duration}( so far)? )?\|"
    )
    seen = set()
    for page in every_page():
        assert title.fullmatch(page.title), page.title
        table, text = page.summary.split("\n\n")
        for line in table.splitlines()[2:]:
            assert row.fullmatch(line), line
            seen.update(word for word in WORDS if word in line)
        seen.update(word for word in WORDS if word in page.title)
        last, every = text.split("\n")
        assert re.fullmatch(r"Last activity: \d\d:\d\d UTC\.", last)
        assert every == "This page is updated about every minute."
        assert not re.search(r"fail|error|@|http|<", page.title + page.summary)
    assert seen == WORDS - {steps.NOT_REPEATED}  # an attempt after the first


def test_only_the_modules_the_pr_changes_are_named():
    tests = {"a": 1, "b": 2, "c": 3, "d": 4, "sale_secret": 5, "idle": 0}
    running = Span("test", at("10:29"))

    def state(**extra):
        return live(running, tests=tests, **extra).news[1]

    assert state() == "running tests, 15 run so far"
    assert state(modules={"a"}) == (
        "running tests, 15 run so far in `a` and other modules"
    )
    assert state(modules={"a", "b", "c", "d", "idle"}) == (
        "running tests, 15 run so far in `a`, `b`, `c` and other modules"
    )
    own = live(running, tests={"a": 1, "b": 2}, modules={"a", "b"})
    assert own.news[1] == "running tests, 3 run so far in `a` and `b`"
    labels = [(at("10:20"), "reviewing sale_secret")]
    assert live(labels=labels, modules={"a"}).news[1] == "reviewing an area"


def test_times_the_container_invents_stay_inside_the_claim():
    far = [
        Span("test", datetime.fromisoformat("0001-01-01T00:00:00+23:59")),
        Span("final_turn", datetime.fromisoformat("0001-01-01T00:00:00+00:00")),
        Span("test", datetime.fromisoformat("9999-12-31T23:59:59-23:59")),
        Span(
            "upgrade",
            at("10:15"),
            datetime.fromisoformat("9999-12-31T23:59:59-23:59"),
        ),
    ]
    page = live(*far, labels=[(at("10:16"), "browser checks")])
    assert page.title == "Setting up the test databases (step 3 of 6), 30 min"
