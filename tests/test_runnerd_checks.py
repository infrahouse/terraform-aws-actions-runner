"""
The runnerd test's own judgement, without AWS or GitHub (SEC-95, slice 2): what its watch of the listening runners and
its reading of the drain's journal let through, and what they refuse.
"""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Dict, Iterator, List, Tuple
from unittest import mock

import boto3
import pytest
from botocore.awsrequest import AWSRequest, AWSResponse
from botocore.stub import Stubber
from requests.exceptions import ConnectionError as RequestsConnectionError

from tests.conftest import _simulate, assert_lambda_roles_sign_only
from tests.registration_delivery import PoolRegistrationChecks
from tests.runnerd_checks import RunnerdPoolChecks
from tests.runnerd_host import RunnerdHost
from tests.runnerd_job import ListeningAnswer, ListeningWatch

OLD, NEW = "i-0aaaaaaaaaaaaaaaa", "i-0bbbbbbbbbbbbbbbb"
JOB = f"{OLD}-1-00000001"
START = datetime(2026, 12, 22, 18, 0, tzinfo=timezone.utc)
REGION = "us-east-1"
ROLE = "arn:aws:iam::123456789012:role/test"


class ThrottlingIAM:
    """
    An IAM that throttles the first policy simulations it gets, then denies everything.

    :param throttles: How many calls it throttles.
    """

    THROTTLED = (
        400,
        "<ErrorResponse><Error><Code>Throttling</Code><Message>Rate exceeded</Message></Error></ErrorResponse>",
    )
    DENIED = (
        200,
        "<SimulatePrincipalPolicyResponse><SimulatePrincipalPolicyResult><EvaluationResults><member>"
        "<EvalDecision>implicitDeny</EvalDecision></member></EvaluationResults>"
        "</SimulatePrincipalPolicyResult></SimulatePrincipalPolicyResponse>",
    )

    def __init__(self, throttles: int):
        self._throttles = throttles
        self.calls = 0

    @property
    def session(self) -> boto3.Session:
        """
        :return: A session whose clients send their policy simulations here.
        """
        session = boto3.Session("access-key", "secret-key", region_name=REGION)
        session.events.register("before-send.iam.SimulatePrincipalPolicy", self._answer)
        return session

    def _answer(self, request: AWSRequest, **_: object) -> AWSResponse:
        """
        :param request: The request a client was about to send.
        :return: The answer to it.
        """
        self.calls += 1
        status, body = self.THROTTLED if self.calls <= self._throttles else self.DENIED
        raw = mock.Mock(stream=lambda: iter([body.encode()]))
        return AWSResponse(request.url, status, {}, raw)


class Watched:
    """What a watch of the listening runners got from GitHub, as a test says it."""

    @staticmethod
    def host(host: str, *states: str) -> Dict[str, str]:
        """
        :param host: A host's instance ID.
        :param states: Its runners' states, slot by slot.
        :return: The runners by name.
        """
        return {
            f"{host}-{slot}-0000000{slot}": state
            for slot, state in enumerate(states, start=1)
        }

    @staticmethod
    def watch(*answers: Dict[str, str], apart: float = 10.0) -> ListeningWatch:
        """
        :param answers: GitHub's answers.
        :param apart: The seconds between two of them.
        :return: A watch that got them.
        """
        watch = ListeningWatch(mock.Mock(), slots=3)
        watch._answers = [
            ListeningAnswer(apart * number, runners)
            for number, runners in enumerate(answers)
        ]
        return watch


def test_a_listening_runner_in_every_answer() -> None:
    """The replacement as it should be: the old host's slots listen, then the new one's."""
    watch = Watched.watch(
        Watched.host(OLD, "busy", "idle", "idle"),
        {
            **Watched.host(OLD, "busy", "idle", "idle"),
            **Watched.host(NEW, "idle", "idle", "idle"),
        },
        {JOB: "busy", **Watched.host(NEW, "idle", "idle", "idle")},
    )
    watch.assert_always_listening(JOB)
    watch.assert_registered(set(Watched.host(OLD, "", "", "")), until=10.0)
    assert watch.longest_gap == 10.0


@pytest.mark.parametrize(
    "gap",
    [
        # Nothing at all.
        {},
        # Only the test's own job.
        {JOB: "busy"},
        # The other slots' runners are offline.
        Watched.host(OLD, "busy", "offline", "offline"),
        # Two of three slots have jobs, and the third has no runner.
        Watched.host(OLD, "busy", "busy"),
    ],
)
def test_an_answer_without_a_listening_runner(gap: Dict[str, str]) -> None:
    """One such answer fails the test."""
    idle = Watched.host(OLD, "idle", "idle", "idle")
    with pytest.raises(AssertionError, match="No runner of the pool listened"):
        Watched.watch(idle, gap, idle).assert_always_listening(JOB)


def test_other_repositories_jobs_may_fill_a_host() -> None:
    """A host with a job in every slot did listen: the jobs came from somewhere (SEC-100)."""
    Watched.watch(
        Watched.host(OLD, "busy", "idle", "idle"),
        Watched.host(OLD, "busy", "busy", "busy"),
    ).assert_always_listening(JOB)


