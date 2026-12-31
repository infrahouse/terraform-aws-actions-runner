"""
What the live tests' checks of the alarms topic let through, and what they refuse, without AWS (issue #135).
"""

import json
import logging
from datetime import datetime, timedelta, timezone
from itertools import count
from typing import Any, Dict, List, Optional, Tuple
from uuid import UUID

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


class Identifiers:
    """
    What the check asks for, and makes up.
    """

    @staticmethod
    def topic_arn(name: str) -> str:
        """
        :param name: A topic's name.
        :return: Its ARN.
        """
        return f"arn:aws:sns:{REGION}:{ACCOUNT}:{name}"

    @staticmethod
    def reason(check: int) -> str:
        """
        :param check: The number of a call of the check, from 1.
        :return: The reason that this call sets the alarm for.
        """
        return AlarmsTopic.REASON.format(check_id=UUID(int=check))


class History:
    """
    The ``HistoryData`` of an alarm's actions, with the fields that CloudWatch gives it.
    """

    @classmethod
    def action(
        cls,
        state: str,
        topic: str = TOPIC,
        error: Optional[str] = None,
        reason: str = Identifiers.reason(1),
    ) -> str:
        """
        :param state: The action's state.
        :param topic: The name of the topic it notifies.
        :param error: Why it failed.
        :param reason: Why the alarm changed its state.
        :return: The action's data.
        """
        return json.dumps(
            {
                "actionState": state,
                # The same for all: the check must not tell a change of state by its time alone.
                "stateUpdateTimestamp": 1798677283835,
                "notificationResource": Identifiers.topic_arn(topic),
                "publishedMessage": (
                    cls._message(reason) if state == "Succeeded" else None
                ),
                "error": error,
                "muteWindowEndTimestamp": None,
            }
        )

    @staticmethod
    def changed(action: str, without: Tuple[str, ...] = (), **fields: Any) -> str:
        """
        :param action: An action's data.
        :param without: The fields that it loses.
        :param fields: The fields that get another value.
        :return: The action's data after that.
        """
        data = {**json.loads(action), **fields}
        return json.dumps({key: data[key] for key in data if key not in without})

    @staticmethod
    def _message(reason: str) -> str:
        """
        :param reason: Why the alarm changed its state.
        :return: The message that the action published.
        """
        message = {
            "AlarmName": ALARM,
            "AWSAccountId": ACCOUNT,
            "NewStateValue": "ALARM",
            "NewStateReason": reason,
            "OldStateValue": "OK",
        }
        return json.dumps({"default": json.dumps(message)})


