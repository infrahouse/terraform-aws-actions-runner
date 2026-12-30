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
import re
from time import monotonic, sleep
from typing import Dict, List

import boto3

from tests.conftest import asg_pool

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
    #: How long the action may take to be in the alarm's history, in seconds. It is there about a second later.
    TIMEOUT = 300
    POLL_SECONDS = 5

    def __init__(self, boto3_session: boto3.Session, aws_region: str, asg_name: str):
        self._alarm = self.ALARM.format(asg_name=asg_name)
        self._alias = f"alias/actions-runner-alarms-{asg_pool(asg_name)}"
        self._topic = f"{asg_name}-alarms"
        self._cloudwatch = boto3_session.client("cloudwatch", region_name=aws_region)
        self._kms = boto3_session.client("kms", region_name=aws_region)
        self._sns = boto3_session.client("sns", region_name=aws_region)

    # --- Public methods ---

    def assert_alarm_publishes(self) -> None:
        """
        Set one of the module's alarms to ``ALARM``, and fail unless its history then gets a successful action on the
        module's topic, and has no failed one.

        A success from before doesn't count: the topic could have had another key at that time. A failure from before
        does.

        :raises AssertionError: At the first failed action, with CloudWatch's reason, or if there is no new successful
            one on the topic before the deadline.
        """
        # An alarm that is in ALARM already would do nothing.
        self._set_state("OK")
        before = self._actions
        self._set_state("ALARM")
        deadline = monotonic() + self.TIMEOUT
        while True:
            # Taken before the history is read, so that the last read is after the deadline.
            is_last = monotonic() >= deadline
            actions = self._actions
            for action in actions:
                if action["actionState"] == "Failed":
                    raise AssertionError(
                        f"{self._alarm}: the action on {self._name(action)} failed: "
                        f"{self._without_identifiers(str(action['error']))}"
                    )
            if any(
                action["actionState"] == "Succeeded"
                and self._name(action) == self._topic
                and action not in before
                for action in actions
            ):
                LOG.info("%s published to %s", self._alarm, self._topic)
                return
            if is_last:
                seen = [
                    f"{action['actionState']} on {self._name(action)}"
                    for action in actions
                ]
                raise AssertionError(
                    f"{self._alarm} has no new successful action on {self._topic} after {self.TIMEOUT} s. "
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
                f"{self._topic} is encrypted with {self._without_identifiers(str(topic_key))}, "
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
            the ``stateUpdateTimestamp`` that tells one action from the next, and more.
        """
        return [
            json.loads(item["HistoryData"])
            for page in self._cloudwatch.get_paginator(
                "describe_alarm_history"
            ).paginate(AlarmName=self._alarm, HistoryItemType="Action")
            for item in page["AlarmHistoryItems"]
        ]

    # --- Private methods ---

    @staticmethod
    def _name(action: Dict) -> str:
        """
        :param action: An action's data.
        :return: The name of what the action notifies, without the rest of its ARN.
        """
        return action["notificationResource"].split(":")[-1]

    def _set_state(self, state: str) -> None:
        """
        Set the alarm's state by hand. Its actions run as if CloudWatch had set it.

        :param state: The state.
        """
        self._cloudwatch.set_alarm_state(
            AlarmName=self._alarm,
            StateValue=state,
            StateReason="A test of terraform-aws-actions-runner checks that this alarm's notification is published",
        )

    @staticmethod
    def _without_identifiers(text: str) -> str:
        """
        :param text: A text of AWS's.
        :return: The same without the ARNs and the account IDs in it.
        """
        return re.sub(r"\b\d{12}\b", "<account>", re.sub(r"\barn:\S+", "<ARN>", text))