def test_answers_more_than_15_seconds_apart() -> None:
    """A watch that didn't hear from GitHub for longer can't say that a runner listened then: the test fails."""
    idle = Watched.host(OLD, "idle", "idle", "idle")
    Watched.watch(idle, idle, idle, apart=15.0).assert_always_listening(JOB)
    with pytest.raises(AssertionError, match="15.1 s apart, more than 15 s"):
        Watched.watch(idle, idle, idle, apart=15.1).assert_always_listening(JOB)


def test_one_timed_out_request_fits_between_two_answers() -> None:
    """infrahouse-core waits 10 seconds for GitHub before it asks again: one such wait must not fail the test."""
    assert ListeningWatch.INTERVAL + 10 < ListeningWatch.LONGEST_GAP


def test_the_first_answer_is_waited_for() -> None:
    """What the watch watches begins only after GitHub has answered once."""
    runners = mock.Mock()
    runners.snapshot.return_value = []
    watch = ListeningWatch(runners, slots=3)
    watch.start()
    try:
        watch.wait_for_first_answer()
        assert len(watch.answers) >= 1
    finally:
        watch.stop()


def test_no_first_answer() -> None:
    """GitHub never answers: the wait for the first answer ends, and fails the test."""
    runners = mock.Mock()
    runners.snapshot.side_effect = RequestsConnectionError()
    watch = ListeningWatch(runners, slots=3)
    with mock.patch.object(ListeningWatch, "FIRST_ANSWER_TIMEOUT", 0.2):
        watch.start()
        try:
            with pytest.raises(AssertionError, match="gave no answer in 0.2 s"):
                watch.wait_for_first_answer()
        finally:
            watch.stop()


def test_one_answer_proves_nothing() -> None:
    """A watch that hardly asked fails."""
    with pytest.raises(AssertionError, match="gave 1 answers"):
        Watched.watch(
            Watched.host(OLD, "idle", "idle", "idle")
        ).assert_always_listening(JOB)


def test_a_runner_taken_for_a_leftover() -> None:
    """An idle runner that goes away while its host is in service was removed by someone else."""
    watch = Watched.watch(
        Watched.host(OLD, "busy", "idle", "idle"), Watched.host(OLD, "busy", "idle")
    )
    with pytest.raises(AssertionError, match=f"{OLD}-3-00000003 was gone"):
        watch.assert_registered(set(Watched.host(OLD, "", "", "")), until=10.0)


def test_a_runner_that_took_a_job_may_go() -> None:
    """A runner is for one job."""
    Watched.watch(
        Watched.host(OLD, "busy", "idle", "busy"), Watched.host(OLD, "busy", "idle")
    ).assert_registered(set(Watched.host(OLD, "", "", "")), until=10.0)


def test_a_failed_request_is_no_answer() -> None:
    """GitHub fails once: the watch asks again, and counts only the answer."""
    runners = mock.Mock()
    runners.snapshot.side_effect = [RequestsConnectionError(), []]
    watch = ListeningWatch(runners, slots=3)
    assert [watch._ask(), watch._ask()] == [False, True]
    assert len(watch.answers) == 1


def test_an_unexpected_error_reaches_the_test() -> None:
    """An error in the watch's thread isn't lost: the wait for the first answer raises it, and so does stop."""
    runners = mock.Mock()
    runners.snapshot.side_effect = ValueError("no runners key")
    watch = ListeningWatch(runners, slots=3)
    with mock.patch("threading.excepthook"):
        watch.start()
        with pytest.raises(ValueError, match="no runners key"):
            watch.wait_for_first_answer()
        with pytest.raises(ValueError, match="no runners key"):
            watch.stop()


class DrainJournal:
    """The journal of a host's drain, as a test says it."""

    @staticmethod
    def of(*heartbeats: float) -> List[Tuple[datetime, str]]:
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
    host.assert_drained_by_heartbeats(DrainJournal.of(0.1, 5.3, 10.5))