SUCCEEDED = History.action("Succeeded")
FAILED = History.action("Failed", error=NO_KEY_ACCESS)
# For a change of the alarm's state that isn't the check's.
OTHER_SUCCEEDED = History.action("Succeeded", reason="Threshold Crossed")
# CloudWatch documents an action's data as a string and no more. By name: data that the check doesn't know, and what it
# says of it.
UNKNOWN: Dict[str, Tuple[Optional[str], str]] = {
    "unknown-state": (
        History.changed(SUCCEEDED, actionState="Muted"),
        f"Muted on {TOPIC}",
    ),
    "no-state": (
        History.changed(SUCCEEDED, without=("actionState",)),
        f"no actionState on {TOPIC}",
    ),
    "no-resource": (
        History.changed(SUCCEEDED, without=("notificationResource",)),
        "Succeeded on a resource that the history does not name",
    ),
    "resource-of-another-type": (
        History.changed(SUCCEEDED, notificationResource=[]),
        "Succeeded on a resource that the history does not name",
    ),
    "account-in-the-resource": (
        History.changed(SUCCEEDED, notificationResource=f"account {ACCOUNT}"),
        "Succeeded on account <account>",
    ),
    "no-message": (
        History.changed(SUCCEEDED, without=("publishedMessage",)),
        f"Succeeded on {TOPIC} without a readable NewStateReason",
    ),
    "null-message": (
        History.changed(SUCCEEDED, publishedMessage=None),
        f"Succeeded on {TOPIC} without a readable NewStateReason",
    ),
    "message-not-json": (
        History.changed(SUCCEEDED, publishedMessage="ALARM"),
        f"Succeeded on {TOPIC} without a readable NewStateReason",
    ),
    "message-without-default": (
        History.changed(SUCCEEDED, publishedMessage='{"email": "ALARM"}'),
        f"Succeeded on {TOPIC} without a readable NewStateReason",
    ),
    "message-without-reason": (
        History.changed(SUCCEEDED, publishedMessage='{"default": "{}"}'),
        f"Succeeded on {TOPIC} without a readable NewStateReason",
    ),
    "message-not-an-object": (
        History.changed(SUCCEEDED, publishedMessage='{"default": "[]"}'),
        f"Succeeded on {TOPIC} without a readable NewStateReason",
    ),
    "cut-off": (SUCCEEDED[:200], "unreadable data of 200 characters"),
    "not-json": ("Something", "unreadable data of 9 characters"),
    "not-an-object": ("[]", "unreadable data of 2 characters"),
    "no-data": (None, "no data"),
}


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

    :param monkeypatch: Pytest's patches, for the clock and the IDs of the check's calls.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.clock = Clock()
        monkeypatch.setattr(alarms_topic, "monotonic", self.clock.monotonic)
        monkeypatch.setattr(alarms_topic, "sleep", self.clock.sleep)
        ids = count(1)
        monkeypatch.setattr(alarms_topic, "uuid4", lambda: UUID(int=next(ids)))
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

    def history(
        self, *actions: Optional[str], token: str = "", next_token: str = ""
    ) -> None:
        """
        Queue one page of the alarm's history.

        :param actions: The ``HistoryData`` of its actions. None for an action without any.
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
                        **({} if data is None else {"HistoryData": data}),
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

    def set_to_alarm(self, *before: Optional[str], check: int = 1) -> None:
        """
        Expect the alarm to be set to ``OK``, its history to be read, and the alarm to be set to ``ALARM``.

        :param before: The ``HistoryData`` of the actions that the history has by then.
        :param check: The number of the check's call.
        """
        self.set_to_ok(*before)
        self._set_state("ALARM", Identifiers.reason(check))

    def set_to_ok(self, *before: Optional[str]) -> None:
        """
        Expect the alarm to be set to ``OK``, and its history to be read.

        :param before: The ``HistoryData`` of the actions that the history has by then.
        """
        self._set_state("OK", ANY)
        self.history(*before)

    def _set_state(self, state: str, reason: Any) -> None:
        """
        Expect the alarm to be set to a state.

        :param state: The state.
        :param reason: The reason.
        """
        self.cloudwatch.add_response(
            "set_alarm_state",
            {},
            {"AlarmName": ALARM, "StateValue": state, "StateReason": reason},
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


@pytest.mark.parametrize(
    "action, message",
    [
        (
            History.changed(FAILED, without=("error",)),
            f"the action on {TOPIC} failed: the history has no reason",
        ),
        (
            History.changed(FAILED, error=None),
            f"the action on {TOPIC} failed: the history has no reason",
        ),
        (
            History.changed(FAILED, without=("notificationResource",)),
            f"the action on a resource that the history does not name failed: {NO_KEY_ACCESS}",
        ),
        (
            '{"actionState": "Failed"}',
            "the action on a resource that the history does not name failed: the history has no reason",
        ),
        # Cut off, it still says that the action failed.
        (
            FAILED[:60],
            "the action on a resource that the history does not name failed: the history has no reason",
        ),
    ],
    ids=["no-error", "null-error", "no-resource", "state-only", "cut-off"],
)
def test_a_failed_action_fails_at_once_with_what_it_has(
    topic: StubbedTopic, action: str, message: str
) -> None:
    """
    A failure needs no other field to count, and the error says which are missing.

    :param topic: The check.
    :param action: The failed action's data.
    :param message: What the error says of it.
    """
    topic.set_to_alarm()
    topic.history(SUCCEEDED, action)
    with pytest.raises(AssertionError) as error:
        topic.check.assert_alarm_publishes()
    assert str(error.value) == f"{ALARM}: {message}"
    assert topic.clock.now == 0


def test_the_name_of_a_resource_has_no_account(topic: StubbedTopic) -> None:
    """What isn't an ARN as usual can have the account in the part that the error names."""
    topic.set_to_alarm()
    topic.history(
        History.changed(FAILED, notificationResource=f"account {ACCOUNT}'s topic")
    )
    with pytest.raises(AssertionError) as error:
        topic.check.assert_alarm_publishes()
    assert str(error.value) == (
        f"{ALARM}: the action on account <account>'s topic failed: {NO_KEY_ACCESS}"
    )


def test_a_failed_action_on_another_topic_fails(topic: StubbedTopic) -> None:
    """The alarm must have no failed action at all."""
    topic.set_to_alarm()
    topic.history(SUCCEEDED, History.action("Failed", "another-topic", NO_KEY_ACCESS))
    with pytest.raises(AssertionError, match="the action on another-topic failed"):
        topic.check.assert_alarm_publishes()


def test_a_failed_action_on_the_second_page_fails(topic: StubbedTopic) -> None:
    """The check reads the whole history."""
    topic.set_to_alarm()
    topic.history(SUCCEEDED, next_token="more")
    topic.history(FAILED, token="more")
    with pytest.raises(AssertionError, match="failed"):
        topic.check.assert_alarm_publishes()


