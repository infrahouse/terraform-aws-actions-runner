"""
The runnerd test's own judgement, without AWS or GitHub (SEC-95, slices 2 to 5): what its watch of the listening
runners, its reading of a host's start and of the drain's journal, its checks of the slot image bucket, of the slots, of
the job's log and of the hosts' log group let through, and what they refuse. And that examples/runnerd needs no more
than its README says.
"""

import json
import shlex
import shutil
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Set, Tuple
from unittest import mock

import boto3
import hcl2
import pytest
import yaml
from botocore.awsrequest import AWSRequest, AWSResponse
from botocore.exceptions import ClientError, ReadTimeoutError
from botocore.stub import Stubber
from requests import HTTPError, Response
from requests.exceptions import ConnectionError as RequestsConnectionError

from tests.conftest import _simulate, assert_lambda_roles_sign_only
from tests.registration_delivery import PoolRegistrationChecks
from tests.runnerd_bucket import SlotImageBucket
from tests.runnerd_checks import RunnerdPoolChecks
from tests.runnerd_host import RunnerdHost
from tests.runnerd_job import ListeningAnswer, ListeningWatch, SlotJob
from tests.runnerd_logs import HostLogGroup
from tests.runnerd_slot_checks import CheckFailed
from tests.runnerd_start import HostStart

OLD, NEW = "i-0aaaaaaaaaaaaaaaa", "i-0bbbbbbbbbbbbbbbb"
JOB = f"{OLD}-1-00000001"
START = datetime(2026, 12, 22, 18, 0, tzinfo=timezone.utc)
REGION = "us-east-1"
ROLE = "arn:aws:iam::123456789012:role/test"


class LiveFixture:
    """
    The root module that test_runnerd_mode applies.
    """

    DIRECTORY = Path(__file__).resolve().parent.parent / "test_data" / "runnerd"
    MODULE = "actions-runner"

    @classmethod
    def arguments(cls, directory: Path) -> Dict[str, Any]:
        """
        :param directory: A root module's directory.
        :return: What it passes to this repository's module, by the arguments' names, from all its files: Terraform
            reads an override file too.
        :raises AssertionError: If it doesn't call the module.
        """
        calls = [
            call[cls.MODULE]
            for path in sorted(directory.glob("*.tf"))
            for call in hcl2.loads(path.read_text(encoding="utf-8")).get("module", [])
            if cls.MODULE in call
        ]
        assert calls, f"No module {cls.MODULE} in {directory}"
        return {name: value for call in calls for name, value in call.items()}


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


class AlarmHistory:
    """
    The alarm on hosts below a group's size, as CloudWatch would report it to the pool's checks.

    :param states: Each state the alarm went to, in order. It is in the last one, or in ``INSUFFICIENT_DATA``.
    """

    ALARM = "RunnerdHostsBelowSize-group"

    def __init__(self, *states: str) -> None:
        self._states = states

    def check(self) -> None:
        """
        Run the pool's check of the alarm.

        :raises AssertionError: As the check does.
        """
        checks = RunnerdPoolChecks(
            boto3.Session("access-key", "secret-key", region_name=REGION),
            REGION,
            "group",
        )
        with Stubber(checks._cloudwatch) as cloudwatch:
            cloudwatch.add_response(
                "describe_alarm_history",
                {
                    "AlarmHistoryItems": [
                        {
                            "AlarmName": self.ALARM,
                            "Timestamp": START + timedelta(minutes=minute),
                            "HistoryItemType": "StateUpdate",
                            "HistorySummary": f"Alarm updated to {state}",
                            "HistoryData": json.dumps(
                                {"newState": {"stateValue": state}}
                            ),
                        }
                        for minute, state in enumerate(self._states)
                    ]
                },
                {"AlarmName": self.ALARM, "HistoryItemType": "StateUpdate"},
            )
            cloudwatch.add_response(
                "describe_alarms",
                {
                    "MetricAlarms": [
                        {
                            "AlarmName": self.ALARM,
                            "StateValue": (self._states or ["INSUFFICIENT_DATA"])[-1],
                        }
                    ]
                },
                {"AlarmNames": [self.ALARM], "AlarmTypes": ["MetricAlarm"]},
            )
            checks.assert_hosts_below_size_never_fired()


def test_an_alarm_that_never_fired() -> None:
    """The first datapoint takes the new alarm to OK, and it stays there."""
    AlarmHistory("OK").check()


@pytest.mark.parametrize(
    "states, error",
    [
        # What the alarm did on a new group while it counted missing data as breaching: it fired, and recovered.
        (("ALARM", "OK"), "fired"),
        (("OK", "ALARM"), "fired"),
        # CloudWatch never evaluated it.
        ((), "is INSUFFICIENT_DATA, not OK"),
    ],
    ids=["fired-at-the-start", "fired-later", "never-evaluated"],
)
def test_an_alarm_that_fired_or_said_nothing(
    states: Tuple[str, ...], error: str
) -> None:
    """
    An alarm that is OK now and fired before fails the check, and so does one without a state.

    :param states: Each state the alarm went to, in order.
    :param error: What the check says.
    """
    with pytest.raises(AssertionError, match=error):
        AlarmHistory(*states).check()


