import logging
from concurrent.futures import Future
from datetime import datetime, timezone
from os import environ
from threading import Thread
from typing import Any, Callable, Optional, Tuple, TypeVar

from infrahouse_core.github import (
    GitHubActions,
    GitHubAppTokenSource,
    GitHubAuth,
    GitHubTokenSource,
    KMSSigner,
    PEMSecretSigner,
)

from botocore.config import Config
from botocore.exceptions import ClientError, BotoCoreError
from infrahouse_core.aws import get_secret
from infrahouse_core.aws.asg import ASG
from infrahouse_core.aws.asg_instance import ASGInstance
from infrahouse_core.aws.instance_identity import InstanceIdentityCertificates
from infrahouse_core.exceptions import IHCoreException
from infrahouse_core.registration_token_delivery import (
    IHTokenDeliveryRejected,
    RegistrationTokenSender,
)
import boto3
from github import GithubException
import requests

LOG = logging.getLogger()
LOG.setLevel(level=logging.INFO)
# botocore logs each request's parameters and each response's body at DEBUG, and boto3 its resource calls'
# parameters. The delivery's SendCommand carries the ciphertext in both (SEC-46): their DEBUG records are
# never made, whatever level the root logger is set to.
logging.getLogger("boto3").setLevel(logging.INFO)
logging.getLogger("botocore").setLevel(logging.INFO)

# Module-scope boto3 session: created once at cold start so the ~8 MB
# botocore endpoints.json parse runs during INIT (uncapped CPU) instead of
# inside the handler. Passed explicitly to every ASGInstance / ASG so all
# AWS clients share a single credential chain and endpoint cache.
_session = boto3.Session()
_secretsmanager = _session.client("secretsmanager")
# AWS's certificates for instance identity documents, from infrahouse-core's bundle: parsed once per
# execution environment. The registration hook verifies a new instance's identity with them before it
# gives the instance a registration token (SEC-46).
_certificates = InstanceIdentityCertificates()

HOOK_REGISTRATION = "registration"
HOOK_BOOTSTRAP = "bootstrap"

# The permissions of the installation token, when the function authenticates as a GitHub App.
# It lists the organization's runners (read) and requests runner registration tokens (write):
# both are GitHub's "Self-hosted runners" organization permission.
GITHUB_TOKEN_PERMISSIONS = {"organization_self_hosted_runners": "write"}

# What getting a GitHub token can raise: an AWS error (Secrets Manager, or kms:Sign denied or
# unreachable), a missing secret (IHSecretNotFound), GitHub refusing the JWT or the token
# request (GithubException), an HTTP or network error in the App's installation lookup, or no
# installation of the App in the organization (RuntimeError).
GITHUB_TOKEN_ERRORS = (
    ClientError,
    BotoCoreError,
    IHCoreException,
    GithubException,
    requests.RequestException,
    RuntimeError,
    TimeoutError,
)

