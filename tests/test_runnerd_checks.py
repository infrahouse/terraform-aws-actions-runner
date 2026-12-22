"""
The runnerd test's own judgement, without AWS or GitHub (SEC-95, slice 2): what its watch of the listening runners and
its reading of the drain's journal let through, and what they refuse.
"""

from datetime import datetime, timedelta, timezone
from typing import Dict, List, Tuple
from unittest import mock

import pytest
from requests.exceptions import ConnectionError as RequestsConnectionError

from tests.runnerd_host import RunnerdHost
from tests.runnerd_job import ListeningAnswer, ListeningWatch

OLD, NEW = "i-0aaaaaaaaaaaaaaaa", "i-0bbbbbbbbbbbbbbbb"
JOB = f"{OLD}-1-00000001"
START = datetime(2026, 12, 22, 18, 0, tzinfo=timezone.utc)


def _host(host: str, *states: str) -> Dict[str, str]:
    """
    :param host: A host's instance ID.
    :param states: Its runners' states, slot by slot.
    :return: The runners by name.
    """
    return {
        f"{host}-{slot}-0000000{slot}": state
        for slot, state in enumerate(states, start=1)
    }


def _watch(*answers: Dict[str, str]) -> ListeningWatch:
    """
    :param answers: GitHub's answers, 10 seconds apart.
    :return: A watch that got them.
    """
    watch = ListeningWatch(mock.Mock(), slots=3)
    watch._answers = [
        ListeningAnswer(10.0 * number, runners)
        for number, runners in enumerate(answers)
    ]
    return watch


def test_a_listening_runner_in_every_answer() -> None:
    """The replacement as it should be: the old host's slots listen, then the new one's."""
    watch = _watch(
        _host(OLD, "busy", "idle", "idle"),
        {**_host(OLD, "busy", "idle", "idle"), **_host(NEW, "idle", "idle", "idle")},
        {JOB: "busy", **_host(NEW, "idle", "idle", "idle")},
    )
    watch.assert_always_listening(JOB)
    watch.assert_registered(set(_host(OLD, "", "", "")), until=10.0)
    assert watch.longest_gap == 10.0


@pytest.mark.parametrize(
    "gap",
    [
        # Nothing at all.
        {},
        # Only the test's own job.
        {JOB: "busy"},
        # The other slots' runners are offline.
        _host(OLD, "busy", "offline", "offline"),
        # Two of three slots have jobs, and the third has no runner.
        _host(OLD, "busy", "busy"),
    ],
)
def test_an_answer_without_a_listening_runner(gap: Dict[str, str]) -> None:
    """One such answer fails the test."""
    idle = _host(OLD, "idle", "idle", "idle")
    with pytest.raises(AssertionError, match="No runner of the pool listened"):
        _watch(idle, gap, idle).assert_always_listening(JOB)


def test_other_repositories_jobs_may_fill_a_host() -> None:
    """A host with a job in every slot did listen: the jobs came from somewhere (SEC-100)."""
    _watch(
        _host(OLD, "busy", "idle", "idle"), _host(OLD, "busy", "busy", "busy")
    ).assert_always_listening(JOB)


def test_one_answer_proves_nothing() -> None:
    """A watch that hardly asked fails."""
    with pytest.raises(AssertionError, match="gave 1 answers"):
        _watch(_host(OLD, "idle", "idle", "idle")).assert_always_listening(JOB)


def test_a_runner_taken_for_a_leftover() -> None:
    """An idle runner that goes away while its host is in service was removed by someone else."""
    watch = _watch(_host(OLD, "busy", "idle", "idle"), _host(OLD, "busy", "idle"))
    with pytest.raises(AssertionError, match=f"{OLD}-3-00000003 was gone"):
        watch.assert_registered(set(_host(OLD, "", "", "")), until=10.0)


def test_a_runner_that_took_a_job_may_go() -> None:
    """A runner is for one job."""
    _watch(
        _host(OLD, "busy", "idle", "busy"), _host(OLD, "busy", "idle")
    ).assert_registered(set(_host(OLD, "", "", "")), until=10.0)


def test_a_failed_request_is_no_answer() -> None:
    """GitHub fails once: the watch asks again, and counts only the answer."""
    runners = mock.Mock()
    runners.snapshot.side_effect = [RequestsConnectionError(), []]
    watch = ListeningWatch(runners, slots=3)
    assert [watch._ask(), watch._ask()] == [False, True]
    assert len(watch.answers) == 1


def test_an_unexpected_error_reaches_the_test() -> None:
    """An error in the watch's thread isn't lost: stop raises it."""
    runners = mock.Mock()
    runners.snapshot.side_effect = ValueError("no runners key")
    watch = ListeningWatch(runners, slots=3)
    with mock.patch("threading.excepthook"):
        watch.start()
        with pytest.raises(ValueError, match="no runners key"):
            watch.stop()


def _drain(*heartbeats: float) -> List[Tuple[datetime, str]]:
    """
    :param heartbeats: The minutes, from the termination on, at which the drain recorded one.
    :return: The drain's journal.
    """
    return [
        (START, RunnerdHost.DRAINING),
        (START, "stopping runnerd: idle runners go, busy ones finish their job"),
    ] + [
        (
            START + timedelta(minutes=minutes),
            f"{RunnerdHost.HEARTBEAT} drain",
        )
        for minutes in heartbeats
    ]


@pytest.fixture()
def host() -> RunnerdHost:
    """
    :return: A host that nothing calls.
    """
    return RunnerdHost(mock.Mock(), "us-west-2", OLD)


def test_heartbeats_at_once_and_every_five_minutes(host: RunnerdHost) -> None:
    """The drain as it should be. A poll takes a little longer than its sleep."""
    host.assert_drained_by_heartbeats(_drain(0.1, 5.3, 10.5))


@pytest.mark.parametrize(
    "journal, error",
    [
        ([], "never saw the termination"),
        ([(START, RunnerdHost.DRAINING)], "didn't stop runnerd"),
        (_drain(0.1), "Fewer than two heartbeats"),
        (_drain(2, 7), "wasn't at once"),
        (_drain(0.1, 12), "apart"),
    ],
)
def test_a_drain_that_isnt_one(
    host: RunnerdHost, journal: List[Tuple[datetime, str]], error: str
) -> None:
    """What the journal of a failed drain looks like."""
    with pytest.raises(AssertionError, match=error):
        host.assert_drained_by_heartbeats(journal)


def test_diagnostics_have_no_secret(host: RunnerdHost) -> None:
    """A failure's message carries logs, and never a token that is in one."""
    log = "token ghs_0123456789abcdefABCDEF jwt eyJhbGciOi.eyJpc3MiOi.c2lnbmF0 key ASIAABCDEFGHIJKLMNOP end"
    with mock.patch.object(
        host._instance, "execute_command", return_value=(0, log, "")
    ):
        text = host.diagnostics
    assert text.endswith(
        "token [redacted] jwt [redacted] key [redacted] end"
    ), text.replace(log, "")