class PolicyS3:
    """
    An S3 with one bucket, in memory, as the slot image bucket's checks call it. It keeps the conditions of a write and
    of a delete, as S3 does, and enforces the statements of the bucket's policy that it is told to.

    :param enforced: The policy's statements that it enforces, of ``STATEMENTS``.
    :param rules: The bucket's lifecycle rules, as ``GetBucketLifecycleConfiguration`` reports them.
    :param failures: What each of these requests of a multipart upload raises, by the client's method, whatever is
        asked of it.
    """

    IMAGES_WRITTEN_ONCE = "images are written once"
    LOCKS_WRITTEN_ON_A_CONDITION = "locks are written on a condition"
    LOCKS_DELETED_ON_A_CONDITION = "locks are deleted on a condition"
    STATEMENTS = (
        IMAGES_WRITTEN_ONCE,
        LOCKS_WRITTEN_ON_A_CONDITION,
        LOCKS_DELETED_ON_A_CONDITION,
    )
    #: The module's lifecycle rules, as S3 reports them.
    RULES = (
        {
            "ID": "slot-images",
            "Status": "Enabled",
            "Filter": {"Prefix": "images/"},
            "Expiration": {"Days": 7},
        },
        {
            "ID": "locks",
            "Status": "Enabled",
            "Filter": {"Prefix": "locks/"},
            "Expiration": {"Days": 1},
        },
        {
            "ID": "unfinished-uploads",
            "Status": "Enabled",
            "Filter": {"Prefix": ""},
            "AbortIncompleteMultipartUpload": {"DaysAfterInitiation": 1},
        },
    )

    def __init__(
        self,
        enforced: Iterable[str] = STATEMENTS,
        rules: Iterable[Dict] = RULES,
        failures: Optional[Dict[str, Exception]] = None,
    ) -> None:
        self._enforced = set(enforced)
        self._failures = failures or {}
        self._rules = [dict(rule) for rule in rules]
        self._etags: Dict[str, str] = {}
        self._uploads: Dict[str, str] = {}
        self._writes = 0

    # --- Public properties ---

    @property
    def keys(self) -> List[str]:
        """
        :return: The bucket's objects.
        """
        return sorted(self._etags)

    @property
    def open_uploads(self) -> List[str]:
        """
        :return: The keys of the multipart uploads that were neither completed nor aborted.
        """
        return sorted(self._uploads.values())

    # --- Public methods: the S3 client's ---

    def abort_multipart_upload(self, Bucket: str, Key: str, UploadId: str) -> Dict:
        """
        :param Bucket: The bucket.
        :param Key: The upload's object.
        :param UploadId: The upload.
        :return: S3's answer.
        :raises ClientError: If there is no such upload, or as ``failures`` has it.
        """
        self._fail("abort_multipart_upload")
        if UploadId not in self._uploads:
            raise self.error("AbortMultipartUpload", "NoSuchUpload")
        del self._uploads[UploadId]
        return {}

    def complete_multipart_upload(
        self,
        Bucket: str,
        Key: str,
        UploadId: str,
        MultipartUpload: Dict,
        IfNoneMatch: Optional[str] = None,
    ) -> Dict:
        """
        :param Bucket: The bucket.
        :param Key: The upload's object.
        :param UploadId: The upload.
        :param MultipartUpload: Its parts.
        :param IfNoneMatch: The request's ``If-None-Match``.
        :return: S3's answer, with the object's ETag.
        :raises ClientError: If the policy or the condition refuses the object, or as ``failures`` has it.
        """
        self._fail("complete_multipart_upload")
        assert self._uploads[UploadId] == Key and MultipartUpload["Parts"]
        etag = self._write("CompleteMultipartUpload", Key, IfNoneMatch, None)
        del self._uploads[UploadId]
        return {"ETag": etag}

    def copy_object(self, Bucket: str, Key: str, CopySource: Dict) -> Dict:
        """
        :param Bucket: The bucket.
        :param Key: The object to write.
        :param CopySource: The object to copy.
        :return: S3's answer, with the new object's ETag.
        :raises ClientError: If the policy refuses the object.
        """
        assert CopySource["Key"] in self._etags
        return {
            "CopyObjectResult": {"ETag": self._write("CopyObject", Key, None, None)}
        }

    def create_multipart_upload(self, Bucket: str, Key: str) -> Dict:
        """
        :param Bucket: The bucket.
        :param Key: The object the upload is for. There is none yet: the policy is for the requests that make one.
        :return: S3's answer, with the upload's ID.
        :raises ClientError: As ``failures`` has it.
        """
        self._fail("create_multipart_upload")
        upload_id = f"upload-{len(self._uploads) + self._writes}"
        self._uploads[upload_id] = Key
        return {"UploadId": upload_id}

    def delete_object(
        self, Bucket: str, Key: str, IfMatch: Optional[str] = None
    ) -> Dict:
        """
        :param Bucket: The bucket.
        :param Key: The object.
        :param IfMatch: The request's ``If-Match``.
        :return: S3's answer.
        :raises ClientError: If the policy or the condition refuses the request.
        """
        if (
            Key.startswith("locks/")
            and self.LOCKS_DELETED_ON_A_CONDITION in self._enforced
            and IfMatch is None
        ):
            raise self.error("DeleteObject", "AccessDenied")
        if IfMatch is not None:
            self._match("DeleteObject", Key, IfMatch)
        self._etags.pop(Key, None)
        return {}

    def delete_objects(self, Bucket: str, Delete: Dict) -> Dict:
        """
        :param Bucket: The bucket.
        :param Delete: The objects.
        :return: S3's answer, with the error of each object it didn't delete.
        """
        errors = []
        for item in Delete["Objects"]:
            try:
                self.delete_object(Bucket, item["Key"])
            except ClientError as error:
                errors.append(
                    {"Key": item["Key"], "Code": error.response["Error"]["Code"]}
                )
        return {"Errors": errors} if errors else {}

    def get_bucket_lifecycle_configuration(self, Bucket: str) -> Dict:
        """
        :param Bucket: The bucket.
        :return: S3's answer, with the bucket's lifecycle rules.
        """
        return {"Rules": self._rules}

    def get_paginator(self, operation: str) -> mock.Mock:
        """
        :param operation: What to ask S3 in pages.
        :return: Gives S3's answers, with one of the bucket's objects each.
        """
        assert operation == "list_objects_v2", operation
        return mock.Mock(
            paginate=lambda Bucket: [{"Contents": [{"Key": key}]} for key in self.keys]
        )

    def head_object(self, Bucket: str, Key: str) -> Dict:
        """
        :param Bucket: The bucket.
        :param Key: The object.
        :return: S3's answer, with the object's ETag.
        :raises ClientError: If there is no such object.
        """
        if Key not in self._etags:
            raise self.error("HeadObject", "404")
        return {"ETag": self._etags[Key]}

    def put_object(
        self,
        Bucket: str,
        Key: str,
        Body: bytes,
        IfNoneMatch: Optional[str] = None,
        IfMatch: Optional[str] = None,
    ) -> Dict:
        """
        :param Bucket: The bucket.
        :param Key: The object.
        :param Body: Its content, which isn't kept.
        :param IfNoneMatch: The request's ``If-None-Match``.
        :param IfMatch: The request's ``If-Match``.
        :return: S3's answer, with the object's ETag.
        :raises ClientError: If the policy or the condition refuses the object.
        """
        return {"ETag": self._write("PutObject", Key, IfNoneMatch, IfMatch)}

    def upload_part(
        self, Bucket: str, Key: str, UploadId: str, PartNumber: int, Body: bytes
    ) -> Dict:
        """
        :param Bucket: The bucket.
        :param Key: The upload's object.
        :param UploadId: The upload.
        :param PartNumber: The part's number.
        :param Body: The part, which isn't kept.
        :return: S3's answer, with the part's ETag.
        :raises ClientError: As ``failures`` has it.
        """
        self._fail("upload_part")
        assert self._uploads[UploadId] == Key
        return {"ETag": f'"part-{PartNumber}"'}

    # --- Public methods: a test's ---

    @staticmethod
    def error(operation: str, code: str) -> ClientError:
        """
        :param operation: The request.
        :param code: S3's error code for it.
        :return: The error a client raises for that answer.
        """
        return ClientError({"Error": {"Code": code, "Message": code}}, operation)

    # --- Private methods ---

    def _fail(self, method: str) -> None:
        """
        :param method: The client's method that is called.
        :raises Exception: What ``failures`` has for it, if anything.
        """
        if method in self._failures:
            raise self._failures[method]

    def _match(self, operation: str, key: str, etag: str) -> None:
        """
        :param operation: A request with ``If-Match``.
        :param key: Its object.
        :param etag: The ETag it names.
        :raises ClientError: As S3 answers when the object isn't there, or is another version.
        """
        if key not in self._etags:
            raise self.error(operation, "NoSuchKey")
        if self._etags[key] != etag:
            raise self.error(operation, "PreconditionFailed")

    def _write(
        self,
        operation: str,
        key: str,
        if_none_match: Optional[str],
        if_match: Optional[str],
    ) -> str:
        """
        A request that makes an object: the policy first, then the request's own condition.

        :param operation: The request.
        :param key: Its object.
        :param if_none_match: Its ``If-None-Match``.
        :param if_match: Its ``If-Match``.
        :return: The new object's ETag, which no other write had.
        :raises ClientError: As S3 answers a write that the policy or the condition refuses.
        """
        if (
            key.startswith("images/")
            and self.IMAGES_WRITTEN_ONCE in self._enforced
            and if_none_match is None
        ):
            raise self.error(operation, "AccessDenied")
        if (
            key.startswith("locks/")
            and self.LOCKS_WRITTEN_ON_A_CONDITION in self._enforced
            and if_none_match is None
            and if_match is None
        ):
            raise self.error(operation, "AccessDenied")
        if if_none_match is not None and key in self._etags:
            raise self.error(operation, "PreconditionFailed")
        if if_match is not None:
            self._match(operation, key, if_match)
        self._writes += 1
        self._etags[key] = f'"write-{self._writes}"'
        return self._etags[key]


def test_the_buckets_policy_as_the_module_writes_it() -> None:
    """
    Every try gets the answer it should, the images stay, the lock is released, and no upload is left open. Then an
    image and a lock can be left for the destroy.
    """
    s3 = PolicyS3()
    bucket = SlotImageBucket(s3, "runnerd-slot-images-test")
    bucket.assert_policy()
    assert [key.split("/")[0] for key in s3.keys] == ["images", "images"], s3.keys
    assert not s3.open_uploads

    left = bucket.leave_an_image_and_a_lock()
    assert [key.split("/")[0] for key in left] == ["images", "locks"]
    assert set(left) <= set(s3.keys)


class FailedUploads:
    """What goes wrong with a multipart upload that has started, as a test gives it to ``PolicyS3``."""

    PART = PolicyS3.error("UploadPart", "InternalError")
    #: No answer from S3 at all, which isn't a ``ClientError``.
    NO_ANSWER = ReadTimeoutError(endpoint_url="https://s3.example.com")
    ABORT = PolicyS3.error("AbortMultipartUpload", "SlowDown")


def test_a_part_that_fails_leaves_no_upload() -> None:
    """S3 fails to take a part: the check says so, and the upload is aborted."""
    s3 = PolicyS3(failures={"upload_part": FailedUploads.PART})
    with pytest.raises(AssertionError, match="InternalError before the completion"):
        SlotImageBucket(s3, "runnerd-slot-images-test").assert_policy()
    assert not s3.open_uploads


def test_a_completion_without_an_answer_leaves_no_upload() -> None:
    """The connection fails during the completion: that error reaches the test, and the upload is aborted."""
    s3 = PolicyS3(failures={"complete_multipart_upload": FailedUploads.NO_ANSWER})
    with pytest.raises(ReadTimeoutError) as failure:
        SlotImageBucket(s3, "runnerd-slot-images-test").assert_policy()
    assert failure.value is FailedUploads.NO_ANSWER
    assert not s3.open_uploads


def test_a_failed_abort_doesnt_hide_a_failed_part() -> None:
    """The part fails, and then the abort: the check says both, the part's error first."""
    s3 = PolicyS3(
        failures={
            "upload_part": FailedUploads.PART,
            "abort_multipart_upload": FailedUploads.ABORT,
        }
    )
    with pytest.raises(
        AssertionError,
        match="InternalError before the completion, and its upload is still open: .*SlowDown",
    ):
        SlotImageBucket(s3, "runnerd-slot-images-test").assert_policy()


def test_a_failed_abort_doesnt_hide_a_completion_without_an_answer() -> None:
    """The connection fails during the completion, and then the abort: the first error is the one raised."""
    error = ReadTimeoutError(endpoint_url="https://s3.example.com")
    s3 = PolicyS3(
        failures={
            "complete_multipart_upload": error,
            "abort_multipart_upload": FailedUploads.ABORT,
        }
    )
    with pytest.raises(ReadTimeoutError) as failure:
        SlotImageBucket(s3, "runnerd-slot-images-test").assert_policy()
    assert failure.value is error
    assert any("SlowDown" in note for note in failure.value.__notes__)