# The registration token goes to a new instance over SSM (SEC-46), within three deadlines: the registration
# hook's heartbeat timeout, the invocation's own (allowed_drain_time), and the instance's wait for the token.
# The hook fired at the lifecycle event's time: EventBridge may deliver the event late, or retry it.
#
# The registration hook's heartbeat timeout, as main.tf sets it (the provider replaces the group to change it).
HOOK_HEARTBEAT_TIMEOUT = 300
# How long the instance waits for the token: puppet-code's --registration-token-wait for `ih-github runner
# register`. Puppet may start that wait before the key request has run, so the delivery must land within it
# counted from the hook firing, whichever of the two runs first.
RECEIVER_WAIT_SECONDS = 600
#
# The key request waits for the instance's SSM agent, which may not be online yet when the hook fires, for
# up to this many seconds. The agent answered within 46 seconds of the first try on every instance of the
# integration runs. With the request's run, at most 240 seconds pass between the heartbeats before and after
# it.
KEY_REQUEST_SEND_TIMEOUT = 180
KEY_REQUEST_EXECUTION_TIMEOUT = 60
DELIVERY_SEND_TIMEOUT = 60
DELIVERY_EXECUTION_TIMEOUT = 60
# The longest the Lambda waits for one call to Auto Scaling (a heartbeat, the lifecycle state, completing the
# action) or to GitHub (the GitHub token, a look for the runner, the mint). botocore and infrahouse-core retry a
# call for minutes; past this, the call raises TimeoutError and the action is abandoned. The SSM commands have
# their own timeouts, above.
CALL_SECONDS = 10
# The Auto Scaling client of the heartbeats and completions: one attempt per call, so that nothing sends a write
# again after the Lambda stopped waiting for it, and socket timeouts that end most stalled calls within
# CALL_SECONDS. They don't bound a call's whole time (DNS isn't under them): CALL_SECONDS does.
LIFECYCLE_CLIENT_CONFIG = Config(
    connect_timeout=3, read_timeout=5, retries={"total_max_attempts": 1}
)
# The calls after the key request: a heartbeat, the lifecycle state, a look at GitHub and the mint, then three
# after the delivery at most. After a failed delivery: a look at GitHub, CONTINUE if it lists the runner, and
# ABANDON if it doesn't or CONTINUE fails. After a delivery: CONTINUE, and ABANDON if it fails.
CHECKS_SECONDS = 7 * CALL_SECONDS
# The Lambda's own work between the calls (logging, building the requests, starting the threads) takes
# milliseconds, and no call's limit counts it. After the key request's send, each deadline keeps this much more for
# it: half for the work up to the check before the mint, and half for the work after it, which that check requires.
WORK_SECONDS = 5
# What the invocation keeps after the key request's send: the request's run, the delivery, the checks and the
# Lambda's own work.
DELIVERY_RESERVE_SECONDS = (
    KEY_REQUEST_EXECUTION_TIMEOUT
    + DELIVERY_SEND_TIMEOUT
    + DELIVERY_EXECUTION_TIMEOUT
    + CHECKS_SECONDS
    + WORK_SECONDS
)
# What the instance's wait keeps after the key request's send: the request's run, a heartbeat, the lifecycle
# state, a look at GitHub, the mint, the delivery and the Lambda's own work. Completing the action may come after
# the delivery lands.
RECEIVER_RESERVE_SECONDS = (
    KEY_REQUEST_EXECUTION_TIMEOUT
    + 4 * CALL_SECONDS
    + DELIVERY_SEND_TIMEOUT
    + DELIVERY_EXECUTION_TIMEOUT
    + WORK_SECONDS
)
# Less time than this to wait for the SSM agent fails at once, with ABANDON, instead of waiting for
# an agent that a shorter wait won't see online.
MIN_KEY_REQUEST_SEND_TIMEOUT = 30
# allowed_drain_time's documented minimum, decided on SEC-46: the key request's longest wait and the calls after
# it, without the Lambda's own work. There the key request waits up to WORK_SECONDS less for the SSM agent.
MIN_LAMBDA_TIMEOUT = KEY_REQUEST_SEND_TIMEOUT + DELIVERY_RESERVE_SECONDS - WORK_SECONDS

# What the registration of an instance can raise: a delivery step refused or failed
# (IHTokenDelivery*, an IHCoreException), an instance Auto Scaling no longer lists (IHASGInstanceNotFound, an
# IHCoreException too), an SSM, Auto Scaling or Secrets Manager error, a GitHub error, a GitHub response
# without a token or a function ARN that isn't a Lambda's (ValueError), an instance that is terminated
# (RuntimeError, from the SSM command), or a timeout. Each completes the action, with CONTINUE if GitHub lists the
# runner by then and with ABANDON if not, and is re-raised.
REGISTRATION_ERRORS = (
    IHCoreException,
    ClientError,
    BotoCoreError,
    GithubException,
    requests.RequestException,
    RuntimeError,
    TimeoutError,
    ValueError,
)

T = TypeVar("T")


class TimeLimitedCall:  # pylint: disable=too-few-public-methods
    """
    Run a call in a worker thread, and wait for it at most ``seconds``.

    The registration hook's deadlines need every call to Auto Scaling and GitHub to end in time, and botocore and
    infrahouse-core retry a call for minutes. Past the limit the caller gets ``TimeoutError``. The worker thread
    finishes on its own, and what the call returns then is dropped: a registration token minted that late is never
    delivered, and GitHub expires it unused. A heartbeat or a completion may still reach Auto Scaling then:
    :class:`LifecycleAction` says what follows. The SSM commands stay in the caller's thread: infrahouse-core
    bounds them with SIGALRM, which only the main thread gets.

    :param seconds: The time limit.
    """

    def __init__(self, seconds: float):
        self._seconds = seconds

    def run(self, what: str, call: Callable[[], T]) -> T:
        """
        Run the call, and wait for it at most the time limit.

        :param what: What the call does, for the timeout's message.
        :param call: The call.
        :return: What the call returns.
        :raises TimeoutError: When the call doesn't end within the limit.
        :raises Exception: What the call raises.
        """
        future: Future = Future()
        Thread(target=self._work, args=(future, call), name=what, daemon=True).start()
        try:
            return future.result(timeout=self._seconds)
        except TimeoutError:
            if future.done():
                # The call itself raised TimeoutError.
                raise
        raise TimeoutError(f"{what} took more than {self._seconds} seconds.")

    @staticmethod
    def _work(future: Future, call: Callable[[], Any]) -> None:
        """
        Run the call in the worker thread, and hand its result or its exception to the caller's thread.

        :param future: Where the caller's thread waits for the outcome.
        :param call: The call.
        """
        try:
            future.set_result(call())
        except Exception as err:  # pylint: disable=broad-exception-caught
            # Not handled here: the caller's thread re-raises it from future.result().
            future.set_exception(err)