@pytest.mark.parametrize(
    "journal, error",
    [
        ([], "never saw the termination"),
        ([(START, RunnerdHost.DRAINING)], "didn't stop runnerd"),
        (DrainJournal.of(0.1), "Fewer than two heartbeats"),
        (DrainJournal.of(2, 7), "wasn't at once"),
        (DrainJournal.of(0.1, 12), "apart"),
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


class RoleChecks:
    """One policy simulation of each of the tests' role checks, through the client that the check makes."""

    @staticmethod
    def host_role(session: boto3.Session) -> None:
        """
        The check of a runnerd host's role.

        :param session: The session the check gets.
        """
        checks = RunnerdPoolChecks(session, REGION, "group")
        assert _simulate(checks._iam, ROLE, "s3:GetObject", "*") == "implicitDeny"

    @staticmethod
    def instance_role(session: boto3.Session) -> None:
        """
        The check of a mode-off pool's instance role.

        :param session: The session the check gets.
        """
        PoolRegistrationChecks(
            session, REGION, "group", "prefix", mock.Mock()
        )._assert_decisions(ROLE, [("s3:GetObject", "*", "implicitDeny")])

    @staticmethod
    def lambda_roles(session: boto3.Session) -> None:
        """
        The kms pool's check of its Lambdas' roles: its first simulation expects ``allowed``.

        :param session: The session the check gets.
        """
        with pytest.raises(AssertionError, match="is implicitDeny, expected allowed"):
            assert_lambda_roles_sign_only(
                session,
                {"registration": ROLE},
                f"arn:aws:kms:{REGION}:1:key/k",
                "arn:pem",
            )


@pytest.mark.parametrize(
    "simulate",
    [RoleChecks.lambda_roles, RoleChecks.instance_role, RoleChecks.host_role],
)
def test_a_throttled_simulation_is_tried_again(simulate) -> None:
    """
    IAM takes only a few simulations a second, and each role check sends a burst of them: they outlast its throttling.
    """
    iam = ThrottlingIAM(throttles=3)
    with mock.patch("botocore.endpoint.time.sleep"):
        simulate(iam.session)
    assert iam.calls == 4


class SpotGroup:
    """
    A group whose scaling activities and instances are what a test gives it: AWS as the Spot check reads it.

    :param activities: The description of each of the group's scaling activities.
    :param instances: Each instance EC2 still knows, by ID: its reason code and its words for when it ended.
    """

    def __init__(self, activities: List[str], instances: Dict[str, Tuple[str, str]]):
        self._activities = activities
        self._instances = instances

    @contextmanager
    def checks(self) -> Iterator[RunnerdPoolChecks]:
        """
        :return: The group's checks. They may ask for the activities once, and for the instances once if the test
            gave any: every other call fails, and so does a call that wasn't made.
        """
        checks = RunnerdPoolChecks(
            boto3.Session("access-key", "secret-key", region_name=REGION),
            REGION,
            "group",
        )
        with Stubber(checks._autoscaling) as autoscaling, Stubber(checks._ec2) as ec2:
            autoscaling.add_response(
                "describe_scaling_activities",
                {
                    "Activities": [
                        {
                            "ActivityId": str(number),
                            "AutoScalingGroupName": "group",
                            "Cause": "A cause.",
                            "Description": description,
                            "StartTime": START,
                            "StatusCode": "Successful",
                        }
                        for number, description in enumerate(self._activities)
                    ]
                },
                {"AutoScalingGroupName": "group"},
            )
            if self._instances:
                ec2.add_response(
                    "describe_instances",
                    {
                        "Reservations": [
                            {
                                "Instances": [
                                    {
                                        "InstanceId": instance_id,
                                        "InstanceType": "m7i.xlarge",
                                        "Placement": {"AvailabilityZone": f"{REGION}a"},
                                        "StateReason": {"Code": code, "Message": code},
                                        "StateTransitionReason": ended,
                                    }
                                ]
                            }
                            for instance_id, (code, ended) in self._instances.items()
                        ]
                    },
                    {
                        "Filters": [
                            {
                                "Name": "instance-id",
                                "Values": sorted(self._instances),
                            }
                        ]
                    },
                )
            yield checks
            autoscaling.assert_no_pending_responses()
            ec2.assert_no_pending_responses()


def test_spot_took_a_host_back() -> None:
    """
    EC2 ended the new host for its Spot capacity, and the group the old one: the sentence names the new one, and when.
    """
    group = SpotGroup(
        [
            f"Terminating EC2 instance: {NEW}",
            f"Terminating EC2 instance: {OLD}",
            f"Launching a new EC2 instance: {NEW}",
            f"Launching a new EC2 instance: {OLD}",
        ],
        {
            OLD: (
                "Client.UserInitiatedShutdown",
                "User initiated (2026-12-23 20:14:45 GMT)",
            ),
            NEW: (
                "Server.SpotInstanceTermination",
                "Service initiated (2026-12-23 20:04:29 GMT)",
            ),
        },
    )
    with group.checks() as checks:
        reclaim = checks.spot_reclaim()
    assert reclaim is not None
    assert (
        f"{NEW} (m7i.xlarge in {REGION}a): Service initiated (2026-12-23 20:04:29 GMT)"
        in reclaim
    )
    assert OLD not in reclaim
    assert "doesn't fall back to On-Demand" in reclaim


def test_spot_took_no_host_back() -> None:
    """A host that the group ended is no host that Spot took back."""
    group = SpotGroup(
        [
            f"Terminating EC2 instance: {OLD}",
            f"Launching a new EC2 instance: {OLD}",
        ],
        {
            OLD: (
                "Client.UserInitiatedShutdown",
                "User initiated (2026-12-23 20:14:45 GMT)",
            )
        },
    )
    with group.checks() as checks:
        assert checks.spot_reclaim() is None


def test_a_group_that_launched_no_host_lost_none() -> None:
    """With no host in the group's activities, EC2 isn't asked."""
    with SpotGroup([], {}).checks() as checks:
        assert checks.spot_reclaim() is None