def test_an_abort_that_fails_after_a_refusal() -> None:
    """The policy refuses a completion, as it should, and the abort fails: the upload that stays fails the check."""
    s3 = PolicyS3(failures={"abort_multipart_upload": FailedUploads.ABORT})
    with pytest.raises(
        AssertionError, match="AccessDenied, and its upload is still open: .*SlowDown"
    ):
        SlotImageBucket(s3, "runnerd-slot-images-test").assert_policy()


@pytest.mark.parametrize(
    "missing, gets_through",
    [
        (
            PolicyS3.IMAGES_WRITTEN_ONCE,
            [
                "a plain write of an image: ok, expected AccessDenied",
                "a write of an image with If-Match: ok, expected AccessDenied",
                "a copy to a new image: ok, expected AccessDenied",
                "completed without a condition: ok, expected AccessDenied",
            ],
        ),
        (
            PolicyS3.LOCKS_WRITTEN_ON_A_CONDITION,
            [
                "a plain write of a lock: ok, expected AccessDenied",
                "a plain overwrite of a lock: ok, expected AccessDenied",
            ],
        ),
        (
            PolicyS3.LOCKS_DELETED_ON_A_CONDITION,
            [
                "a plain delete of a lock: ok, expected AccessDenied",
                "a delete of a lock by DeleteObjects: ok, expected AccessDenied",
            ],
        ),
    ],
)
def test_a_policy_without_one_of_its_statements(
    missing: str, gets_through: List[str]
) -> None:
    """
    A bucket whose policy lacks a statement fails the check, which names each try that got through.

    :param missing: The statement it lacks.
    :param gets_through: What the check says of each such try.
    """
    s3 = PolicyS3(
        enforced=[
            statement for statement in PolicyS3.STATEMENTS if statement != missing
        ]
    )
    with pytest.raises(AssertionError) as failure:
        SlotImageBucket(s3, "runnerd-slot-images-test").assert_policy()
    for said in gets_through:
        assert said in str(failure.value), str(failure.value)


def test_a_bucket_without_a_policy() -> None:
    """With no policy at all, every refusal is missing, and the check doesn't stop at the first."""
    with pytest.raises(AssertionError) as failure:
        SlotImageBucket(
            PolicyS3(enforced=[]), "runnerd-slot-images-test"
        ).assert_policy()
    for said in (
        "a plain write of an image: ok",
        "a plain write of a lock: ok",
        "a plain delete of a lock: ok",
    ):
        assert said in str(failure.value), str(failure.value)


def test_the_buckets_lifecycle_rules() -> None:
    """The module's three rules, and no other."""
    SlotImageBucket(PolicyS3(), "runnerd-slot-images-test").assert_lifecycle()


@pytest.mark.parametrize(
    "change",
    [
        # Images that stay a month.
        {"slot-images": {"Expiration": {"Days": 30}}},
        # A rule for the whole bucket in place of the locks'.
        {"locks": {"Filter": {"Prefix": ""}}},
        {"unfinished-uploads": {"Status": "Disabled"}},
        {"unfinished-uploads": None},
        {"another": {"Filter": {"Prefix": "images/"}, "Expiration": {"Days": 1}}},
    ],
    ids=[
        "images-kept-longer",
        "locks-rule-for-everything",
        "a-rule-disabled",
        "a-rule-missing",
        "a-rule-too-many",
    ],
)
def test_other_lifecycle_rules(change: Dict[str, Optional[Dict]]) -> None:
    """
    A rule that differs, is disabled or missing, or one too many, fails the check.

    :param change: What differs from the module's rules, by the rule's ID: ``None`` for a rule that isn't there.
    """
    rules = {rule["ID"]: dict(rule) for rule in PolicyS3.RULES}
    for rule_id, changed in change.items():
        if changed is None:
            del rules[rule_id]
        else:
            rules[rule_id] = {
                "ID": rule_id,
                "Status": "Enabled",
                **rules.get(rule_id, {}),
                **changed,
            }
    with pytest.raises(AssertionError):
        SlotImageBucket(
            PolicyS3(rules=rules.values()), "runnerd-slot-images-test"
        ).assert_lifecycle()


class HostLogs:
    """
    CloudWatch Logs with a runnerd pool's log group, and a host whose AWS CLI writes to it.

    It is the client of the test's own role, which may do anything, and the host, whose role has the given grants.

    :param grants: What the host's role may do, each as an operation and the group it is for: ``own`` or ``other``.
    :param loses_lines: Whether a line that the host writes never arrives.
    :param group: What ``DescribeLogGroups`` says otherwise of the pool's group, by key: None for a key it lacks.
    :param status: What the host prints after a refused call, in place of its ``exit=`` line.
    :param keeps_groups: Whether a log group can't be deleted.
    """

    NAME = "/runnerd/actions-runner-runnerd-AbC123"
    TAGS = {"service": "actions-runner", "created_by": "somebody"}
    #: How many lines of a stream one answer has.
    PAGE = 2
    MODULE_GRANTS = frozenset({("CreateLogStream", "own"), ("PutLogEvents", "own")})

    def __init__(
        self,
        grants: Iterable[Tuple[str, str]] = MODULE_GRANTS,
        loses_lines: bool = False,
        group: Optional[Dict[str, object]] = None,
        status: str = "exit=254\n",
        keeps_groups: bool = False,
    ) -> None:
        self._status = status
        self._keeps_groups = keeps_groups
        self._grants: Set[Tuple[str, str]] = set(grants)
        self._loses_lines = loses_lines
        self._group = {
            "logGroupName": self.NAME,
            "logGroupArn": f"arn:aws:logs:{REGION}:123456789012:log-group:{self.NAME}",
            "logGroupClass": "STANDARD",
            "creationTime": int(START.timestamp() * 1000),
            "retentionInDays": 365,
            **(group or {}),
        }
        #: Each group's streams, and each stream's lines.
        self.groups: Dict[str, Dict[str, List[str]]] = {self.NAME: {}}

    # --- Public properties ---

    @property
    def instance_id(self) -> str:
        """
        :return: The host's instance ID.
        """
        return NEW

    # --- Public methods ---

    def check_bootstrap(self, *lines: str) -> int:
        """
        Run the check of what the host's agent shipped of its bootstrap's output.

        :param lines: The lines that the group must have.
        :return: How many it has.
        :raises AssertionError: As the check does.
        """
        with (
            mock.patch.object(HostLogGroup, "READ_TIMEOUT", 0),
            mock.patch("tests.runnerd_logs.sleep"),
        ):
            return HostLogGroup(self, self.NAME).assert_bootstrap_shipped(NEW, lines)

    def check_settings(self) -> None:
        """
        Run the check of the group's settings, for a pool whose Auto Scaling group is a minute younger.

        :raises AssertionError: As the check does.
        """
        HostLogGroup(self, self.NAME).assert_settings(
            365, {"service": "actions-runner"}, START + timedelta(minutes=1)
        )

    def check_writes(self) -> str:
        """
        Run the check of what the host may write.

        :return: The line the host wrote.
        :raises AssertionError: As the check does.
        """
        with (
            mock.patch.object(HostLogGroup, "READ_TIMEOUT", 0),
            mock.patch("tests.runnerd_logs.sleep"),
        ):
            return HostLogGroup(self, self.NAME).assert_written_by(self, REGION)

    def create_log_group(self, logGroupName: str) -> None:
        """
        :param logGroupName: The new group.
        """
        self.groups[logGroupName] = {}

    def create_log_stream(self, logGroupName: str, logStreamName: str) -> None:
        """
        :param logGroupName: A group.
        :param logStreamName: The new stream.
        """
        self.groups[logGroupName][logStreamName] = []

    def delete_log_group(self, logGroupName: str) -> None:
        """
        :param logGroupName: The group to delete.
        :raises ClientError: If groups can't be deleted.
        """
        if self._keeps_groups:
            raise ClientError(
                {"Error": {"Code": "ThrottlingException", "Message": "Rate exceeded"}},
                "DeleteLogGroup",
            )
        del self.groups[logGroupName]

    def describe_log_groups(self, logGroupNamePrefix: str) -> Dict:
        """
        :param logGroupNamePrefix: What the groups' names start with.
        :return: Those groups.
        """
        return {
            "logGroups": [
                {
                    key: value
                    for key, value in {**self._group, "logGroupName": name}.items()
                    if value is not None
                }
                for name in self.groups
                if name.startswith(logGroupNamePrefix)
            ]
        }

    def describe_log_streams(self, logGroupName: str) -> Dict:
        """
        :param logGroupName: A group.
        :return: Its streams.
        """
        return {
            "logStreams": [
                {"logStreamName": stream} for stream in self.groups[logGroupName]
            ]
        }

    def get_log_events(
        self,
        logGroupName: str,
        logStreamName: str,
        startFromHead: bool,
        nextToken: str = "0",
    ) -> Dict:
        """
        :param logGroupName: A group.
        :param logStreamName: One of its streams.
        :param startFromHead: Whether to start with the oldest line.
        :param nextToken: Where to go on from.
        :return: The stream's next lines, and the token for the ones after them: at the end, the same one again.
        :raises ClientError: If there is no such stream.
        """
        assert startFromHead
        if logStreamName not in self.groups[logGroupName]:
            raise ClientError(
                {"Error": {"Code": "ResourceNotFoundException", "Message": "No"}},
                "GetLogEvents",
            )
        start = int(nextToken)
        lines = self.groups[logGroupName][logStreamName][start : start + self.PAGE]
        return {
            "events": [{"message": line} for line in lines],
            "nextForwardToken": str(start + len(lines)),
        }

    def list_tags_for_resource(self, resourceArn: str) -> Dict:
        """
        :param resourceArn: The group's ARN.
        :return: Its tags.
        """
        assert resourceArn == self._group["logGroupArn"]
        return {"tags": self.TAGS}

    def output(self, command: str) -> str:
        """
        Run the AWS CLI on the host.

        :param command: The command, as the check gives it to the host.
        :return: What the host prints.
        """
        call, ending = command.split(" 2>&1; ")
        assert ending == 'echo "exit=$?"', command
        program, service, name, *arguments = shlex.split(call)
        assert (program, service) == ("aws", "logs"), command
        operation = name.title().replace("-", "")
        options = dict(
            argument.split("=", 1)
            for argument in arguments
            if argument.startswith("--log-") and "=" in argument
        )
        group, stream = options["--log-group-name"], options["--log-stream-name"]
        if (operation, "own" if group == self.NAME else "other") not in self._grants:
            return (
                f"\naws: [ERROR]: An error occurred (AccessDeniedException) when calling the {operation} operation: "
                f"not authorized\n{self._status}"
            )
        if operation == "CreateLogStream":
            self.create_log_stream(group, stream)
        elif operation == "PutLogEvents" and not self._loses_lines:
            event = arguments[arguments.index("--log-events") + 1]
            self.groups[group][stream].append(event.split(",message=")[1])
        return "exit=0\n"

    def put_retention_policy(self, logGroupName: str, retentionInDays: int) -> None:
        """
        :param logGroupName: A group.
        :param retentionInDays: How long it keeps its lines.
        """
        assert logGroupName in self.groups and retentionInDays == 1