class LifecycleAction:
    """
    One lifecycle action of an instance, as its lifecycle event names it: its heartbeats and its completion (SEC-46).

    Each call carries the event's ``LifecycleActionToken``, so it is for this action only. Auto Scaling refuses the
    token of an action that is over, even while the instance has a newer action pending on the same hook
    (infrahouse/infrahouse-core#185). An instance in a warm pool gets a launch action when it launches into the
    pool and another when it leaves it: a late or duplicate invocation for the first can't heartbeat, continue or
    abandon the second.

    Each call goes to Auto Scaling once (``LIFECYCLE_CLIENT_CONFIG``), and the Lambda waits for it at most
    ``CALL_SECONDS``. A call that got no answer in time may still reach Auto Scaling, but only once. Auto Scaling
    completes an action once, so of a late ``CONTINUE`` and the ``ABANDON`` sent after it, whichever arrives first
    completes the action, and Auto Scaling refuses the other. ``ABANDON``'s answer tells which.

    :param asg_name: The name of the instance's Auto Scaling group, from the lifecycle event.
    :param hook_name: The lifecycle hook's name.
    :param instance_id: The instance's ID.
    :param lifecycle_action_token: The action's token, from the lifecycle event.
    :param session: The boto3 session for the Auto Scaling client.
    """

    def __init__(  # pylint: disable=too-many-arguments
        self,
        asg_name: str,
        hook_name: str,
        instance_id: str,
        lifecycle_action_token: str,
        session: boto3.Session,
    ):
        self.hook_name = hook_name
        self.instance_id = instance_id
        self._lifecycle_action_token = lifecycle_action_token
        self._asg = ASG(
            asg_name=asg_name, session=session, client_config=LIFECYCLE_CLIENT_CONFIG
        )
        self._call = TimeLimitedCall(CALL_SECONDS)

    # --- Public methods ---

    def abandon(self) -> bool:
        """
        Complete the action with ``ABANDON``.

        :return: True when Auto Scaling abandoned the action. False when it refused because the action is over
            already: completed (by a ``CONTINUE`` that got no answer in time, or by another invocation) or timed
            out. Then there is nothing left to abandon, and the caller raises its own error.
        :raises Exception: What completing the action raised otherwise.
        """
        try:
            self.complete("ABANDON")
        except ClientError as err:
            if not self._is_over(err):
                raise
            LOG.warning(
                "Auto Scaling refused ABANDON of lifecycle hook %s for %s: the action is over already. %s",
                self.hook_name,
                self.instance_id,
                err,
            )
            return False
        return True

    def complete(self, result: str) -> None:
        """
        Complete the action.

        :param result: ``CONTINUE`` or ``ABANDON``.
        """
        self._call.run(
            f"Completing lifecycle hook {self.hook_name} for {self.instance_id} with {result}",
            lambda: self._asg.complete_lifecycle_action(
                hook_name=self.hook_name,
                result=result,
                instance_id=self.instance_id,
                lifecycle_action_token=self._lifecycle_action_token,
            ),
        )
        LOG.info(
            "Lifecycle hook %s for %s is complete with %s.",
            self.hook_name,
            self.instance_id,
            result,
        )

    def record_heartbeat(self) -> None:
        """
        Reset the action's heartbeat timeout.
        """
        self._call.run(
            f"The heartbeat of lifecycle hook {self.hook_name} for {self.instance_id}",
            lambda: self._asg.record_lifecycle_action_heartbeat(
                hook_name=self.hook_name,
                instance_id=self.instance_id,
                lifecycle_action_token=self._lifecycle_action_token,
            ),
        )

    # --- Protected methods ---

    @staticmethod
    def _is_over(err: ClientError) -> bool:
        """
        :return: Whether Auto Scaling refused the call because the action is over: ``ValidationError``,
            "No active Lifecycle Action found with token ...".
        """
        error = err.response.get("Error", {})
        return error.get("Code") == "ValidationError" and (
            "No active Lifecycle Action" in error.get("Message", "")
        )


