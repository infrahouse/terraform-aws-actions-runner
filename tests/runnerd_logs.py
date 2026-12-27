"""
Integration checks of a runnerd pool's log group (SEC-95, slice 3), on CloudWatch Logs itself.

The module makes one log group for the pool's hosts, and lets their role write to it and to no other. The settings are
read with the test's own role. The writes are tried on a host, with the host's role: what IAM's policy simulator says of
them is in tests/runnerd_checks.py.
"""

import logging
import shlex
from datetime import datetime
from time import monotonic, sleep
from typing import Dict, List
from uuid import uuid4

from botocore.client import BaseClient

from tests.runnerd_host import RunnerdHost

LOG = logging.getLogger(__name__)


class HostLogGroup:
    """
    Checks of the log group that a runnerd pool's hosts write to.

    :param logs_client: Boto3 CloudWatch Logs client in the group's region, with the test's own role.
    :param name: The group's name: the host's fact ``cloudwatch_log_group``.
    """

    #: The group's name: this, then the name of the pool's Auto Scaling group.
    NAME_PREFIX = "/runnerd/"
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
        """
        return bool(self._found)

    # --- Public methods ---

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
        found = self._found
        assert found, f"There is no log group {self._name}"
        group = found[0]
        LOG.info("Log group: %s", group)
        for key in (
            "logGroupArn",
            "logGroupClass",
            "creationTime",
            "retentionInDays",
        ):
            assert key in group, f"CloudWatch Logs reports no {key}: {group}"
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
        :raises AssertionError: If a call has another result, or the line doesn't arrive.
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
        finally:
            self._logs.delete_log_group(logGroupName=other)
        return line

    # --- Private properties ---

    @property
    def _found(self) -> List[Dict]:
        """
        :return: The group as ``DescribeLogGroups`` reports it, in a list, which is empty if there is none. A group
            whose name only starts with this one's is another.
        """
        return [
            group
            for group in self._logs.describe_log_groups(logGroupNamePrefix=self._name)[
                "logGroups"
            ]
            if group["logGroupName"] == self._name
        ]

    # --- Private methods ---

    def _assert_arrived(self, stream: str, line: str) -> None:
        """
        :param stream: A stream of the group.
        :param line: The one line it must have.
        :raises AssertionError: If it doesn't have it after ``READ_TIMEOUT`` seconds, or has something else.
        """
        deadline = monotonic() + self.READ_TIMEOUT
        while True:
            messages = [
                event["message"]
                for event in self._logs.get_log_events(
                    logGroupName=self._name, logStreamName=stream, startFromHead=True
                )["events"]
            ]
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
        assert output.splitlines()[-1:] == [
            "exit=0"
        ], f"{host.instance_id}: aws logs {arguments}: {output}"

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
        assert refusal and output.splitlines()[-1:] != [
            "exit=0"
        ], f"{host.instance_id} wasn't refused: aws logs {arguments}: {output}"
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
