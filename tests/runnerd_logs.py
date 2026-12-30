"""
Integration checks of a runnerd pool's log group (SEC-95, slices 3 and 5), on CloudWatch Logs itself.

The module makes one log group for the pool's hosts, and lets their role write to it and to no other. The settings, and
what the hosts' CloudWatch agent shipped, are read with the test's own role. The writes are tried on a host, with the
host's role: what IAM's policy simulator says of them is in tests/runnerd_checks.py.
"""

import logging
import re
import shlex
from datetime import datetime
from time import monotonic, sleep
from typing import Dict, List, Optional, Sequence
from uuid import uuid4

from botocore.client import BaseClient
from botocore.exceptions import ClientError

from tests.runnerd_host import RunnerdHost
from tests.runnerd_start import HostStart

LOG = logging.getLogger(__name__)


class HostLogGroup:
    """
    Checks of the log group that a runnerd pool's hosts write to.

    :param logs_client: Boto3 CloudWatch Logs client in the group's region, with the test's own role.
    :param name: The group's name: the host's fact ``cloudwatch_log_group``.
    """

    #: The group's name: this, then the name of the pool's Auto Scaling group.
    NAME_PREFIX = "/runnerd/"
    #: The stream with a host's bootstrap output, the contract with puppet-code's runnerd_host::cloudwatch_agent.
    BOOTSTRAP_STREAM = "{}/bootstrap/output"
    #: How long a line may take from the host's write until CloudWatch Logs gives it back, in seconds.
    READ_TIMEOUT = 60
    READ_POLL_SECONDS = 3

    def __init__(self, logs_client: BaseClient, name: str) -> None:
        self._logs = logs_client
        self._name = name

    # --- Public properties ---

    @property
    def exists(self) -> bool:
        """
        :return: Whether CloudWatch Logs has the group.
        :raises AssertionError: If the answer isn't one that proves either.
        """
        return self._found is not None

    # --- Public methods ---

    def assert_bootstrap_shipped(self, instance_id: str, lines: Sequence[str]) -> int:
        """
        Fail unless the group has a host's bootstrap output, under the host's name.

        :param instance_id: The host. It may have ended: its logs are to outlive it.
        :param lines: Lines of that output, from its first one to its last one, without colors.
        :return: How many lines the group has of it.
        :raises AssertionError: If one of the lines hasn't arrived after ``READ_TIMEOUT`` seconds.
        """
        stream = self.BOOTSTRAP_STREAM.format(instance_id)
        deadline = monotonic() + self.READ_TIMEOUT
        while True:
            shipped = HostStart.clean("\n".join(self._messages(stream)))
            missing = [line for line in lines if line not in shipped]
            if not missing:
                return len(shipped)
            assert monotonic() < deadline, (
                f"{self._name}, stream {stream}, has {len(shipped)} lines, and not {len(missing)} of those on the "
                f"host: {missing}"
            )
            sleep(self.READ_POLL_SECONDS)

    def assert_settings(
        self, retention_days: int, tags: Dict[str, str], hosts_since: datetime
    ) -> None:
        """
        Fail unless CloudWatch Logs reports the group with its retention, its tags, CloudWatch's own encryption, which
        is no KMS key, and a creation before the Auto Scaling group's, so before its first host's.

        :param retention_days: How long the group must keep its events.
        :param tags: The tags it must have. It may have more.
        :param hosts_since: When the pool's Auto Scaling group was created.
        :raises AssertionError: If the group is missing or differs, or the answer lacks one of these.
        """
        group = self._found
        assert group is not None, f"There is no log group {self._name}"
        LOG.info("Log group: %s", group)
        for key, expected in (
            ("logGroupArn", str),
            ("logGroupClass", str),
            ("creationTime", int),
            ("retentionInDays", int),
        ):
            # Not isinstance: False is an int.
            assert (
                type(group.get(key)) is expected
            ), f"CloudWatch Logs reports no valid {key}: {group}"
        assert group["creationTime"] > 0, group
        assert group["retentionInDays"] == retention_days, group
        assert group["logGroupClass"] == "STANDARD", group
        # DescribeLogGroups names a group's key only when it has one.
        assert "kmsKeyId" not in group, group
        assert group["creationTime"] < hosts_since.timestamp() * 1000, (
            f"{self._name} was created at {group['creationTime']}, after the Auto Scaling group, at "
            f"{hosts_since}: its first host could start without it"
        )
        actual = self._logs.list_tags_for_resource(resourceArn=group["logGroupArn"])[
            "tags"
        ]
        LOG.info("Tags of %s: %s", self._name, actual)
        assert isinstance(actual, dict), f"Not the tags of {self._name}: {actual}"
        assert (
            tags.items() <= actual.items()
        ), f"{self._name} has the tags {actual}, expected {tags}"

    def assert_written_by(self, host: RunnerdHost, aws_region: str) -> str:
        """
        Fail unless a host, with its own role, can write a line into the group, and can neither write one into another
        group nor read its own.

        The other group is the test's own. Its name starts with the pool's group's whole name, so a grant on a pattern
        would let the host in. It has a stream already: a refused write isn't one that found no stream.

        :param host: The host, whose AWS CLI makes the calls.
        :param aws_region: The group's region.
        :return: The line that the host wrote and the test read back.
        :raises AssertionError: If a call has another result, the line doesn't arrive, or the other group can't be
            deleted. If a check failed before that, its failure is the one raised.
        """
        run = uuid4().hex[:12]
        stream = f"test-{run}"
        line = f"{host.instance_id} wrote this in test {run}"
        self._assert_allowed(host, aws_region, self._create_stream(self._name, stream))
        self._assert_allowed(host, aws_region, self._put(self._name, stream, line))
        self._assert_arrived(stream, line)
        self._assert_refused(
            host, aws_region, "GetLogEvents", self._get(self._name, stream)
        )

        other = f"{self._name}-another-{run}"
        self._logs.create_log_group(logGroupName=other)
        try:
            # Should the test be killed before it deletes the group.
            self._logs.put_retention_policy(logGroupName=other, retentionInDays=1)
            self._logs.create_log_stream(logGroupName=other, logStreamName=stream)
            self._assert_refused(
                host,
                aws_region,
                "CreateLogStream",
                self._create_stream(other, f"{stream}-new"),
            )
            self._assert_refused(
                host, aws_region, "PutLogEvents", self._put(other, stream, line)
            )
            streams = [
                found["logStreamName"]
                for found in self._logs.describe_log_streams(logGroupName=other)[
                    "logStreams"
                ]
            ]
            assert streams == [stream], f"{other} has the streams {streams}"
        except BaseException as failure:
            self._delete(other, failure)
            raise
        self._delete(other)
        return line

    # --- Private properties ---

    @property
    def _found(self) -> Optional[Dict]:
        """
        Look the group up by its exact name, on every page of the answer: a group whose name only starts with this
        one's is another.

        :return: The group as ``DescribeLogGroups`` reports it, or None if a whole and valid answer doesn't have it.
        :raises AssertionError: If the answer isn't a list of named groups, or has the group twice.
        """
        groups: List[Dict] = []
        page: Dict[str, str] = {}
        while True:
            answer = self._logs.describe_log_groups(
                logGroupNamePrefix=self._name, **page
            )
            listed = answer.get("logGroups")
            assert isinstance(listed, list), f"Not a list of log groups: {answer}"
            for group in listed:
                name = group.get("logGroupName") if isinstance(group, dict) else None
                assert (
                    isinstance(name, str) and name
                ), f"A log group without a name: {answer}"
            groups += listed
            if "nextToken" not in answer:
                break
            token = answer["nextToken"]
            assert (
                isinstance(token, str) and token and token != page.get("nextToken")
            ), f"No valid next page: {answer}"
            page = {"nextToken": token}
        found = [group for group in groups if group["logGroupName"] == self._name]
        assert len(found) <= 1, f"{self._name} is listed more than once: {found}"
        return found[0] if found else None

    # --- Private methods ---

    def _assert_arrived(self, stream: str, line: str) -> None:
        """
        :param stream: A stream of the group.
        :param line: The one line it must have.
        :raises AssertionError: If it doesn't have it after ``READ_TIMEOUT`` seconds, or has something else.
        """
        deadline = monotonic() + self.READ_TIMEOUT
        while True:
            messages = self._messages(stream)
            if messages:
                break
            assert (
                monotonic() < deadline
            ), f"Nothing arrived in {self._name}, stream {stream}"
            sleep(self.READ_POLL_SECONDS)
        assert messages == [line], messages
        LOG.info("%s, stream %s: %s", self._name, stream, messages)

    @classmethod
    def _assert_allowed(
        cls, host: RunnerdHost, aws_region: str, arguments: List[str]
    ) -> None:
        """
        :param host: The host that makes the call.
        :param aws_region: The call's region.
        :param arguments: The arguments of ``aws logs``.
        :raises AssertionError: If the call fails.
        """
        output = cls._call(host, aws_region, arguments)
        assert (
            cls._exit_code(output) == 0
        ), f"{host.instance_id}: aws logs {arguments}: {output}"

    @classmethod
    def _assert_refused(
        cls, host: RunnerdHost, aws_region: str, operation: str, arguments: List[str]
    ) -> None:
        """
        :param host: The host that makes the call.
        :param aws_region: The call's region.
        :param operation: The API's name of the call.
        :param arguments: The arguments of ``aws logs``.
        :raises AssertionError: If IAM doesn't refuse it. A call that fails for any other reason proves nothing.
        """
        output = cls._call(host, aws_region, arguments)
        refusal = (
            f"(AccessDeniedException) when calling the {operation} operation" in output
        )
        # None is an answer without its end: it doesn't say how the call went.
        assert refusal and cls._exit_code(output) not in (
            None,
            0,
        ), f"{host.instance_id} wasn't refused: aws logs {arguments}: {output}"
        LOG.info("%s: %s refused: %s", host.instance_id, operation, arguments)

    @staticmethod
    def _call(host: RunnerdHost, aws_region: str, arguments: List[str]) -> str:
        """
        :param host: The host that makes the call, as root, with its own role.
        :param aws_region: The call's region.
        :param arguments: The arguments of ``aws logs``.
        :return: What the AWS CLI printed, and ``exit=`` with its exit code as the last line.
        """
        command = shlex.join(["aws", "logs", *arguments, "--region", aws_region])
        return host.output(f'{command} 2>&1; echo "exit=$?"').strip()

    @staticmethod
    def _create_stream(group: str, stream: str) -> List[str]:
        """
        :param group: A log group.
        :param stream: The stream to create in it.
        :return: The arguments of ``aws logs``.
        """
        return [
            "create-log-stream",
            f"--log-group-name={group}",
            f"--log-stream-name={stream}",
        ]

    def _delete(self, group: str, failure: Optional[BaseException] = None) -> None:
        """
        Delete the test's own log group.

        :param group: The group.
        :param failure: What failed before, if anything did. It stays the test's failure: if the group can't be
            deleted either, that is a note on it.
        :raises AssertionError: If the group can't be deleted, and nothing had failed before.
        """
        try:
            self._logs.delete_log_group(logGroupName=group)
        except Exception as error:
            left = f"The test's log group {group} is left, delete it by hand: {error}"
            LOG.error(left)
            if failure is None:
                raise AssertionError(left) from error
            failure.add_note(left)

    @staticmethod
    def _exit_code(output: str) -> Optional[int]:
        """
        :param output: What ``_call`` returned.
        :return: The AWS CLI's exit code, or None if the last line isn't a whole ``exit=`` line.
        """
        status = re.fullmatch(r"exit=([0-9]{1,3})", (output.splitlines() or [""])[-1])
        return int(status[1]) if status else None

    @staticmethod
    def _get(group: str, stream: str) -> List[str]:
        """
        :param group: A log group.
        :param stream: The stream to read.
        :return: The arguments of ``aws logs``.
        """
        return [
            "get-log-events",
            f"--log-group-name={group}",
            f"--log-stream-name={stream}",
        ]

    def _messages(self, stream: str) -> List[str]:
        """
        :param stream: A stream of the group.
        :return: Its events' messages, from every page of the answer: none if there is no such stream, which its writer
            may still make.
        :raises ClientError: If the stream can't be read for any other reason.
        """
        messages: List[str] = []
        page: Dict[str, str] = {}
        while True:
            try:
                answer = self._logs.get_log_events(
                    logGroupName=self._name,
                    logStreamName=stream,
                    startFromHead=True,
                    **page,
                )
            except ClientError as error:
                if error.response["Error"]["Code"] != "ResourceNotFoundException":
                    raise
                return messages
            messages += [event["message"] for event in answer["events"]]
            # A page can be empty before the end. At the end, the token is the one that was asked with.
            if answer["nextForwardToken"] == page.get("nextToken"):
                return messages
            page = {"nextToken": answer["nextForwardToken"]}

    @staticmethod
    def _put(group: str, stream: str, line: str) -> List[str]:
        """
        :param group: A log group.
        :param stream: The stream to write to.
        :param line: The line to write, with no comma or quote in it.
        :return: The arguments of ``aws logs``.
        """
        timestamp = int(datetime.now().timestamp() * 1000)
        return [
            "put-log-events",
            f"--log-group-name={group}",
            f"--log-stream-name={stream}",
            "--log-events",
            f"timestamp={timestamp},message={line}",
        ]