def test_a_log_group_as_the_module_makes_it() -> None:
    """The settings pass, the host writes its line, and the test leaves no group of its own."""
    logs = HostLogs()
    logs.check_settings()
    line = logs.check_writes()
    assert NEW in line
    assert list(logs.groups) == [logs.NAME]
    assert list(logs.groups[logs.NAME].values()) == [[line]]


@pytest.mark.parametrize(
    "group",
    [
        {"retentionInDays": 30},
        # A group that keeps its events forever has no such key.
        {"retentionInDays": None},
        {"kmsKeyId": "arn:aws:kms:us-east-1:123456789012:key/k"},
        {"logGroupClass": "INFREQUENT_ACCESS"},
        {"logGroupClass": None},
        {"creationTime": int((START + timedelta(hours=1)).timestamp() * 1000)},
        {"creationTime": None},
        {"logGroupArn": None},
    ],
    ids=lambda group: "-".join(f"{key}-{value}" for key, value in group.items())[:40],
)
def test_a_log_group_with_other_settings(group: Dict[str, object]) -> None:
    """
    A setting that differs fails the check, and so does an answer without it.

    :param group: What CloudWatch Logs says otherwise.
    """
    with pytest.raises(AssertionError):
        HostLogs(group=group).check_settings()


def test_a_log_group_without_its_tags() -> None:
    """A group that lacks a tag of the module's, or has another value of it, fails the check."""
    for tags in ({}, {"service": "another"}):
        with mock.patch.object(HostLogs, "TAGS", tags):
            with pytest.raises(AssertionError, match="has the tags"):
                HostLogs().check_settings()


def test_no_log_group() -> None:
    """A group whose name only starts with the pool's isn't the pool's."""
    logs = HostLogs()
    logs.groups = {f"{logs.NAME}-another": {}}
    assert not HostLogGroup(logs, logs.NAME).exists
    with pytest.raises(AssertionError, match="There is no log group"):
        logs.check_settings()


@pytest.mark.parametrize(
    "missing", sorted(HostLogs.MODULE_GRANTS), ids=lambda grant: grant[0]
)
def test_a_host_that_may_not_write(missing: Tuple[str, str]) -> None:
    """
    A host that lacks one of the two grants fails the check.

    :param missing: The grant.
    """
    with pytest.raises(AssertionError, match="AccessDeniedException"):
        HostLogs(grants=HostLogs.MODULE_GRANTS - {missing}).check_writes()


@pytest.mark.parametrize(
    "extra",
    [("CreateLogStream", "other"), ("PutLogEvents", "other"), ("GetLogEvents", "own")],
    ids="-".join,
)
def test_a_host_that_may_do_more(extra: Tuple[str, str]) -> None:
    """
    A host that can write to another group, or read its own, fails the check, which still deletes its own group.

    :param extra: The grant that the role shouldn't have.
    """
    logs = HostLogs(grants=HostLogs.MODULE_GRANTS | {extra})
    with pytest.raises(AssertionError, match="wasn't refused"):
        logs.check_writes()
    assert list(logs.groups) == [logs.NAME]


def test_a_line_that_never_arrives() -> None:
    """A write that CloudWatch Logs accepted and doesn't give back fails the check."""
    with pytest.raises(AssertionError, match="Nothing arrived"):
        HostLogs(loses_lines=True).check_writes()


#: A bootstrap's output as the agent ships it: with Puppet's colors, on more than one page.
SHIPPED = [
    "Cloud-init v. 25.2 running 'init-local'",
    "\x1b[1;33mWarning: get the slot image: done (242 s)\x1b[0m",
    "\x1b[1;33mWarning: runnerd is started.\x1b[0m",
    "runnerd-ready: completed the launch hook ready with CONTINUE",
    "Cloud-init v. 25.2 finished",
]
#: What the test asks for of it: the first line, those that it reads of the start, and the last one.
ASKED = [
    "Cloud-init v. 25.2 running 'init-local'",
    "Warning: runnerd is started.",
    "Cloud-init v. 25.2 finished",
]


def test_a_shipped_bootstrap() -> None:
    """The group has every line the test asks for, whatever page it is on."""
    logs = HostLogs()
    logs.groups[logs.NAME] = {f"{NEW}/bootstrap/output": SHIPPED}
    assert logs.check_bootstrap(*ASKED) == len(SHIPPED)


@pytest.mark.parametrize(
    "streams, error",
    [
        ({}, "has 0 lines"),
        ({f"{OLD}/bootstrap/output": SHIPPED}, "has 0 lines"),
        ({f"{NEW}/system/syslog": SHIPPED}, "has 0 lines"),
        ({f"{NEW}/bootstrap/output": []}, "has 0 lines"),
        ({f"{NEW}/bootstrap/output": SHIPPED[1:]}, "init-local"),
        ({f"{NEW}/bootstrap/output": SHIPPED[:2] + SHIPPED[3:]}, "runnerd is started"),
        ({f"{NEW}/bootstrap/output": SHIPPED[:-1]}, "finished"),
    ],
    ids=[
        "no-stream",
        "another-host",
        "another-file",
        "empty",
        "no-first-line",
        "no-line-between",
        "no-last-line",
    ],
)
def test_a_bootstrap_that_isnt_shipped(
    streams: Dict[str, List[str]], error: str
) -> None:
    """
    A line that the group lacks fails the check, which names it.

    :param streams: What the group has.
    :param error: What the check says.
    """
    logs = HostLogs()
    logs.groups[logs.NAME] = streams
    with pytest.raises(AssertionError, match=error):
        logs.check_bootstrap(*ASKED)


def test_a_log_group_that_cant_be_read() -> None:
    """Only a missing stream is one that the agent may still make: any other error ends the test at once."""
    refused = ClientError(
        {"Error": {"Code": "AccessDeniedException", "Message": "No"}}, "GetLogEvents"
    )
    logs = HostLogs()
    with (
        mock.patch.object(logs, "get_log_events", side_effect=refused),
        pytest.raises(ClientError, match="AccessDeniedException"),
    ):
        logs.check_bootstrap(*ASKED)


def test_the_lines_of_a_bootstrap(host: RunnerdHost) -> None:
    """What the group is asked for: the log's first line, those of the start, and its last one, without colors."""
    start = StartLog.of(StartLog.BUILT, 242)
    with mock.patch.object(
        RunnerdHost, "output", return_value=f"{SHIPPED[0]}\n{SHIPPED[-1]}\n"
    ):
        lines = host.bootstrap_lines(start)
    assert (lines[0], lines[-1]) == (SHIPPED[0], SHIPPED[-1])
    assert lines[1:-1] == start.lines
    assert any(line.endswith(": runnerd is started.") for line in lines)
    assert "\x1b" not in "".join(lines)


class LogGroupPages:
    """
    CloudWatch Logs that gives the pages of ``DescribeLogGroups`` a test says.

    :param pages: The answers, in order. Each but the first is for the ``nextToken`` of the one before.
    """

    def __init__(self, *pages: Dict) -> None:
        self._pages = list(pages)
        self._token: Optional[str] = None

    @property
    def group_exists(self) -> bool:
        """
        :return: What the check says of the pool's group.
        :raises AssertionError: As the check does.
        """
        return HostLogGroup(self, HostLogs.NAME).exists

    def describe_log_groups(
        self, logGroupNamePrefix: str, nextToken: Optional[str] = None
    ) -> Dict:
        """
        :param logGroupNamePrefix: What the groups' names start with.
        :param nextToken: The page to give.
        :return: The next page.
        """
        assert logGroupNamePrefix == HostLogs.NAME and nextToken == self._token
        page = self._pages.pop(0)
        self._token = page.get("nextToken")
        return page


