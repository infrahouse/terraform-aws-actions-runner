"""
What the live tests' checks of the alarms topic let through, and what they refuse, without AWS (issue #135).
"""

import json
import logging
from datetime import datetime, timedelta, timezone
from itertools import count
from typing import Any, Dict, List, Optional, Tuple

import boto3
import pytest
from botocore.stub import ANY, Stubber

from tests import alarms_topic
from tests.alarms_topic import AlarmsTopic

REGION = "us-east-1"
ACCOUNT = "123456789012"
ASG_NAME = "actions-runner-20261230-AbC123"
ALARM = f"ASGLaunchStuck-{ASG_NAME}"
TOPIC = f"{ASG_NAME}-alarms"
ALIAS = "alias/actions-runner-alarms-AbC123"
KEY_ID = "1234abcd-12ab-34cd-56ef-1234567890ab"
KEY_ARN = f"arn:aws:kms:{REGION}:{ACCOUNT}:key/{KEY_ID}"
# CloudWatch's own words, from a topic with the AWS managed key for SNS.
NO_KEY_ACCESS = "CloudWatch Alarms does not have authorization to access the SNS topic encryption key."


def topic_arn(name: str) -> str:
    """
    :param name: A topic's name.
    :return: Its ARN.
    """
    return f"arn:aws:sns:{REGION}:{ACCOUNT}:{name}"


def action(
    state: str,
    topic: str = TOPIC,
    error: Optional[str] = None,
    at: int = 1798666233743,
) -> str:
    """
    :param state: The action's state.
    :param topic: The name of the topic it notifies.
    :param error: Why it failed.
    :param at: When the alarm changed its state, in milliseconds.
    :return: The action's ``HistoryData``, with the fields that CloudWatch gives it.
    """
    return json.dumps(
        {
            "actionState": state,
            "stateUpdateTimestamp": at,
            "notificationResource": topic_arn(topic),
            "publishedMessage": (
                json.dumps({"default": f"AWSAccountId {ACCOUNT}"})
                if state == "Succeeded"
                else None
            ),
            "error": error,
            "muteWindowEndTimestamp": None,
        }
    )


SUCCEEDED = action("Succeeded")
FAILED = action("Failed", error=NO_KEY_ACCESS)
# A day before the others.
OLD_SUCCEEDED = action("Succeeded", at=1798579833743)


class Clock:
    """
    The time as the check sees it: only its sleeps make it pass.
    """

    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        """
        :return: The time, in seconds.
        """
        return self.now

    def sleep(self, seconds: float) -> None:
        """
        :param seconds: How long to sleep.
        """
        self.now += seconds