# One lifecycle action, handled once: its state is what the steps share, and handle() is all a caller needs.
class RegistrationHook:  # pylint: disable=too-few-public-methods,too-many-instance-attributes
    """
    Complete the registration lifecycle action of one instance (SEC-46).

    An instance GitHub doesn't list yet gets its registration token over SSM, through infrahouse-core's
    :class:`RegistrationTokenSender`: the instance makes a key for the delivery, the sender verifies the
    instance's identity document signed by AWS, and the token is encrypted to that key. The token is
    minted only after the key request, the heartbeat, a check that the instance is still waiting in a
    launch hook and a second look at GitHub. It exists only in memory, and no secret is created.

    An instance GitHub lists is back from the warm pool and registered: it gets nothing, and its action
    is completed with ``CONTINUE``.

    A failure completes the action too, after another look at GitHub. If GitHub lists the runner by then, the
    runner registered, whoever delivered its token: another invocation for the same action (EventBridge delivers at
    least once), or this one, when the delivery ran and its result was lost. Nothing tells them apart, and the
    action is completed with ``CONTINUE`` either way. If GitHub doesn't list the runner, it is completed with
    ``ABANDON``. Once this invocation has delivered the token, or found the runner listed at the start, it completes
    the action with ``CONTINUE`` without another look.

    Whenever ``CONTINUE`` fails, the action is completed with ``ABANDON``. If Auto Scaling refuses that ``ABANDON``
    because the action is over, a ``CONTINUE`` that got no answer took, or another invocation for the action
    completed it, unless the hook timed out first. Every completion carries the event's token, and Auto Scaling
    completes an action once: of two invocations for one action, the one that completes it second is refused.
    Every error is re-raised, a refused completion's too, so the invocation fails and the function's error alarm
    fires.

    Every call to Auto Scaling and GitHub ends within ``CALL_SECONDS``, the SSM commands within their timeouts,
    and the budget keeps ``WORK_SECONDS`` for the Lambda's own work between them, so the action is completed,
    ``ABANDON`` included, before the invocation's deadline. The hook fired
    at the lifecycle event's time, and the instance waits for the token ``RECEIVER_WAIT_SECONDS`` from then: the
    key request's wait for the SSM agent leaves the rest of the delivery its time within both. Before the token is
    minted, the hook checks that the mint, the delivery and completing the action still fit before the
    invocation's deadline and the hook's heartbeat timeout, and that the delivery lands within the instance's
    wait. If they don't, it abandons the action instead.

    :param asg_instance: The instance the action is for.
    :param action: The lifecycle action, as the lifecycle event names it: completing it needs no lookup that could
        fail first.
    :param event_time: The lifecycle event's ``time``, when the hook fired: ISO 8601, e.g.
        ``2026-12-03T21:00:00Z``.
    :param gha: The organization's runners on GitHub.
    :param context: The Lambda context: the time left, and the function's ARN, which gives the account
        and the region the instance must be in.
    :param secret_prefix: The name prefix of the registration-token secrets that module versions before
        this one created.
    :param session: The boto3 session for the AWS clients.
    :param certificates: AWS's certificates for instance identity documents.
    """

    def __init__(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        asg_instance: ASGInstance,
        action: LifecycleAction,
        event_time: str,
        gha: GitHubActions,
        context: Any,
        secret_prefix: str,
        session: boto3.Session,
        certificates: InstanceIdentityCertificates,
    ):
        # Nothing here calls AWS or GitHub, or can fail on the event's values: whatever can fail runs in
        # handle(), which abandons the action when it does.
        self._asg_instance = asg_instance
        self._action = action
        self._event_time = event_time
        self._gha = gha
        self._context = context
        self._secret_prefix = secret_prefix
        self._session = session
        self._certificates = certificates
        self._call = TimeLimitedCall(CALL_SECONDS)
        # Moments as the invocation's time left, set when the delivery starts: when the hook fired, and when its
        # heartbeat timeout last restarted.
        self._fired_left = 0.0
        self._heartbeat_left = 0.0

    # --- Public methods ---

    def handle(self) -> None:
        """
        Deliver the registration token if the instance needs it, and complete the lifecycle action.

        :raises Exception: One of ``REGISTRATION_ERRORS``, after the action is completed: with ``CONTINUE`` when
            GitHub lists the runner, else with ``ABANDON``. When completing it fails, that error, chained to the
            failure before it.
        """
        try:
            listed = self._runner_is_listed()
            if listed:
                LOG.info(
                    "GitHub lists the runner of %s: it is registered and gets no token.",
                    self._instance_id,
                )
            else:
                self._deliver_token()
        except REGISTRATION_ERRORS as err:
            LOG.error("The registration of %s failed: %s", self._instance_id, err)
            self._complete_after_failure()
            raise

        # GitHub listed the runner at the start, or this invocation delivered its token: CONTINUE, with no other
        # look at GitHub.
        self._continue_or_abandon()
        if listed:
            # After the action is complete, so that a failed delete can't hold up a registered runner.
            self._remove_leftover_secret()

    # --- Protected properties ---

    @property
    def _instance_id(self) -> str:
        """
        :return: The ID of the instance the action is for.
        """
        return self._asg_instance.instance_id

    @property
    def _left(self) -> float:
        """
        :return: The time left in the invocation, in seconds.
        """
        return self._context.get_remaining_time_in_millis() / 1000

    @property
    def _receiver_left(self) -> float:
        """
        :return: The time left before the instance stops waiting for the token, in seconds.
        """
        return RECEIVER_WAIT_SECONDS - (self._fired_left - self._left)

    # --- Protected methods ---

    def _complete_after_failure(self) -> None:
        """
        After a failure: complete the action with ``CONTINUE`` if GitHub lists the runner now, else with
        ``ABANDON``.

        A runner GitHub lists is registered, whoever delivered its token: this invocation, when the delivery ran and
        its result was lost; another invocation for the same action; or one for the instance's earlier launch into
        the warm pool, when the first look at GitHub failed. Nothing tells them apart. ``CONTINUE`` is right for
        each, and carries the event's token: if another invocation completed the action first, Auto Scaling refuses
        it, and so the ``ABANDON`` after it.

        If GitHub can't be checked, the action is abandoned, and that error propagates. If ``CONTINUE`` fails, as
        :meth:`_continue_or_abandon` says.
        """
        listed = False
        try:
            listed = self._runner_is_listed()
        finally:
            if not listed:
                self._action.abandon()
        if listed:
            LOG.warning(
                "GitHub lists the runner of %s now: it registered. Completing lifecycle hook %s with CONTINUE.",
                self._instance_id,
                self._action.hook_name,
            )
            self._continue_or_abandon()

    def _continue_or_abandon(self) -> None:
        """
        Complete the action with ``CONTINUE``. If that fails, complete it with ``ABANDON`` and raise.

        A ``CONTINUE`` that got no answer may still reach Auto Scaling, and Auto Scaling completes the action once:
        if ``ABANDON`` comes first, the late ``CONTINUE`` is refused; if Auto Scaling refuses ``ABANDON`` because
        the action is over, the ``CONTINUE`` took, unless another invocation for the action completed it or the
        hook timed out first. Either way, ``CONTINUE``'s error propagates. If ``ABANDON`` fails otherwise, its
        error propagates, chained to the first.

        :raises Exception: One of ``REGISTRATION_ERRORS``.
        """
        try:
            self._action.complete("CONTINUE")
        except REGISTRATION_ERRORS as err:
            LOG.error(
                "Couldn't complete lifecycle hook %s for %s with CONTINUE: %s. Abandoning it.",
                self._action.hook_name,
                self._instance_id,
                err,
            )
            if not self._action.abandon() and not isinstance(err, ClientError):
                # Auto Scaling didn't refuse CONTINUE, and refused ABANDON.
                LOG.warning(
                    "CONTINUE for %s got no answer, and the action is over: CONTINUE took, unless another "
                    "invocation completed the action or lifecycle hook %s timed out first.",
                    self._instance_id,
                    self._action.hook_name,
                )
            raise

    def _deliver_token(self) -> None:
        """
        Deliver a new registration token to the instance, in the order the sender requires.

        :raises IHTokenDeliveryRejected: When the instance's reply or state fails a check, or GitHub
            lists the runner by the time the token would be minted.
        """
        account_id, region = self._account_and_region(
            self._context.invoked_function_arn
        )
        sender = RegistrationTokenSender(
            self._asg_instance,
            account_id,
            region,
            certificates=self._certificates,
        )
        self._start_clock()
        # An event too late for the delivery to land within the instance's wait, or too little time left in the
        # invocation, abandons the action now, before the heartbeat.
        self._key_request_send_timeout()
        # The key request may take minutes: it gets a whole heartbeat timeout, and the delivery another. Its wait
        # for the SSM agent comes from the time left after the heartbeat, so the rest keeps its whole reserve.
        self._record_heartbeat()
        sender.request_key(
            send_timeout=self._key_request_send_timeout(),
            execution_timeout=KEY_REQUEST_EXECUTION_TIMEOUT,
        )
        self._record_heartbeat()
        sender.ensure_pending_wait(self._lifecycle_state())
        if self._runner_is_listed():
            raise IHTokenDeliveryRejected(
                f"GitHub lists the runner of {self._instance_id} now: it gets no token."
            )
        self._ensure_time_to_deliver()
        # The token is minted here and lives only in this call.
        sender.deliver(
            self._registration_token(),
            send_timeout=DELIVERY_SEND_TIMEOUT,
            execution_timeout=DELIVERY_EXECUTION_TIMEOUT,
        )

    def _ensure_time_to_deliver(self) -> None:
        """
        Before the token is minted: make sure the mint, the delivery and completing the action end in time.

        The mint, the delivery and the most completing the action takes must end before the invocation's
        deadline: after a failed delivery, a look at GitHub, ``CONTINUE`` and an ``ABANDON`` after it. The mint,
        the delivery, a look at GitHub and ``CONTINUE`` must end before the hook's heartbeat timeout, and the
        delivery must land within the instance's wait for the token, counted from the lifecycle event's time. Each
        deadline also keeps half of ``WORK_SECONDS`` for the Lambda's own work after this check.

        :raises TimeoutError: When one of them doesn't. Nothing is minted, and the action is abandoned in
            the time left.
        """
        delivery = DELIVERY_SEND_TIMEOUT + DELIVERY_EXECUTION_TIMEOUT
        work = WORK_SECONDS / 2
        left = self._left
        hook_left = HOOK_HEARTBEAT_TIMEOUT - (self._heartbeat_left - left)
        receiver_left = self._receiver_left
        if (
            left < CALL_SECONDS + delivery + 3 * CALL_SECONDS + work
            or hook_left < CALL_SECONDS + delivery + 2 * CALL_SECONDS + work
            or receiver_left < CALL_SECONDS + delivery + work
        ):
            raise TimeoutError(
                f"Too little time is left to deliver the registration token to {self._instance_id}: "
                f"{left:.0f} seconds in the invocation, {hook_left:.0f} before the lifecycle hook times out, "
                f"and {receiver_left:.0f} before the instance stops waiting for the token."
            )

    def _key_request_send_timeout(self) -> int:
        """
        :return: How long the key request may wait for the instance's SSM agent: up to
            ``KEY_REQUEST_SEND_TIMEOUT``, leaving ``DELIVERY_RESERVE_SECONDS`` of the time left in the invocation
            and ``RECEIVER_RESERVE_SECONDS`` of the instance's wait for the token.
        :raises TimeoutError: When that's under ``MIN_KEY_REQUEST_SEND_TIMEOUT`` seconds.
        """
        remaining = int(self._left)
        receiver_left = int(self._receiver_left)
        if remaining - DELIVERY_RESERVE_SECONDS < MIN_KEY_REQUEST_SEND_TIMEOUT:
            raise TimeoutError(
                f"{remaining} seconds are left to deliver the registration token to {self._instance_id}: "
                f"too few to wait {MIN_KEY_REQUEST_SEND_TIMEOUT} for its SSM agent and keep "
                f"{DELIVERY_RESERVE_SECONDS} for the rest. Set allowed_drain_time, the registration "
                f"Lambda's timeout, to {MIN_LAMBDA_TIMEOUT} or more."
            )
        if receiver_left - RECEIVER_RESERVE_SECONDS < MIN_KEY_REQUEST_SEND_TIMEOUT:
            raise TimeoutError(
                f"{self._instance_id} stops waiting for its registration token in {receiver_left} seconds, "
                f"{RECEIVER_WAIT_SECONDS} after the lifecycle event's time ({self._event_time}): too few to wait "
                f"{MIN_KEY_REQUEST_SEND_TIMEOUT} for its SSM agent and keep {RECEIVER_RESERVE_SECONDS} for the "
                f"rest. The event came too late."
            )
        return min(
            KEY_REQUEST_SEND_TIMEOUT,
            remaining - DELIVERY_RESERVE_SECONDS,
            receiver_left - RECEIVER_RESERVE_SECONDS,
        )

    def _lifecycle_state(self) -> str:
        """
        :return: The instance's lifecycle state, read now: from a new ASGInstance, not from the cache of one
            made before the key request.
        :raises IHASGInstanceNotFound: When Auto Scaling lists no such instance now.
        """
        return self._call.run(
            f"Reading the lifecycle state of {self._instance_id}",
            lambda: ASGInstance(
                instance_id=self._instance_id, session=self._session
            ).lifecycle_state,
        )

    def _start_clock(self) -> None:
        """
        Place the hook's firing, the lifecycle event's time, on the invocation's clock: as the time left in the
        invocation. The hook's heartbeat timeout runs from then until the first heartbeat.

        :raises ValueError: When the event's time isn't an ISO 8601 time with its zone.
        """
        fired_at = datetime.fromisoformat(self._event_time)
        if fired_at.tzinfo is None:
            raise ValueError(
                f"The lifecycle event's time has no zone: {self._event_time!r}"
            )
        # A time ahead of the function's clock counts as now: the deadlines err early.
        age = max(0.0, (_utcnow() - fired_at).total_seconds())
        self._fired_left = self._left + age
        self._heartbeat_left = self._fired_left

    def _record_heartbeat(self) -> None:
        """
        Reset the lifecycle hook's heartbeat timeout.

        The timeout counts from the call's start: Auto Scaling resets it no earlier.
        """
        self._heartbeat_left = self._left
        self._action.record_heartbeat()

    def _registration_token(self) -> str:
        """
        :return: A new registration token from GitHub. Only the caller holds it.
        :raises ValueError: When GitHub's response holds no token, or one that isn't a non-empty string. The
            message has nothing of the response.
        """
        try:
            token = self._call.run(
                f"Minting a registration token for {self._instance_id}",
                lambda: self._gha.registration_token,
            )
        except (KeyError, TypeError) as err:
            raise ValueError(
                "GitHub's response to the registration token request holds no token."
            ) from err
        # The sender encrypts token.encode(): anything but a string would raise AttributeError there, which no
        # handler expects, and the action wouldn't be abandoned.
        if not isinstance(token, str) or not token:
            raise ValueError(
                "GitHub's response to the registration token request holds no usable token: "
                "it isn't a non-empty string."
            )
        return token

    def _remove_leftover_secret(self) -> None:
        """
        Delete the registration-token secret that a module version before this one created for the
        instance, if it is there.
        """
        self._call.run(
            f"Deleting the leftover registration-token secret of {self._instance_id}",
            lambda: self._gha.ensure_registration_token(
                f"{self._secret_prefix}-{self._instance_id}", present=False
            ),
        )

    def _runner_is_listed(self) -> bool:
        """
        :return: Whether GitHub lists a runner with the label ``instance_id:<instance id>``.
        """
        return self._call.run(
            f"Looking for the runner of {self._instance_id} on GitHub",
            lambda: self._gha.find_runner_by_label(f"instance_id:{self._instance_id}")
            is not None,
        )

    @staticmethod
    def _account_and_region(function_arn: str) -> Tuple[str, str]:
        """
        Return the account and the region of a Lambda function.

        :param function_arn: The function's ARN, ``arn:<partition>:lambda:<region>:<account>:function:<name>``.
        :return: The account ID and the region.
        :raises ValueError: When the ARN isn't a Lambda function's.
        """
        parts = function_arn.split(":")
        if len(parts) < 7 or parts[2] != "lambda" or parts[5] != "function":
            raise ValueError(f"Not a Lambda function ARN: {function_arn!r}")
        return parts[4], parts[3]