@pytest.mark.parametrize(
    "answer",
    [
        {},
        {"logGroups": None},
        {"logGroups": {}},
        {"logGroups": [None]},
        {"logGroups": [{}]},
        {"logGroups": [{"logGroupName": None}]},
        {"logGroups": [{"logGroupName": ""}]},
        {"logGroups": [], "nextToken": None},
        {"logGroups": [{"logGroupName": HostLogs.NAME}] * 2},
    ],
    ids=json.dumps,
)
def test_an_answer_that_proves_no_absence(answer: Dict) -> None:
    """
    A malformed answer isn't the absence of the group, which the destroy must prove.

    :param answer: What ``DescribeLogGroups`` answers.
    """
    with pytest.raises(AssertionError):
        _ = LogGroupPages(answer).group_exists


def test_a_log_group_on_another_page() -> None:
    """The whole answer counts, not its first page."""
    another = {"logGroups": [{"logGroupName": f"{HostLogs.NAME}-another"}]}
    first = {**another, "nextToken": "2"}
    assert LogGroupPages(
        first, {"logGroups": [{"logGroupName": HostLogs.NAME}]}
    ).group_exists
    assert not LogGroupPages(first, another).group_exists


@pytest.mark.parametrize(
    "group",
    [
        {"creationTime": False},
        {"creationTime": 0},
        {"creationTime": "1"},
        {"retentionInDays": 365.0},
        {"retentionInDays": "365"},
        {"logGroupArn": ["arn"]},
    ],
    ids=str,
)
def test_a_log_group_with_settings_of_another_type(group: Dict[str, object]) -> None:
    """
    A setting that isn't of its type is no evidence.

    :param group: What CloudWatch Logs says otherwise.
    """
    with pytest.raises(AssertionError):
        HostLogs(group=group).check_settings()


@pytest.mark.parametrize(
    "status",
    ["", "exit=", "exit=unknown", "exit=0", "exit=2540", "exit=-1", "exit=254 or so"],
    ids=lambda status: status or "none",
)
def test_a_refusal_without_its_exit_code(status: str) -> None:
    """
    AccessDenied in the output is a refusal only with a whole last line that says that the call failed.

    :param status: The last line.
    """
    logs = HostLogs(status=status)
    with pytest.raises(AssertionError, match="wasn't refused"):
        logs.check_writes()


def test_a_test_group_that_stays() -> None:
    """A group of the test's own that can't be deleted fails the check, which names it."""
    logs = HostLogs(keeps_groups=True)
    with pytest.raises(AssertionError, match=f"{logs.NAME}-another-.* is left"):
        logs.check_writes()


def test_a_test_group_that_stays_after_a_failure() -> None:
    """If a check has failed already, that is the failure, with a note of the group that is left."""
    logs = HostLogs(
        grants=HostLogs.MODULE_GRANTS | {("PutLogEvents", "other")}, keeps_groups=True
    )
    with pytest.raises(AssertionError, match="wasn't refused") as failure:
        logs.check_writes()
    (note,) = failure.value.__notes__
    assert f"{logs.NAME}-another-" in note and "is left" in note, note


class HostPolicy:
    """The policy document of a runnerd host's role, as IAM gives it, and the check of it."""

    ACCOUNT = "123456789012"
    KEY = f"arn:aws:kms:{REGION}:{ACCOUNT}:key/k"
    WRITE_HOST_LOGS = {
        "Sid": "WriteHostLogs",
        "Effect": "Allow",
        "Action": ["logs:PutLogEvents", "logs:CreateLogStream"],
        "Resource": f"arn:aws:logs:{REGION}:{ACCOUNT}:log-group:{HostLogs.NAME}:log-stream:*",
    }
    OTHERS = [
        {
            "Sid": "SignGitHubAppJWT",
            "Effect": "Allow",
            "Action": "kms:Sign",
            "Resource": KEY,
            "Condition": {
                "StringEquals": {"kms:SigningAlgorithm": "RSASSA_PKCS1_V1_5_SHA_256"}
            },
        },
        {
            "Sid": "OwnGroupLifecycleActions",
            "Effect": "Allow",
            "Action": [
                "autoscaling:RecordLifecycleActionHeartbeat",
                "autoscaling:CompleteLifecycleAction",
            ],
            "Resource": f"arn:aws:autoscaling:{REGION}:{ACCOUNT}:autoScalingGroup:*:autoScalingGroupName/group",
        },
        {
            "Sid": "ListSlotImageBucket",
            "Effect": "Allow",
            "Action": "s3:ListBucket",
            "Resource": "arn:aws:s3:::bucket",
        },
        {
            "Sid": "SlotImages",
            "Effect": "Allow",
            "Action": ["s3:PutObject", "s3:GetObject", "s3:AbortMultipartUpload"],
            "Resource": "arn:aws:s3:::bucket/images/*",
        },
        {
            "Sid": "SlotImageLocks",
            "Effect": "Allow",
            "Action": ["s3:PutObject", "s3:GetObject", "s3:DeleteObject"],
            "Resource": "arn:aws:s3:::bucket/locks/*",
        },
        {
            "Sid": "DenyRegistrationTokenSecrets",
            "Effect": "Deny",
            "Action": "secretsmanager:*",
            "Resource": "arn:aws:secretsmanager:*:*:secret:tokens-*",
        },
    ]

    @classmethod
    def check(cls, statement: object) -> None:
        """
        Run the check of the role's policy.

        :param statement: The document's statement for the log group.
        :raises AssertionError: As the check does.
        """
        checks = RunnerdPoolChecks(
            boto3.Session("access-key", "secret-key", region_name=REGION),
            REGION,
            "group",
        )
        document = {"Version": "2012-10-17", "Statement": [*cls.OTHERS, statement]}
        checks._iam = mock.Mock()
        checks._iam.get_policy.return_value = {"Policy": {"DefaultVersionId": "v1"}}
        checks._iam.get_policy_version.return_value = {
            "PolicyVersion": {"Document": document}
        }
        group = {
            "AutoScalingGroupARN": f"arn:aws:autoscaling:{REGION}:{cls.ACCOUNT}:autoScalingGroup:u:"
            "autoScalingGroupName/group"
        }
        with mock.patch.object(
            RunnerdPoolChecks, "group", mock.PropertyMock(return_value=group)
        ):
            checks._assert_role_policy_document(
                "arn:aws:iam::123456789012:policy/p",
                cls.KEY,
                "tokens",
                "bucket",
                HostLogs.NAME,
            )


def test_the_host_roles_policy() -> None:
    """IAM gives one value as a string or as a list, and a list in any order."""
    statement = HostPolicy.WRITE_HOST_LOGS
    HostPolicy.check(statement)
    HostPolicy.check({**statement, "Resource": [statement["Resource"]]})


@pytest.mark.parametrize(
    "change",
    [
        {"Action": dict.fromkeys(HostPolicy.WRITE_HOST_LOGS["Action"], True)},
        {"Action": []},
        {"Action": [*HostPolicy.WRITE_HOST_LOGS["Action"], "logs:GetLogEvents"]},
        {"Action": [HostPolicy.WRITE_HOST_LOGS["Action"]]},
        {"Resource": {HostPolicy.WRITE_HOST_LOGS["Resource"]: True}},
        {"Resource": HostPolicy.WRITE_HOST_LOGS["Resource"].replace(":log-", "*:log-")},
        {"Resource": None},
        {"Condition": []},
        {"Condition": {}},
        {"Condition": None},
        {"Condition": {"StringEquals": {}}},
        {"Condition": {"StringEquals": {"aws:PrincipalArn": {ROLE: True}}}},
        {"NotAction": "logs:PutLogEvents"},
        {"Effect": ["Allow"]},
    ],
    ids=lambda change: json.dumps(change)[:60],
)
def test_a_policy_with_another_statement_for_the_logs(change: Dict) -> None:
    """
    A statement that differs, or that only looks like the module's once normalized, fails the check.

    :param change: What the statement has otherwise.
    """
    with pytest.raises(AssertionError):
        HostPolicy.check({**HostPolicy.WRITE_HOST_LOGS, **change})