class StubbedTopic:
    """
    The check of one pool's topic, with AWS's answers queued.

    :param monkeypatch: Pytest's patches, for the clock.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.clock = Clock()
        monkeypatch.setattr(alarms_topic, "monotonic", self.clock.monotonic)
        monkeypatch.setattr(alarms_topic, "sleep", self.clock.sleep)
        self.check = AlarmsTopic(
            boto3.Session("access-key", "secret-key", region_name=REGION),
            REGION,
            ASG_NAME,
        )
        self.cloudwatch = Stubber(self.check._cloudwatch)
        self.kms = Stubber(self.check._kms)
        self.sns = Stubber(self.check._sns)
        for stubber in (self.cloudwatch, self.kms, self.sns):
            stubber.activate()

    def assert_all_read(self) -> None:
        """
        :raises AssertionError: If the check left an answer unread.
        """
        for stubber in (self.cloudwatch, self.kms, self.sns):
            stubber.assert_no_pending_responses()

    def history(self, *actions: str, token: str = "", next_token: str = "") -> None:
        """
        Queue one page of the alarm's history.

        :param actions: The ``HistoryData`` of its actions.
        :param token: The token that asks for this page. Empty for the first.
        :param next_token: The token of the next page. Empty for the last.
        """
        minutes = count()
        self.cloudwatch.add_response(
            "describe_alarm_history",
            {
                "AlarmHistoryItems": [
                    {
                        "AlarmName": ALARM,
                        "AlarmType": "MetricAlarm",
                        "Timestamp": datetime(2026, 12, 30, tzinfo=timezone.utc)
                        + timedelta(minutes=next(minutes)),
                        "HistoryItemType": "Action",
                        # The check must not go by the sentence.
                        "HistorySummary": "Something about an action",
                        "HistoryData": data,
                    }
                    for data in actions
                ],
                **({"NextToken": next_token} if next_token else {}),
            },
            {
                "AlarmName": ALARM,
                "HistoryItemType": "Action",
                **({"NextToken": token} if token else {}),
            },
        )

    def set_to_alarm(self, *before: str) -> None:
        """
        Expect the alarm to be set to ``OK``, its history to be read, and the alarm to be set to ``ALARM``.

        :param before: The ``HistoryData`` of the actions that the history has by then.
        """
        self._set_state("OK")
        self.history(*before)
        self._set_state("ALARM")

    def _set_state(self, state: str) -> None:
        """
        Expect the alarm to be set to a state.

        :param state: The state.
        """
        self.cloudwatch.add_response(
            "set_alarm_state",
            {},
            {"AlarmName": ALARM, "StateValue": state, "StateReason": ANY},
        )


@pytest.fixture
def topic(monkeypatch: pytest.MonkeyPatch) -> StubbedTopic:
    """
    :param monkeypatch: Pytest's patches.
    :return: The check, with AWS's answers to queue.
    """
    return StubbedTopic(monkeypatch)


def test_a_published_notification_passes(
    topic: StubbedTopic, caplog: pytest.LogCaptureFixture
) -> None:
    """The check waits for the action, and its log names the alarm and the topic without an account or an ARN."""
    topic.set_to_alarm()
    topic.history()
    topic.history(SUCCEEDED)
    with caplog.at_level(logging.INFO):
        topic.check.assert_alarm_publishes()
    topic.assert_all_read()
    assert topic.clock.now == AlarmsTopic.POLL_SECONDS
    messages = [
        record.getMessage()
        for record in caplog.records
        if record.name == alarms_topic.__name__
    ]
    assert messages == [f"{ALARM} published to {TOPIC}"]


@pytest.mark.parametrize(
    "actions",
    [(FAILED,), (SUCCEEDED, FAILED), (FAILED, SUCCEEDED)],
    ids=["failed", "succeeded-and-failed", "failed-and-succeeded"],
)
def test_a_failed_action_fails_at_once(
    topic: StubbedTopic, actions: Tuple[str, ...]
) -> None:
    """
    One failed action is enough, whatever else succeeded, and the error has CloudWatch's reason.

    :param topic: The check.
    :param actions: The alarm's history.
    """
    topic.set_to_alarm()
    topic.history(*actions)
    with pytest.raises(AssertionError) as error:
        topic.check.assert_alarm_publishes()
    assert str(error.value) == f"{ALARM}: the action on {TOPIC} failed: {NO_KEY_ACCESS}"
    assert topic.clock.now == 0


def test_a_failed_action_on_another_topic_fails(topic: StubbedTopic) -> None:
    """The alarm must have no failed action at all."""
    topic.set_to_alarm()
    topic.history(SUCCEEDED, action("Failed", "another-topic", NO_KEY_ACCESS))
    with pytest.raises(AssertionError, match="the action on another-topic failed"):
        topic.check.assert_alarm_publishes()


def test_a_failed_action_on_the_second_page_fails(topic: StubbedTopic) -> None:
    """The check reads the whole history."""
    topic.set_to_alarm()
    topic.history(SUCCEEDED, next_token="more")
    topic.history(FAILED, token="more")
    with pytest.raises(AssertionError, match="failed"):
        topic.check.assert_alarm_publishes()


def test_an_old_success_with_a_new_one_passes(topic: StubbedTopic) -> None:
    """The new success is told from the old one by the time of its alarm."""
    topic.set_to_alarm(OLD_SUCCEEDED)
    topic.history(OLD_SUCCEEDED)
    topic.history(SUCCEEDED, OLD_SUCCEEDED)
    topic.check.assert_alarm_publishes()
    topic.assert_all_read()


def test_an_old_failure_fails(topic: StubbedTopic) -> None:
    """A notification that was lost before the check is lost all the same."""
    topic.set_to_alarm(FAILED)
    topic.history(SUCCEEDED, FAILED)
    with pytest.raises(AssertionError, match="failed"):
        topic.check.assert_alarm_publishes()


@pytest.mark.parametrize(
    "before, actions, seen",
    [
        ((), (), "[]"),
        # As on a topic whose key was changed after the alarm had published.
        ((OLD_SUCCEEDED,), (OLD_SUCCEEDED,), f"['Succeeded on {TOPIC}']"),
        ((), (action("Succeeded", "another-topic"),), "['Succeeded on another-topic']"),
        ((), (action("InProgress"),), f"['InProgress on {TOPIC}']"),
    ],
    ids=["none", "an-old-one", "another-topic", "neither-state"],
)
def test_no_published_notification_fails_at_the_deadline(
    topic: StubbedTopic, before: Tuple[str, ...], actions: Tuple[str, ...], seen: str
) -> None:
    """
    Without a new successful action on the topic, the check reads until its deadline and then says what it saw.

    :param topic: The check.
    :param before: The alarm's history before the alarm is set.
    :param actions: The alarm's history, at every read.
    :param seen: What the error says of it.
    """
    topic.set_to_alarm(*before)
    for _ in range(AlarmsTopic.TIMEOUT // AlarmsTopic.POLL_SECONDS + 1):
        topic.history(*actions)
    with pytest.raises(AssertionError) as error:
        topic.check.assert_alarm_publishes()
    topic.assert_all_read()
    assert topic.clock.now == AlarmsTopic.TIMEOUT
    assert str(error.value) == (
        f"{ALARM} has no new successful action on {TOPIC} after {AlarmsTopic.TIMEOUT} s. "
        f"Its history has {seen}"
    )


def test_an_action_at_the_deadline_counts(topic: StubbedTopic) -> None:
    """The last read is at the deadline, not before the last sleep."""
    topic.set_to_alarm()
    for _ in range(AlarmsTopic.TIMEOUT // AlarmsTopic.POLL_SECONDS):
        topic.history()
    topic.history(SUCCEEDED)
    topic.check.assert_alarm_publishes()
    topic.assert_all_read()


def test_the_reason_names_no_account(topic: StubbedTopic) -> None:
    """CI's log is public, and AWS's reasons can have ARNs and accounts."""
    topic.set_to_alarm()
    topic.history(
        action(
            "Failed",
            error=f"{topic_arn(TOPIC)} of account {ACCOUNT} refused {KEY_ARN}",
        )
    )
    with pytest.raises(AssertionError) as error:
        topic.check.assert_alarm_publishes()
    assert str(error.value) == (
        f"{ALARM}: the action on {TOPIC} failed: <ARN> of account <account> refused <ARN>"
    )


class EncryptedTopic:
    """
    What AWS says of a topic and of the pool's key.

    :param topic: The check, whose answers it queues.
    """

    def __init__(self, topic: StubbedTopic) -> None:
        self._topic = topic

    def queue(
        self,
        attributes: Dict[str, str],
        key_manager: str = "CUSTOMER",
        actions: Optional[List[str]] = None,
    ) -> None:
        """
        :param attributes: The topic's attributes.
        :param key_manager: Whose key the pool's alias names.
        :param actions: The names of the topics that the alarm notifies. None for the module's.
        """
        names = [TOPIC] if actions is None else actions
        self._topic.cloudwatch.add_response(
            "describe_alarms",
            {
                "MetricAlarms": [
                    {
                        "AlarmName": ALARM,
                        "AlarmActions": [topic_arn(name) for name in names],
                    }
                ]
            },
            {"AlarmNames": [ALARM], "AlarmTypes": ["MetricAlarm"]},
        )
        self._topic.sns.add_response(
            "get_topic_attributes",
            {"Attributes": attributes},
            {"TopicArn": topic_arn(TOPIC)},
        )
        metadata: Dict[str, Any] = {
            "KeyId": KEY_ID,
            "Arn": KEY_ARN,
            "KeyManager": key_manager,
        }
        self._topic.kms.add_response(
            "describe_key", {"KeyMetadata": metadata}, {"KeyId": ALIAS}
        )


def test_the_modules_own_key_passes(topic: StubbedTopic) -> None:
    """The topic has the key of the pool's alias. The caller's topics, which get the alarm too, don't matter."""
    EncryptedTopic(topic).queue(
        {"KmsMasterKeyId": KEY_ARN}, actions=[TOPIC, "callers-topic"]
    )
    topic.check.assert_encrypted_with_own_key()
    topic.assert_all_read()