def _utcnow() -> datetime:
    """
    :return: The time now, in UTC. A function of its own, so that a test can set the clock.
    """
    return datetime.now(timezone.utc)


def _build_token_source(secret_type: str) -> Optional[GitHubTokenSource]:
    """
    Build the GitHub App token source that lasts for the life of the execution environment.

    Only ``kms`` mode has one: the KMS signer holds no key, so a warm function reuses it and
    its KMS client. A PEM signer keeps the PEM it reads for its own life, so in ``pem`` mode
    ``_pem_token_source`` builds a source per token, and an updated secret takes effect on
    the next token.

    :param secret_type: ``GITHUB_SECRET_TYPE``: ``token``, ``pem`` or ``kms``.
    :return: The ``kms`` token source, or ``None`` for ``token`` and ``pem``.
    :raises ValueError: If the credential type is unknown.
    """
    if secret_type == "kms":
        return GitHubAppTokenSource(
            int(environ["GH_APP_ID"]),
            KMSSigner(environ["GITHUB_APP_KMS_KEY_ARN"], session=_session),
        )
    if secret_type in ("token", "pem"):
        return None
    raise ValueError(
        f"Unknown GITHUB_SECRET_TYPE {secret_type!r}: expected token, pem or kms."
    )


def _pem_token_source() -> GitHubTokenSource:
    """
    Build a GitHub App token source with a new signer, which reads the PEM secret afresh.

    :return: The token source for one token.
    """
    return GitHubAppTokenSource(
        int(environ["GH_APP_ID"]),
        PEMSecretSigner(environ["GITHUB_SECRET"], session=_session),
    )


