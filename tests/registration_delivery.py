"""
Integration checks of how a pool delivers the runner registration token over SSM (SEC-46, slice 3).

The registration Lambda sends a new instance two SSM commands: a key request, then the token encrypted to the key.
These checks count those commands, look at what the delivery left on each runner, simulate the instance role's
policies, and follow a warm-pool instance from its registration before hibernation back into service.

The delivery's commands carry the ciphertext in their parameters. Nothing here logs a command's parameters.
"""

import json
import logging
from time import monotonic, sleep
from typing import Dict, Iterable, List, Optional, Tuple

from infrahouse_core.aws.ec2_instance import EC2Instance

from tests.conftest import IAM_SIMULATION_CONFIG, PoolRunners

LOG = logging.getLogger(__name__)

#: Where the delivery happens on the instance: a ramfs with only the marker left after registration.
DELIVERY_DIR = "/run/gha-registration"
DELIVERY_FS_TYPE = "ramfs"
MARKER_FILE = "registered"

#: What only each of the protocol's two commands runs (infrahouse-core's ``DeliveryProtocol``).
KEY_REQUEST_MARK = "openssl genpkey"
DELIVERY_MARK = "base64 -d"

#: The warm pool's resting states. A warm instance that registered before it hibernated sits in one of them.
WARM_RESTING_STATES = ("Warmed:Hibernated", "Warmed:Stopped", "Warmed:Running")

POLL_SECONDS = 15

#: A caller's policy that grants every secret, as one in ``extra_policies`` could: the simulation adds it to the
#: instance role's own policies.
WILDCARD_SECRETS_POLICY = json.dumps(
    {
        "Version": "2012-10-17",
        "Statement": [
            {"Effect": "Allow", "Action": "secretsmanager:*", "Resource": "*"}
        ],
    }
)