@pytest.mark.parametrize(
    "attributes, key",
    [
        # As from 4.0.0 to 9.0.0.
        ({"KmsMasterKeyId": "alias/aws/sns"}, "alias/aws/sns"),
        # An alarm publishes to such a topic too.
        ({}, "None"),
        ({"KmsMasterKeyId": KEY_ARN.replace("1234abcd", "abcd1234")}, "<ARN>"),
    ],
    ids=["aws-managed", "none", "another"],
)
def test_another_key_fails(
    topic: StubbedTopic, attributes: Dict[str, str], key: str
) -> None:
    """
    :param topic: The check.
    :param attributes: The topic's attributes.
    :param key: What the error says of the topic's key.
    """
    EncryptedTopic(topic).queue(attributes)
    with pytest.raises(AssertionError) as error:
        topic.check.assert_encrypted_with_own_key()
    assert (
        str(error.value)
        == f"{TOPIC} is encrypted with {key}, not with the key of {ALIAS}"
    )


def test_a_key_of_awss_fails(topic: StubbedTopic) -> None:
    """The pool's alias must name a customer managed key."""
    EncryptedTopic(topic).queue({"KmsMasterKeyId": KEY_ARN}, key_manager="AWS")
    with pytest.raises(AssertionError, match=f"The key of {ALIAS} is AWS's"):
        topic.check.assert_encrypted_with_own_key()


@pytest.mark.parametrize("actions", [[], ["callers-topic"]], ids=["none", "another"])
def test_an_alarm_without_the_topic_fails(
    topic: StubbedTopic, actions: List[str]
) -> None:
    """
    :param topic: The check.
    :param actions: The names of the topics that the alarm notifies.
    """
    EncryptedTopic(topic).queue({"KmsMasterKeyId": KEY_ARN}, actions=actions)
    with pytest.raises(AssertionError, match=f"{ALARM} has 0 actions on {TOPIC}"):
        topic.check.assert_encrypted_with_own_key()