_token_source = _build_token_source(environ["GITHUB_SECRET_TYPE"])


def lambda_handler(event, context):
    """
    AWS Lambda function to handle EC2 instance lifecycle events.

    This function processes events related to Auto Scaling Group (ASG) instance lifecycle hooks,
    specifically for registration. It retrieves the instance ID and hook name from the event,
    delivers a GitHub registration token to a new instance over SSM, and completes the lifecycle
    action for the ASG.

    :param event: The event data containing details about the lifecycle hook and instance.
    :type event: dict
    :param context: The context object providing runtime information about the Lambda function.
    :type context: LambdaContext

    :return: None
    """
    LOG.info(f"{event = }")
    hook_name = event["detail"]["LifecycleHookName"]
    LOG.info(f"{hook_name = }")
    asg_instance = ASGInstance(
        instance_id=event["detail"]["EC2InstanceId"], session=_session
    )
    if hook_name == HOOK_REGISTRATION:
        # The group's name from the event, not from the instance's tags: abandoning the action must not
        # depend on an EC2 call that can fail first. The action's token from the event too: every heartbeat
        # and completion is for this action only.
        action = LifecycleAction(
            asg_name=event["detail"]["AutoScalingGroupName"],
            hook_name=hook_name,
            instance_id=asg_instance.instance_id,
            lifecycle_action_token=event["detail"]["LifecycleActionToken"],
            session=_session,
        )
        github_token = _get_github_token_or_abandon(action)
    else:
        github_token = _get_github_token(environ["GITHUB_ORG_NAME"])
    github = GitHubAuth(github_token, environ["GITHUB_ORG_NAME"])
    gha = GitHubActions(github)

    if hook_name == HOOK_REGISTRATION:
        """
        This hook is received either at instance start or when the instance
        comes back from hibernation.

        A new instance gets its registration token over SSM. An instance back from
        hibernation is registered already and gets nothing.
        """
        RegistrationHook(
            asg_instance,
            action,
            event["time"],
            gha,
            context,
            environ["REGISTRATION_TOKEN_SECRET_PREFIX"],
            session=_session,
            certificates=_certificates,
        ).handle()

    elif hook_name == HOOK_BOOTSTRAP:
        """
        This hook is received either at instance start or when the instance
        comes back from hibernation.
        When the instance boots the first time, cloud-init competes the lifecycle
        action after a successful puppet run
        When the instance comes back from the hibernation, it's already registered,
        thus known for the GitHubActions() class.
        """
        wait_timeout = int(environ["LAMBDA_TIMEOUT"])
        _handle_bootstrap_hook(asg_instance, hook_name, gha, wait_timeout=wait_timeout)

    else:
        LOG.info(f"Ignoring hook {hook_name}")