class PoolRegistrationChecks:
    """
    Checks of one pool's registration token delivery, in the test account.

    :param boto3_session: Boto3 session for the test account.
    :param aws_region: The pool's region.
    :param asg_name: The pool's Auto Scaling group.
    :param secret_prefix: The pool's ``registration_token_secret_prefix`` output.
    :param runners: The pool's runners on GitHub, by its label ``installation_id:<id>``. Other test runs register
        runners in the organization at the same time, so a runner is looked up among the pool's runners only.
    """

    def __init__(
        self,
        boto3_session,
        aws_region: str,
        asg_name: str,
        secret_prefix: str,
        runners: PoolRunners,
    ):
        self._session = boto3_session
        self._region = aws_region
        self._asg_name = asg_name
        self._secret_prefix = secret_prefix
        self._runners = runners
        self._autoscaling = boto3_session.client("autoscaling", region_name=aws_region)
        self._ssm = boto3_session.client("ssm", region_name=aws_region)

    # --- Public properties ---

    @property
    def in_service_instance_ids(self) -> List[str]:
        """
        :return: The IDs of the pool's instances that are in service, sorted.
        """
        return sorted(
            instance["InstanceId"]
            for instance in self._group["Instances"]
            if instance["LifecycleState"] == "InService"
        )

    # --- Public methods ---

    def assert_delivery_cleaned_up(self, instance_ids: Iterable[str]) -> None:
        """
        Fail unless each instance's delivery directory is a ramfs holding only the marker: the key and the
        ciphertext are gone after the registration.

        :param instance_ids: The instances to look at. They must have registered.
        :raises AssertionError: If a directory isn't a ramfs, or holds anything else.
        """
        for instance_id in instance_ids:
            exit_code, stdout, stderr = EC2Instance(
                instance_id=instance_id, region=self._region, session=self._session
            ).execute_command(
                f"stat -f -c %T {DELIVERY_DIR} && ls -A {DELIVERY_DIR}",
                send_timeout=300,
            )
            lines = stdout.split()
            LOG.info("%s: %s holds %s", instance_id, DELIVERY_DIR, lines)
            assert exit_code == 0, f"{instance_id}: can't read {DELIVERY_DIR}: {stderr}"
            assert lines == [DELIVERY_FS_TYPE, MARKER_FILE], (
                f"{instance_id}: {DELIVERY_DIR} should be a {DELIVERY_FS_TYPE} with only {MARKER_FILE} in it, "
                f"got {lines}."
            )

    def assert_deliveries(self, instance_id: str, expected: Tuple[int, int]) -> None:
        """
        Fail unless the instance got the expected number of key requests and deliveries.

        :param instance_id: The instance.
        :param expected: Key requests and deliveries.
        :raises AssertionError: If it got another number of either.
        """
        actual = self._deliveries(instance_id)
        LOG.info("%s got %d key request(s) and %d delivery(ies).", instance_id, *actual)
        assert actual == expected, (
            f"{instance_id} got {actual[0]} key request(s) and {actual[1]} delivery(ies), "
            f"expected {expected[0]} and {expected[1]}."
        )

    def assert_instance_role_denies_token_secrets(self, role_arn: str) -> None:
        """
        Fail unless the instance role can neither read nor delete a registration-token secret, even with a caller's
        grant for them; keeps a caller's other grants; and may still do what scale-in protection during a job uses
        (``gha_prerun.sh`` and ``gha_postrun.sh``).

        ``test_data/actions-runner`` passes a caller's grants in ``extra_instance_profile_permissions``, merged into
        the role's policy: one for ``GH-reg-token-*`` secrets, one for an SSM parameter. ``iam:SimulatePrincipalPolicy``
        evaluates every policy of the role, then again with ``WILDCARD_SECRETS_POLICY`` added, as a policy in
        ``extra_policies`` would be. The command history checks show that a job can't read another instance's SSM
        commands either.

        :param role_arn: The instance role.
        :raises AssertionError: If a decision differs.
        """
        account_id = role_arn.split(":")[4]
        instance_id = self.in_service_instance_ids[0]
        token_secret_arn = (
            f"arn:aws:secretsmanager:{self._region}:{account_id}:secret:"
            f"{self._secret_prefix}-{instance_id}-AbCdEf"
        )
        other_secret_arn = f"arn:aws:secretsmanager:{self._region}:{account_id}:secret:not-a-registration-token-AbCdEf"
        parameter_arn = f"arn:aws:ssm:{self._region}:{account_id}:parameter/actions-runner-test/caller-grant"
        asg_arn = self._group["AutoScalingGroupARN"]
        self._assert_decisions(
            role_arn,
            [
                ("secretsmanager:GetSecretValue", token_secret_arn, "explicitDeny"),
                ("secretsmanager:DeleteSecret", token_secret_arn, "explicitDeny"),
                ("secretsmanager:GetSecretValue", other_secret_arn, "implicitDeny"),
                ("ssm:ListCommands", "*", "implicitDeny"),
                ("ssm:ListCommandInvocations", "*", "implicitDeny"),
                ("ssm:GetCommandInvocation", "*", "implicitDeny"),
                ("ssm:GetParameter", parameter_arn, "allowed"),
                ("ec2:DescribeInstances", "*", "allowed"),
                ("autoscaling:DescribeAutoScalingInstances", "*", "allowed"),
                ("autoscaling:SetInstanceProtection", asg_arn, "allowed"),
            ],
        )
        self._assert_decisions(
            role_arn,
            [
                ("secretsmanager:GetSecretValue", token_secret_arn, "explicitDeny"),
                ("secretsmanager:DeleteSecret", token_secret_arn, "explicitDeny"),
                ("secretsmanager:GetSecretValue", other_secret_arn, "allowed"),
                ("autoscaling:SetInstanceProtection", asg_arn, "allowed"),
            ],
            policy_inputs=[WILDCARD_SECRETS_POLICY],
        )

    def assert_no_token_secrets(self) -> None:
        """
        Fail if a secret with the pool's registration-token prefix exists.

        :raises AssertionError: If there is one.
        """
        names = [
            secret["Name"]
            for page in self._session.client("secretsmanager", region_name=self._region)
            .get_paginator("list_secrets")
            .paginate(Filters=[{"Key": "name", "Values": [self._secret_prefix]}])
            for secret in page["SecretList"]
            if secret["Name"].startswith(self._secret_prefix)
        ]
        LOG.info("Secrets named %s*: %s", self._secret_prefix, names)
        assert not names, f"Registration-token secrets exist: {names}"

    def assert_warm_pool_runner_resumes(self, timeout: int = 1800) -> None:
        """
        Fail unless a warm-pool instance registered before it hibernated and comes back into service registered,
        with no second delivery.

        It waits for warm instances that rest in the warm pool with their runner on GitHub, which shows each
        registered while it was ``Warmed:Pending:Wait``, with one key request and one delivery. Then it raises the
        desired capacity by one, so that one of them comes back into service. That runner must be online with the
        runner ID it registered with, have had no new key request or delivery, and keep only the marker. The
        desired capacity is set back afterwards.

        :param timeout: How long to wait for each step, in seconds.
        :raises AssertionError: If a step fails or times out.
        """
        registered = self._wait_for_registered_warm_instances(timeout)
        for instance_id in registered:
            self.assert_deliveries(instance_id, (1, 1))

        group = self._group
        desired, max_size = group["DesiredCapacity"], group["MaxSize"]
        LOG.info(
            "Raising %s's desired capacity from %d to %d, so a warm instance comes back into service.",
            self._asg_name,
            desired,
            desired + 1,
        )
        self._autoscaling.update_auto_scaling_group(
            AutoScalingGroupName=self._asg_name,
            MaxSize=max(max_size, desired + 1),
            DesiredCapacity=desired + 1,
        )
        try:
            instance_id = self._wait_for_in_service(registered, timeout)
            runner = self._wait_for_online_runner(instance_id, timeout)
            assert runner.runner_id == registered[instance_id], (
                f"{instance_id} came back as runner {runner.runner_id}, but it registered as runner "
                f"{registered[instance_id]} before it hibernated: it registered again."
            )
            self.assert_deliveries(instance_id, (1, 1))
            self.assert_delivery_cleaned_up([instance_id])
        finally:
            self._autoscaling.update_auto_scaling_group(
                AutoScalingGroupName=self._asg_name,
                MaxSize=max_size,
                DesiredCapacity=desired,
            )

    # --- Protected properties ---

    @property
    def _group(self) -> dict:
        """
        :return: The Auto Scaling group, as ``DescribeAutoScalingGroups`` describes it now.
        """
        return self._autoscaling.describe_auto_scaling_groups(
            AutoScalingGroupNames=[self._asg_name]
        )["AutoScalingGroups"][0]

    # --- Protected methods ---

    def _assert_decisions(
        self,
        role_arn: str,
        expected: List[Tuple[str, str, str]],
        policy_inputs: Optional[List[str]] = None,
    ) -> None:
        """
        Fail unless ``iam:SimulatePrincipalPolicy`` decides each action on its resource as expected.

        :param role_arn: The role.
        :param expected: Each action, its resource and the decision: ``allowed``, ``explicitDeny`` or
            ``implicitDeny``.
        :param policy_inputs: Policies to evaluate along with the role's own.
        :raises AssertionError: If a decision differs.
        """
        iam_client = self._session.client("iam", config=IAM_SIMULATION_CONFIG)
        for action, resource_arn, decision in expected:
            actual = iam_client.simulate_principal_policy(
                PolicySourceArn=role_arn,
                PolicyInputList=policy_inputs or [],
                ActionNames=[action],
                ResourceArns=[resource_arn],
            )["EvaluationResults"][0]["EvalDecision"]
            context = (
                f" with {len(policy_inputs)} added policies" if policy_inputs else ""
            )
            LOG.info(
                "%s%s: %s on %s: %s", role_arn, context, action, resource_arn, actual
            )
            assert (
                actual == decision
            ), f"Instance role {role_arn}{context}: {action} on {resource_arn} is {actual}, expected {decision}."

    def _deliveries(self, instance_id: str) -> Tuple[int, int]:
        """
        Count the protocol's commands the instance got, by what each command runs, without reading out the rest.

        :param instance_id: The instance.
        :return: Key requests and deliveries.
        """
        scripts = [
            "\n".join(command["Parameters"].get("commands", []))
            for page in self._ssm.get_paginator("list_commands").paginate(
                InstanceId=instance_id
            )
            for command in page["Commands"]
            if command["DocumentName"] == "AWS-RunShellScript"
        ]
        return (
            sum(KEY_REQUEST_MARK in script for script in scripts),
            sum(DELIVERY_MARK in script for script in scripts),
        )

    def _wait_for_in_service(self, instance_ids: Iterable[str], timeout: int) -> str:
        """
        Wait until one of the instances is in service.

        :param instance_ids: The candidates.
        :param timeout: How long to wait, in seconds.
        :return: The instance that is in service.
        :raises AssertionError: On timeout.
        """
        candidates = set(instance_ids)
        deadline = monotonic() + timeout
        while monotonic() < deadline:
            in_service = candidates & set(self.in_service_instance_ids)
            if in_service:
                instance_id = sorted(in_service)[0]
                LOG.info("Warm instance %s is in service.", instance_id)
                return instance_id
            LOG.info(
                "None of the warm instances %s is in service yet.", sorted(candidates)
            )
            sleep(POLL_SECONDS)
        raise AssertionError(
            f"None of the warm instances {sorted(candidates)} came into service in {timeout} seconds."
        )

    def _wait_for_online_runner(self, instance_id: str, timeout: int):
        """
        Wait until the instance's runner is online on GitHub.

        :param instance_id: The instance.
        :param timeout: How long to wait, in seconds.
        :return: The runner.
        :raises AssertionError: On timeout.
        """
        deadline = monotonic() + timeout
        while monotonic() < deadline:
            runner = self._runners.by_instance_id().get(instance_id)
            status = runner.status if runner else None
            if status == "online":
                LOG.info("Runner %s of %s is online.", runner.runner_id, instance_id)
                return runner
            LOG.info("Runner of %s is %s.", instance_id, status)
            sleep(POLL_SECONDS)
        raise AssertionError(
            f"The runner of {instance_id} isn't online after {timeout} seconds."
        )

    def _wait_for_registered_warm_instances(self, timeout: int) -> Dict[str, int]:
        """
        Wait until every instance of the warm pool rests in it, and GitHub lists each one's runner.

        :param timeout: How long to wait, in seconds.
        :return: The runner ID of each warm instance, by instance ID.
        :raises AssertionError: On timeout, or if the pool has no warm pool.
        """
        deadline = monotonic() + timeout
        registered: Dict[str, int] = {}
        while monotonic() < deadline:
            warm = self._autoscaling.describe_warm_pool(
                AutoScalingGroupName=self._asg_name
            )
            assert warm.get(
                "WarmPoolConfiguration"
            ), f"{self._asg_name} has no warm pool."
            states = {
                instance["InstanceId"]: instance["LifecycleState"]
                for instance in warm["Instances"]
            }
            registered = {}
            runners = self._runners.by_instance_id()
            for instance_id, state in states.items():
                runner = runners.get(instance_id)
                if state in WARM_RESTING_STATES and runner is not None:
                    registered[instance_id] = runner.runner_id
            LOG.info("Warm pool: %s; registered: %s", states, sorted(registered))
            if states and len(registered) == len(states):
                return registered
            sleep(POLL_SECONDS)
        raise AssertionError(
            f"The warm pool of {self._asg_name} didn't settle with every instance registered in {timeout} "
            f"seconds; registered: {sorted(registered)}."
        )