def test_each_call_of_the_check_needs_its_own_success(topic: StubbedTopic) -> None:
    """A second call isn't content with the first one's success."""
    second = History.action("Succeeded", reason=Identifiers.reason(2))
    topic.set_to_alarm()
    topic.history(SUCCEEDED)
    topic.set_to_alarm(SUCCEEDED, check=2)
    topic.history(SUCCEEDED)
    topic.history(second, SUCCEEDED)
    topic.check.assert_alarm_publishes()
    topic.check.assert_alarm_publishes()
    topic.assert_all_read()
    assert topic.clock.now == AlarmsTopic.POLL_SECONDS


def test_a_failure_before_the_alarm_is_set_fails(topic: StubbedTopic) -> None:
    """
    A notification that was lost before the check is lost all the same. The check fails at its first read, and doesn't
    set the alarm to ``ALARM`` any more.
    """
    topic.set_to_ok(FAILED)
    with pytest.raises(AssertionError, match=f"failed: {NO_KEY_ACCESS}"):
        topic.check.assert_alarm_publishes()
    topic.assert_all_read()


def test_a_late_success_of_another_change_hides_no_failure(topic: StubbedTopic) -> None:
    """
    The history gets the success of an earlier change after the check's first read, as from before the topic's key
    changed, and then the failure of the check's own.
    """
    topic.set_to_alarm()
    topic.history(OTHER_SUCCEEDED)
    topic.history(FAILED, OTHER_SUCCEEDED)
    with pytest.raises(AssertionError, match=f"failed: {NO_KEY_ACCESS}"):
        topic.check.assert_alarm_publishes()
    topic.assert_all_read()


@pytest.mark.parametrize(
    "before, actions, seen",
    [
        ((), (), "[]"),
        # As on a topic whose key was changed after the alarm had published.
        ((OTHER_SUCCEEDED,), (OTHER_SUCCEEDED,), f"['Succeeded on {TOPIC}']"),
        ((), (OTHER_SUCCEEDED,), f"['Succeeded on {TOPIC}']"),
        # An earlier change's action, which was still under way at the first read.
        (
            (History.action("InProgress"),),
            (OTHER_SUCCEEDED,),
            f"['Succeeded on {TOPIC}']",
        ),
        (
            (),
            (History.action("Succeeded", "another-topic"),),
            "['Succeeded on another-topic']",
        ),
        ((), (History.action("InProgress"),), f"['InProgress on {TOPIC}']"),
    ],
    ids=[
        "none",
        "an-old-one",
        "a-late-old-one",
        "an-old-one-in-progress",
        "another-topic",
        "neither-state",
    ],
)
def test_no_published_notification_fails_at_the_deadline(
    topic: StubbedTopic, before: Tuple[str, ...], actions: Tuple[str, ...], seen: str
) -> None:
    """
    Without a successful action for its own change of state on the topic, the check reads until its deadline and then
    says what it saw.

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
        f"{ALARM} didn't publish this check's change of state to {TOPIC} in {AlarmsTopic.TIMEOUT} s. "
        f"Its history has {seen}"
    )


@pytest.mark.parametrize(
    "action", [data for data, _ in UNKNOWN.values()], ids=list(UNKNOWN)
)
def test_unknown_data_does_not_end_the_check(
    topic: StubbedTopic, action: Optional[str]
) -> None:
    """
    The check passes on its own success, whatever else the history has, from before it or not.

    :param topic: The check.
    :param action: The other action's data.
    """
    topic.set_to_alarm(action)
    topic.history(action)
    topic.history(action, SUCCEEDED)
    topic.check.assert_alarm_publishes()
    topic.assert_all_read()
    assert topic.clock.now == AlarmsTopic.POLL_SECONDS


@pytest.mark.parametrize("action, seen", UNKNOWN.values(), ids=list(UNKNOWN))
def test_unknown_data_is_no_success(
    topic: StubbedTopic, action: Optional[str], seen: str
) -> None:
    """
    Data that the check doesn't know doesn't pass for its success, and the error at the deadline names it.

    :param topic: The check.
    :param action: The action's data, at every read.
    :param seen: What the error says of it.
    """
    topic.set_to_alarm()
    for _ in range(AlarmsTopic.TIMEOUT // AlarmsTopic.POLL_SECONDS + 1):
        topic.history(action)
    with pytest.raises(AssertionError) as error:
        topic.check.assert_alarm_publishes()
    topic.assert_all_read()
    assert str(error.value).endswith(f" Its history has ['{seen}']")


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
        History.action(
            "Failed",
            error=f"{Identifiers.topic_arn(TOPIC)} of account {ACCOUNT} refused {KEY_ARN}",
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
                        "AlarmActions": [Identifiers.topic_arn(name) for name in names],
                    }
                ]
            },
            {"AlarmNames": [ALARM], "AlarmTypes": ["MetricAlarm"]},
        )
        self._topic.sns.add_response(
            "get_topic_attributes",
            {"Attributes": attributes},
            {"TopicArn": Identifiers.topic_arn(TOPIC)},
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