class StartLog:
    """The lines of a host's bootstrap log that a start is read from, as a test says them."""

    IMAGE_ID = "0123456789abcdef" * 4
    PUPPET = "\x1b[1;33mWarning: /Stage[main]/Profile::Runnerd_host/Exec[runnerd-host]/returns: "
    TIME = "2026-12-22 18:{}:00,123: INFO: root:runnerd_host._step():290: "
    BUILT = (
        "built here and uploaded, 3000000000 bytes. "
        "Steps: asked for the ID in 1.2 s, built in 200.5 s, uploaded in 30.0 s"
    )
    DOWNLOADED = "downloaded, 3000000000 bytes. Steps: asked for the ID in 1.1 s, downloaded in 13.9 s"
    #: What a step that failed said, as a host of the test had it on 2026-12-30.
    FAILED = (
        "make the slots: failed after 68 s, of 2400 at most: /usr/bin/python3 /root/runnerd/runnerd.py build --force "
        "--config /etc/runnerd/runnerd.json exited 1: 2026-12-22 18:07:59,339 INFO [runnerd-2] built | "
        "2026-12-22 18:07:59,340 ERROR failed: runnerd-3. A new run goes on from this step"
    )
    #: The command's lines after the image, when Puppet's first run failed to make the slots, and its second one did.
    RETRIED = (
        ("07", "make the slots: begins"),
        ("08", FAILED),
        ("08", "look at the host: begins"),
        ("08", "install the Multipass snap: nothing to do (0 s)"),
        ("08", "get the slot image: begins"),
        ("08", "get the slot image: nothing to do (0 s)"),
        ("08", "make the slots: begins"),
        ("09", "make the slots: done (81 s)"),
    )

    @classmethod
    def of(
        cls,
        how: str,
        image_seconds: int,
        *more: str,
        later: Iterable[Tuple[str, str]] = (),
    ) -> HostStart:
        """
        :param how: How the host got its image, as the command's last line has it.
        :param image_seconds: How long the step took that got it.
        :param more: More lines of Puppet's command, before the image's.
        :param later: More of them after it, each as its minute and its text.
        :return: The start of a host that booted at ``START``.
        """
        said = [
            ("02", "look at the host: begins"),
            ("03", "install the Multipass snap: begins"),
            ("04", "install the Multipass snap: done (41 s)"),
            ("04", "clone runnerd: nothing to do (0 s)"),
            ("05", "get the slot image: begins"),
            *(("06", line) for line in more),
            (
                "07",
                f"  | The slot image {cls.IMAGE_ID} is at /var/snap/slot.qcow2: {how}.",
            ),
            ("07", f"get the slot image: done ({image_seconds} s)"),
            *later,
            ("09", "runnerd is started."),
        ]
        lines = [
            f"{cls.PUPPET}{cls.TIME.format(minute)}{line}\x1b[0m"
            for minute, line in said
        ]
        lines += [
            "2026-12-22 18:09:20,001: INFO: root:__init__._run_apply():195: The run succeeded, and some resources "
            "were changed.",
            "runnerd-ready: waiting up to 1200 s for the runners of 3 slots to listen",
            "runnerd-ready: every slot's runner has listened, 12 s after this script began, 573 s after boot",
        ]
        return HostStart("\n".join(lines), START)


def test_a_start_that_built_and_one_that_downloaded() -> None:
    """The two starts as they should be, with their steps' times and the six from the launch."""
    first = StartLog.of(StartLog.BUILT, 242)
    second = StartLog.of(StartLog.DOWNLOADED, 16)
    built = first.assert_built()
    assert built.image_id == StartLog.IMAGE_ID
    assert built.size == 3000000000
    assert built.seconds == {"asked for the ID": 1.2, "built": 200.5, "uploaded": 30.0}
    assert second.assert_downloaded(first).seconds["downloaded"] == 13.9
    assert first.failures == second.failures == []
    assert first.steps == {
        "install the Multipass snap": 41,
        "clone runnerd": 0,
        "get the slot image": 242,
    }
    assert first.times(
        START - timedelta(seconds=6), START + timedelta(seconds=580)
    ) == {
        "the host command's start": 126,
        "the slot image's step": 306,
        "the host command's end": 546,
        "Puppet's end": 566,
        "the ready script's start": 567,
        "in service": 586,
    }


@pytest.mark.parametrize("retried", [False, True], ids=["clean", "retried"])
def test_a_failed_step_is_reported_with_its_reason(
    host: RunnerdHost, caplog: pytest.LogCaptureFixture, retried: bool
) -> None:
    """
    A host that got ready only in Puppet's second run is told from one that did in the first, and what the failed step
    said goes to the test's log: the host takes its own away.

    :param host: The host.
    :param caplog: The test's log.
    :param retried: Whether a step failed at first.
    """
    start = StartLog.of(StartLog.BUILT, 242, later=StartLog.RETRIED if retried else ())
    reason = "ERROR [runnerd-3] build failed: it has ghs_0123456789abcdef in it"
    with (
        mock.patch.object(
            RunnerdHost, "start", new_callable=mock.PropertyMock, return_value=start
        ),
        mock.patch.object(RunnerdHost, "output", return_value=reason) as output,
        caplog.at_level("INFO"),
    ):
        assert host.report_start() is start
    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.levelname == "WARNING"
    ]
    assert f"{OLD}: install the Multipass snap: 41 s" in caplog.text
    if not retried:
        assert warnings == [] and not output.called
        return
    assert StartLog.FAILED in warnings[0]
    assert "[runnerd-3] build failed" in warnings[1]
    assert "ghs_" not in caplog.text


def test_a_start_that_needed_puppets_second_run() -> None:
    """A step that failed at first is told, and its time and the first run's count: the second run repeats the steps."""
    start = StartLog.of(StartLog.DOWNLOADED, 16, later=StartLog.RETRIED)
    assert start.failures == [StartLog.FAILED]
    assert start.steps == {
        "install the Multipass snap": 41,
        "clone runnerd": 0,
        "get the slot image": 16,
        "make the slots": 68 + 81,
    }
    first = StartLog.of(StartLog.BUILT, 242)
    assert start.assert_downloaded(first).seconds["downloaded"] == 13.9
    slow = StartLog.of(StartLog.DOWNLOADED, 200, later=StartLog.RETRIED)
    with pytest.raises(AssertionError, match="hardly a difference"):
        slow.assert_downloaded(first)


@pytest.mark.parametrize(
    "start, error",
    [
        pytest.param(
            StartLog.of(StartLog.BUILT, 242),
            "built here and uploaded",
            id="built-again",
        ),
        pytest.param(
            StartLog.of(StartLog.DOWNLOADED, 200), "hardly a difference", id="slow"
        ),
        pytest.param(
            StartLog.of(StartLog.DOWNLOADED.replace("3000000000", "2999999999"), 16),
            "the first host built",
            id="another-image",
        ),
        pytest.param(
            StartLog.of(
                StartLog.DOWNLOADED,
                16,
                "  | This host has the lock: building the slot image with runnerd.",
            ),
            "building the slot image",
            id="built-first",
        ),
        pytest.param(HostStart("", START), "0 reports of a slot image", id="no-report"),
        # The report's two halves say different things.
        pytest.param(
            StartLog.of(StartLog.DOWNLOADED.replace("asked for the ID", "built"), 16),
            "'built': 1.1",
            id="downloaded-with-a-build",
        ),
        pytest.param(
            StartLog.of(
                StartLog.DOWNLOADED.replace("downloaded, 3", "built here, 3"), 16
            ),
            "how='built here'",
            id="built-with-a-download",
        ),
    ],
)
def test_a_start_that_didnt_download(start: HostStart, error: str) -> None:
    """What the log of a replacement says that didn't get the first host's image from the bucket."""
    with pytest.raises(AssertionError, match=error):
        start.assert_downloaded(StartLog.of(StartLog.BUILT, 242))


@pytest.mark.parametrize(
    "how, error",
    [
        (StartLog.DOWNLOADED, "how='downloaded'"),
        (
            StartLog.BUILT.replace(
                "and uploaded", ", and not uploaded, because the upload failed"
            ),
            "not uploaded",
        ),
        (StartLog.BUILT.replace("uploaded in", "looked for in"), "'looked for': 30.0"),
        (StartLog.BUILT.replace("asked for the ID", "downloaded"), "'downloaded': 1.2"),
    ],
    ids=["downloaded", "not-uploaded", "no-upload-step", "a-download-step"],
)
def test_a_first_start_that_left_no_image(how: str, error: str) -> None:
    """A first host that built no image, or kept it for itself, isn't what the pool needs."""
    with pytest.raises(AssertionError, match=error):
        StartLog.of(how, 242).assert_built()


def test_a_start_whose_puppet_failed() -> None:
    """ih-puppet's last line tells a failed run from a good one, and a good one may have changed nothing."""
    log = "2026-12-22 18:09:20,001: INFO: root:__init__._run_apply():195: The run succeeded with no changes"
    assert HostStart(log, START).puppet_ended == START + timedelta(seconds=560)
    log = "2026-12-22 18:09:20,001: ERROR: root:__init__._run_apply():193: The run failed."
    with pytest.raises(AssertionError, match="The run failed"):
        _ = HostStart(log, START).puppet_ended
    with pytest.raises(AssertionError, match="didn't end"):
        _ = HostStart("", START).puppet_ended


def test_a_command_that_didnt_begin_or_end() -> None:
    """A log without the host command's first line, or its last one, gives no time for it."""
    with pytest.raises(AssertionError, match="didn't begin"):
        HostStart("", START).step_began("get the slot image")
    with pytest.raises(AssertionError, match="didn't start runnerd"):
        _ = HostStart("", START).command_ended
    with pytest.raises(AssertionError, match="didn't see every runner listen"):
        _ = HostStart("", START).ready_began