def _get_github_token_or_abandon(action: LifecycleAction) -> str:
    """
    Return a GitHub token for the registration hook, or abandon the instance's lifecycle action.

    Without a token the instance can't register, so the action is completed with ``ABANDON``
    at once instead of waiting out the hook's heartbeat. The error is then re-raised: the
    invocation fails, and the function's error alarm fires.

    :param action: The instance's lifecycle action.
    :return: The GitHub token.
    :raises Exception: What getting the token raised, one of ``GITHUB_TOKEN_ERRORS``.
    """
    try:
        return TimeLimitedCall(CALL_SECONDS).run(
            "Getting a GitHub token",
            lambda: _get_github_token(environ["GITHUB_ORG_NAME"]),
        )
    except GITHUB_TOKEN_ERRORS as err:
        LOG.error(
            "Couldn't get a GitHub token: %s. Abandoning lifecycle hook %s for %s.",
            err,
            action.hook_name,
            action.instance_id,
        )
        action.abandon()
        raise


def _handle_bootstrap_hook(
    asg_instance: ASGInstance, hook_name: str, gha: GitHubActions, wait_timeout=900
):
    instance_id = asg_instance.instance_id
    asg = ASG(asg_name=asg_instance.asg_name, session=_session)
    label = f"instance_id:{instance_id}"
    LOG.info("Looking for runner with label %s.", label)
    runner = gha.find_runner_by_label(label)
    if runner:
        result = "CONTINUE"
        try:
            LOG.info("Found runner %s in GitHub.", runner.name)

        finally:
            asg.complete_lifecycle_action(
                hook_name=hook_name, result=result, instance_id=instance_id
            )
            LOG.info(
                f"Lifecycle hook %s for %s is complete with result %s.",
                hook_name,
                instance_id,
                result,
            )
    else:
        LOG.warning(
            "Couldn't find a runner labeled %s. "
            "It can be OK if the runner is provisioning the first time. "
            "Then, puppet will complete the bootstrap hook.",
            label,
        )


def _get_github_token(org: str) -> str:
    """
    Return a GitHub token for the organization.

    :param org: The GitHub organization.
    :return: The classic token from its secret, or an installation token of the GitHub App
        with ``GITHUB_TOKEN_PERMISSIONS``.
    """
    secret_type = environ["GITHUB_SECRET_TYPE"]
    if secret_type == "token":
        return get_secret(_secretsmanager, environ["GITHUB_SECRET"])
    token_source = _pem_token_source() if secret_type == "pem" else _token_source
    return token_source.installation_token(org, permissions=GITHUB_TOKEN_PERMISSIONS)
