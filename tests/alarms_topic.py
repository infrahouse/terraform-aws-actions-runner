"""
Checks of a pool's alarms topic, read from AWS (issue #135): it is encrypted with the module's own KMS key, and an alarm
of the module gets its notification through.

From 4.0.0 to 9.0.0 the topic had the AWS managed key for SNS, which CloudWatch can't use. The alarms fired, every
publish failed, and only the alarms' history said so. So the check reads that history.

CI's log is public. Nothing here logs or raises an account ID or an ARN, and no method takes one: pytest prints a failed
call's arguments.
"""

import json
import logging
from time import monotonic, sleep
from typing import Dict, List
from uuid import uuid4

import boto3

from tests.conftest import asg_pool
from tests.redacted_output import RedactedOutput

LOG = logging.getLogger(__name__)


class AlarmsTopic:
    """
    The alarms topic of one pool, in either mode.

    :param boto3_session: Session with the test role's credentials.
    :param aws_region: The pool's region.
    :param asg_name: The pool's Auto Scaling group.
    """

    #: The alarm that the check sets. Both modes have it. It has no action but the notification, and no other check
    #: reads it. CloudWatch takes it back to its real state at the next evaluation, which does nothing more.
    ALARM = "ASGLaunchStuck-{asg_name}"
    #: Why the alarm is in ``ALARM``. The notification has it, so the ID tells a check's own from every other.
    REASON = "Check {check_id} that this alarm's notification is published"
    #: How long the action may take to be in the alarm's history, in seconds. It is there about a second later.
    TIMEOUT = 300
    POLL_SECONDS = 5

    def __init__(
        self, boto3_session: boto3.Session, aws_region: str, asg_name: str
    ) -> None:
        self._alarm = self.ALARM.format(asg_name=asg_name)
        self._alias = f"alias/actions-runner-alarms-{asg_pool(asg_name)}"
        self._topic = f"{asg_name}-alarms"
        self._cloudwatch = boto3_session.client("cloudwatch", region_name=aws_region)
        self._kms = boto3_session.client("kms", region_name=aws_region)
        self._sns = boto3_session.client("sns", region_name=aws_region)

    # --- Public methods ---

    def assert_alarm_publishes(self) -> None:
        """
        Set one of the module's alarms to ``ALARM``, and fail unless its history gets the successful action that
        published this very change of state on the module's topic, and has no failed action.

        A success for another change doesn't count, whenever it shows up: the topic could have had another key at that
        time. A failure for any change does.

        :raises AssertionError: At the first failed action, with CloudWatch's reason, or if this change isn't
            published on the topic before the deadline.
        """
        # An alarm that is in ALARM already would do nothing.
        self._set_state("OK", "Ready for a check of this alarm's notification")
        self._assert_none_failed(self._actions)
        reason = self.REASON.format(check_id=uuid4())
        self._set_state("ALARM", reason)
        deadline = monotonic() + self.TIMEOUT
        while True:
            # Taken before the history is read, so that the last read is after the deadline.
            is_last = monotonic() >= deadline
            actions = self._actions
            self._assert_none_failed(actions)
            if any(self._published(action, reason) for action in actions):
                LOG.info("%s published to %s", self._alarm, self._topic)
                return
            if is_last:
                seen = [
                    f"{action['actionState']} on {self._name(action)}"
                    for action in actions
                ]
                raise AssertionError(
                    f"{self._alarm} didn't publish this check's change of state to {self._topic} in {self.TIMEOUT} s. "
                    f"Its history has {seen}"
                )
            sleep(self.POLL_SECONDS)

    def assert_encrypted_with_own_key(self) -> None:
        """
        Fail unless the topic is encrypted with the customer managed key that the pool's alias names. A topic without
        a key would publish too.

        :raises AssertionError: If the topic has no key or another one, or if the key isn't the account's own.
        """
        alarm = self._cloudwatch.describe_alarms(
            AlarmNames=[self._alarm], AlarmTypes=["MetricAlarm"]
        )["MetricAlarms"][0]
        topics = [
            arn for arn in alarm["AlarmActions"] if arn.split(":")[-1] == self._topic
        ]
        if len(topics) != 1:
            raise AssertionError(
                f"{self._alarm} has {len(topics)} actions on {self._topic}"
            )
        topic_key = self._sns.get_topic_attributes(TopicArn=topics[0])[
            "Attributes"
        ].get("KmsMasterKeyId")
        key = self._kms.describe_key(KeyId=self._alias)["KeyMetadata"]
        if topic_key != key["Arn"]:
            raise AssertionError(
                f"{self._topic} is encrypted with {RedactedOutput.redact(str(topic_key))}, "
                f"not with the key of {self._alias}"
            )
        if key["KeyManager"] != "CUSTOMER":
            raise AssertionError(f"The key of {self._alias} is {key['KeyManager']}'s")
        LOG.info("%s is encrypted with the key of %s", self._topic, self._alias)

    # --- Private properties ---

    @property
    def _actions(self) -> List[Dict]:
        """
        :return: The data of every action in the alarm's history: ``actionState``, ``notificationResource``, ``error``,
            the ``publishedMessage`` of one that succeeded, and more.
        """
        return [
            json.loads(item["HistoryData"])
            for page in self._cloudwatch.get_paginator(
                "describe_alarm_history"
            ).paginate(AlarmName=self._alarm, HistoryItemType="Action")
            for item in page["AlarmHistoryItems"]
        ]

    # --- Private methods ---

    def _assert_none_failed(self, actions: List[Dict]) -> None:
        """
        :param actions: The data of the alarm's actions.
        :raises AssertionError: If one of them failed.
        """
        for action in actions:
            if action["actionState"] == "Failed":
                raise AssertionError(
                    f"{self._alarm}: the action on {self._name(action)} failed: "
                    f"{RedactedOutput.redact(str(action['error']))}"
                )

    @staticmethod
    def _name(action: Dict) -> str:
        """
        :param action: An action's data.
        :return: The name of what the action notifies, without the rest of its ARN.
        """
        return action["notificationResource"].split(":")[-1]

    def _published(self, action: Dict, reason: str) -> bool:
        """
        :param action: An action's data.
        :param reason: The reason of a change of the alarm's state.
        :return: Whether the action published that change to the module's topic.
        """
        if action["actionState"] != "Succeeded" or self._name(action) != self._topic:
            return False
        message = json.loads(json.loads(action["publishedMessage"])["default"])
        return message["NewStateReason"] == reason

    def _set_state(self, state: str, reason: str) -> None:
        """
        Set the alarm's state by hand. Its actions run as if CloudWatch had set it.

        :param state: The state.
        :param reason: The reason, which the alarm's notification has.
        """
        self._cloudwatch.set_alarm_state(
            AlarmName=self._alarm, StateValue=state, StateReason=reason
        )