@pytest.mark.parametrize(
    "owner, name, error",
    [
        (RunnerdPoolChecks.UBUNTU_OWNER, "ubuntu-noble-24.04-amd64-server-1", None),
        ("123456789012", "ubuntu-noble-24.04-amd64-server-1", "123456789012"),
        (RunnerdPoolChecks.UBUNTU_OWNER, "ubuntu-jammy-22.04-amd64-server-1", "jammy"),
    ],
    ids=["canonicals", "somebodys", "another-ubuntu"],
)
def test_the_image_that_a_host_booted(
    owner: str, name: str, error: Optional[str]
) -> None:
    """It is Canonical's, by its owner, and of Ubuntu 24.04."""
    ec2 = mock.Mock()
    ec2.describe_images.return_value = {"Images": [{"OwnerId": owner, "Name": name}]}
    checks = RunnerdPoolChecks(mock.Mock(), REGION, "group")
    with (
        mock.patch.object(checks, "_ec2", ec2),
        mock.patch.object(checks, "_instance", return_value={"ImageId": "ami-1"}),
    ):
        if error is None:
            assert checks.assert_canonical_image(OLD) == "ami-1"
        else:
            with pytest.raises(AssertionError, match=error):
                checks.assert_canonical_image(OLD)
    ec2.describe_images.assert_called_once_with(ImageIds=["ami-1"])


def test_the_live_fixture_leaves_the_image_to_the_module() -> None:
    """
    test_runnerd_mode boots what the module looks up. The host's image alone doesn't show that: the ID of an image of
    Canonical's, passed as ``ami_id``, gives the same one.
    """
    arguments = LiveFixture.arguments(LiveFixture.DIRECTORY)
    assert arguments["enable_runnerd"] == [True]
    assert "ami_id" not in arguments


@pytest.mark.parametrize("file", ["main.tf", "image_override.tf"])
def test_an_image_in_the_live_fixture_is_found(tmp_path: Path, file: str) -> None:
    """The check above sees an ``ami_id`` in the module's call, and in an override of it."""
    for path in LiveFixture.DIRECTORY.glob("*.tf"):
        shutil.copy(path, tmp_path)
    main = (tmp_path / "main.tf").read_text(encoding="utf-8")
    call = f'module "{LiveFixture.MODULE}" {{\n'
    assert call in main
    text = main if file == "main.tf" else f"{call}}}\n"
    (tmp_path / file).write_text(
        text.replace(call, f'{call}  ami_id = "ami-0123456789abcdef0"\n'),
        encoding="utf-8",
    )
    assert LiveFixture.arguments(tmp_path)["ami_id"] == ["ami-0123456789abcdef0"]


def test_the_example_needs_what_its_readme_says() -> None:
    """The README's tfvars set each variable without a default, and the others can be left out as the module's can."""
    root = Path(__file__).resolve().parent.parent
    readme = (root / "examples" / "runnerd" / "README.md").read_text(encoding="utf-8")
    documented = hcl2.loads(readme.partition("```hcl\n")[2].partition("```")[0])
    example, module = (
        {
            name: variable
            for block in hcl2.loads(path.read_text(encoding="utf-8"))["variable"]
            for name, variable in block.items()
        }
        for path in (
            root / "examples" / "runnerd" / "variables.tf",
            root / "variables.tf",
        )
    )
    required = {name for name, variable in example.items() if "default" not in variable}
    assert required <= set(documented) <= set(example)
    # Every host has the Puppet code that this is in.
    name = "puppet_hiera_config_path"
    assert name not in documented
    assert example[name]["default"] == module[name]["default"]


class ImageS3:
    """
    A bucket's objects, as a test says them.

    :param keys: The keys.
    :param size: The size of each.
    :param metadata: The metadata of each.
    """

    def __init__(self, keys: List[str], size: int, metadata: Dict[str, str]) -> None:
        self._keys = keys
        self._head = {"ContentLength": size, "Metadata": metadata}

    def get_paginator(self, operation: str) -> mock.Mock:
        """
        :param operation: What to ask S3 in pages.
        :return: Gives S3's answers, with one object each.
        """
        assert operation == "list_objects_v2", operation
        pages = [{"Contents": [{"Key": key}]} for key in self._keys]
        return mock.Mock(paginate=mock.Mock(return_value=pages or [{}]))

    def head_object(self, **_: str) -> Dict:
        """
        :return: What S3 says of an object.
        """
        return self._head


IMAGE_KEY = f"images/{StartLog.IMAGE_ID}.qcow2"


@pytest.mark.parametrize(
    "keys, size, metadata, error",
    [
        ([IMAGE_KEY], 5, {"sha256": "abc"}, None),
        # A kept pool's bucket, which an earlier run of the test wrote to.
        (
            [IMAGE_KEY, "images/left-by-the-test-0a", "locks/left-by-the-test-0a"],
            5,
            {"sha256": "abc"},
            None,
        ),
        ([], 5, {"sha256": "abc"}, "holds"),
        ([IMAGE_KEY, f"locks/{StartLog.IMAGE_ID}"], 5, {"sha256": "abc"}, "locks/"),
        ([IMAGE_KEY], 4, {"sha256": "abc"}, "the host's copy"),
        ([IMAGE_KEY], 5, {"sha256": "abd"}, "the host's copy"),
        ([IMAGE_KEY], 5, {}, "the host's copy"),
    ],
)
def test_the_image_that_a_host_uploaded(
    keys: List[str],
    size: int,
    metadata: Dict[str, str],
    error: Optional[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The bucket has the host's image with its checksum and no lock, or the check fails. Neither says its name."""
    name = f"{SlotImageBucket.NAME_PREFIX}0123456789"
    bucket = SlotImageBucket(ImageS3(keys, size, metadata), name)
    with caplog.at_level("INFO"):
        if error is None:
            bucket.assert_host_image(StartLog.IMAGE_ID, 5, "abc")
            assert f"{IMAGE_KEY}, 5 bytes with SHA-256 abc, and no lock" in caplog.text
        else:
            with pytest.raises(AssertionError, match=error) as raised:
                bucket.assert_host_image(StartLog.IMAGE_ID, 5, "abc")
            assert name not in str(raised.value)
    assert name not in caplog.text


def test_an_image_that_the_test_couldnt_leave() -> None:
    """The proof that a destroy takes a full bucket needs one: a refused write fails."""
    s3 = PolicyS3()
    refused = PolicyS3.error("PutObject", "AccessDenied")
    with mock.patch.object(s3, "put_object", side_effect=refused):
        with pytest.raises(AssertionError, match="Writing images/.*: AccessDenied"):
            SlotImageBucket(s3, "bucket").leave_an_image_and_a_lock()


def test_a_lock_on_the_listings_second_page() -> None:
    """S3 gives the image, says that there is more, and then gives the lock: the check asks for both."""
    client = boto3.client(
        "s3",
        region_name=REGION,
        aws_access_key_id="access-key",
        aws_secret_access_key="secret-key",
    )
    lock = f"locks/{StartLog.IMAGE_ID}"
    with Stubber(client) as stubber:
        stubber.add_response(
            "list_objects_v2",
            {
                "Contents": [{"Key": IMAGE_KEY}],
                "IsTruncated": True,
                "NextContinuationToken": "more",
            },
            {"Bucket": "bucket"},
        )
        stubber.add_response(
            "list_objects_v2",
            {"Contents": [{"Key": lock}], "IsTruncated": False},
            {"Bucket": "bucket", "ContinuationToken": "more"},
        )
        with pytest.raises(AssertionError, match=lock):
            SlotImageBucket(client, "bucket").assert_host_image(
                StartLog.IMAGE_ID, 5, "abc"
            )
        stubber.assert_no_pending_responses()


class MultipassSlots:
    """What ``multipass info`` says of a host's slots, as a test says it."""

    FACTS = {"slots": 2, "slot_vcpus": 2, "slot_memory_gb": 4, "slot_disk_gb": 30}

    @staticmethod
    def slot(
        vcpus: int = 2, memory: float = 3.82, disk: float = 28.9, state: str = "Running"
    ) -> Dict:
        """
        :param vcpus: Its vCPUs.
        :param memory: Its memory, in GiB.
        :param disk: Its disk, in GiB.
        :param state: Its state.
        :return: The slot.
        """
        return {
            "cpu_count": str(vcpus),
            "memory": {"total": int(memory * 2**30)},
            "disks": {"sda1": {"total": str(int(disk * 2**30))}},
            "state": state,
        }


@pytest.mark.parametrize("late", [False, True])
def test_a_slot_that_is_being_restored(host: RunnerdHost, late: bool) -> None:
    """A slot starts again after each job: it gets a while to, and no longer."""
    starting, running = (
        {
            "runnerd-1": MultipassSlots.slot(),
            "runnerd-2": MultipassSlots.slot(state=state),
        }
        for state in ("Starting", "Running")
    )
    times = [0, 1, RunnerdHost.SLOTS_TIMEOUT if late else 2]
    with (
        mock.patch("tests.runnerd_host.monotonic", side_effect=times),
        mock.patch("tests.runnerd_host.sleep") as sleep,
        mock.patch.object(
            RunnerdHost,
            "slots",
            new_callable=mock.PropertyMock,
            side_effect=[starting, starting, running],
        ),
    ):
        if late:
            with pytest.raises(AssertionError, match="'runnerd-2': 'Starting'"):
                host.assert_slots(MultipassSlots.FACTS)
        else:
            host.assert_slots(MultipassSlots.FACTS)
    assert sleep.call_count == (1 if late else 2)


def test_slots_of_a_runners_size(host: RunnerdHost) -> None:
    """The slots as they should be, one of which is still being restored at first."""
    slot = MultipassSlots.slot
    answers = [
        {"runnerd-1": slot(state="Stopped"), "runnerd-2": slot()},
        {"runnerd-1": slot(), "runnerd-2": slot()},
    ]
    with mock.patch.object(
        RunnerdHost, "slots", new_callable=mock.PropertyMock, side_effect=answers
    ):
        with mock.patch("tests.runnerd_host.sleep"):
            host.assert_slots(MultipassSlots.FACTS)


@pytest.mark.parametrize(
    "slots, error",
    [
        ({"runnerd-1": MultipassSlots.slot()}, "has the VMs"),
        (
            {
                "runnerd-1": MultipassSlots.slot(),
                "runnerd-2": MultipassSlots.slot(),
                "build": MultipassSlots.slot(),
            },
            "has the VMs",
        ),
        *(
            (
                {"runnerd-1": MultipassSlots.slot(), "runnerd-2": slot},
                f"runnerd-2: {error}",
            )
            for slot, error in (
                (MultipassSlots.slot(vcpus=1), "1 vCPUs"),
                (MultipassSlots.slot(memory=1.9), ".* GiB"),
                (MultipassSlots.slot(memory=7.8), ".* GiB"),
                # The image's own disk, which wasn't grown.
                (MultipassSlots.slot(disk=9.6), "a disk of"),
            )
        ),
    ],
)
def test_slots_of_another_size(
    host: RunnerdHost, slots: Dict[str, Dict], error: str
) -> None:
    """A slot too many or too few, or one that isn't a runner's size."""
    with mock.patch.object(
        RunnerdHost, "slots", new_callable=mock.PropertyMock, return_value=slots
    ):
        with pytest.raises(AssertionError, match=error):
            host.assert_slots(MultipassSlots.FACTS)


@pytest.mark.parametrize(
    "code, lines, error",
    [
        (0, 5, None),
        (1, 5, "exit 1"),
        # Python never ran, or it said less than it should have.
        (1, 0, "exit 1, and no result"),
        (0, 4, "SSH on another slot"),
    ],
)
def test_the_control_of_the_jobs_checks(
    host: RunnerdHost, code: int, lines: int, error: Optional[str]
) -> None:
    """The host answers for each of the control's checks, or its slots' silence proves nothing."""
    names = [
        "a metadata token",
        "SSH on the host",
        "the VPC's resolver, link-local",
        "the VPC's resolver, private",
        "SSH on another slot",
    ]
    output = "\n".join(
        f"runnerd-slot: {name}: ok: 1 answered" for name in names[:lines]
    )
    with mock.patch.object(
        host._instance, "execute_command", return_value=(code, output, "")
    ) as execute:
        if error is None:
            host.assert_control()
        else:
            with pytest.raises((AssertionError, CheckFailed), match=error):
                host.assert_control()
    # SSM takes a command of up to 64 KB, with the rest of the document.
    assert len(execute.call_args.args[0]) < 32768


def test_what_the_job_says_of_its_slot(caplog: pytest.LogCaptureFixture) -> None:
    """Each check is there and right: the test's own log has them."""
    log = "12:00 runnerd-slot: one: ok: fine\nother\n12:01 runnerd-slot: two: ok: 3 answered"
    with (
        caplog.at_level("INFO"),
        mock.patch.object(
            SlotJob, "log", new_callable=mock.PropertyMock, return_value=log
        ),
    ):
        SlotJob("token").assert_checked(["one", "two"])
    assert [record.getMessage() for record in caplog.records] == [
        "The slot job: one: ok: fine",
        "The slot job: two: ok: 3 answered",
    ]


def test_a_check_that_the_job_found_wrong() -> None:
    """The error says which, and what was found."""
    log = "runnerd-slot: one: ok: fine\nrunnerd-slot: two: WRONG: no"
    with mock.patch.object(
        SlotJob, "log", new_callable=mock.PropertyMock, return_value=log
    ):
        with pytest.raises(AssertionError, match="{'two': 'WRONG: no'}"):
            SlotJob("token").assert_checked(["one", "two"])


@pytest.mark.parametrize(
    "lines, error",
    [
        (["one: ok: fine"], r"has 1 checks of 2, without \['two'\], and 0 unknown"),
        (
            ["one: ok: fine", "two: ok: fine", "10.0.0.1: ok: 10.0.0.1"],
            r"has 3 checks of 2, without \[\], and 1 unknown",
        ),
        (
            ["one: ok: fine", "two: ok: 10.0.0.1 answered"],
            r"in the result of \['two'\]",
        ),
        # The second line doesn't hide what the first one says.
        (
            ["one: ok: fine", "two: WRONG: 10.0.0.1", "two: ok: fine"],
            "line 3 has a check that was there before",
        ),
        (
            ["one: ok: fine", "two: ok: fine", "two: ok: 10.0.0.1"],
            "line 3 has a check that was there before",
        ),
    ],
    ids=["missing", "unknown", "address", "wrong-then-ok", "twice"],
)
def test_a_jobs_log_that_isnt_repeated(
    lines: List[str], error: str, caplog: pytest.LogCaptureFixture
) -> None:
    """A log that isn't what the job's checks print fails, and none of it gets into the test's own log or its error."""
    log = "\n".join(f"runnerd-slot: {line}" for line in lines)
    with (
        caplog.at_level("INFO"),
        mock.patch.object(
            SlotJob, "log", new_callable=mock.PropertyMock, return_value=log
        ),
    ):
        with pytest.raises(CheckFailed, match=error) as raised:
            SlotJob("token").assert_checked(["one", "two"])
    assert "10.0.0.1" not in str(raised.value)
    assert not caplog.records


def test_wait_until_the_job_holds_its_slot() -> None:
    """The job runs its checks before the step that holds the slot, and one that fails is over before it."""

    def job(status: str, step: str, conclusion: Optional[str] = None) -> Dict:
        return {
            "status": status,
            "html_url": "https://github.com/job",
            "steps": [
                {"name": "Checkout", "status": "completed", "conclusion": "success"},
                {
                    "name": step,
                    "status": "completed" if conclusion else "in_progress",
                    "conclusion": conclusion,
                },
            ],
        }

    holding = job("in_progress", SlotJob.HOLD_STEP)
    with mock.patch("tests.runnerd_job.sleep"):
        with mock.patch.object(
            SlotJob,
            "job",
            new_callable=mock.PropertyMock,
            side_effect=[job("in_progress", "Check"), holding],
        ):
            assert SlotJob("token").wait_until_checked() == holding
        with mock.patch.object(
            SlotJob,
            "job",
            new_callable=mock.PropertyMock,
            return_value=job("completed", "Check", "failure"),
        ):
            with pytest.raises(AssertionError, match="'Check': 'failure'"):
                SlotJob("token").wait_until_checked()
        with (
            mock.patch("tests.runnerd_job.monotonic", side_effect=[0, 599, 600]),
            mock.patch.object(
                SlotJob,
                "job",
                new_callable=mock.PropertyMock,
                return_value=job("in_progress", "Check"),
            ),
            pytest.raises(AssertionError, match="hasn't checked its slot in 600 s"),
        ):
            SlotJob("token").wait_until_checked()


@pytest.mark.parametrize("late", [False, True])
def test_the_log_of_a_job_that_just_ended(late: bool) -> None:
    """GitHub has the log a little after the job's end. Without one after two minutes, its answer is the error."""
    missing, found = Response(), Response()
    missing.status_code, found.status_code = 404, 200
    found._content = b"the log"
    job = SlotJob("token")
    with (
        mock.patch("tests.runnerd_job.sleep") as sleep,
        mock.patch(
            "tests.runnerd_job.monotonic",
            side_effect=[0, 1, SlotJob.LOG_TIMEOUT if late else 2],
        ),
        mock.patch.object(
            SlotJob, "job", new_callable=mock.PropertyMock, return_value={"id": 1}
        ),
        mock.patch.object(job._session, "get", side_effect=[missing, missing, found]),
    ):
        if late:
            with pytest.raises(HTTPError):
                _ = job.log
        else:
            assert job.log == "the log"
    assert sleep.call_count == (1 if late else 2)


def test_the_job_has_the_step_that_the_test_waits_for() -> None:
    """The workflow and the test name the step alike, and the job checks its slot before it."""
    workflow = yaml.safe_load(
        (Path(__file__).resolve().parent.parent / SlotJob.WORKFLOW).read_text(
            encoding="utf-8"
        )
    )
    steps = [step["name"] for step in workflow["jobs"]["slot-job"]["steps"]]
    assert steps[-1] == SlotJob.HOLD_STEP
    commands = [step.get("run") for step in workflow["jobs"]["slot-job"]["steps"]]
    for what in ("contents", "reach"):
        assert f"python3 tests/runnerd_slot_checks.py {what}" in commands[:-1]
