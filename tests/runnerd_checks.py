"""
Integration checks of a runnerd pool (SEC-95), read from AWS.

They look at what Terraform and Auto Scaling made: the host and how it was launched, its launch template, its security
group, what the mode doesn't create, the hooks, the alarms, the user data that SEC-94's Puppet role reads, and the
host's role. And they follow the group: a host that goes into service, and one that takes another's place. What a host
says itself is in tests/runnerd_host.py, what GitHub says in tests/runnerd_job.py, what S3 says of the slot image bucket
in tests/runnerd_bucket.py, and what CloudWatch Logs says of the hosts' log group in tests/runnerd_logs.py.
"""

import base64
import email
import gzip
import json
import logging
import re
import subprocess
from datetime import datetime, timezone
from time import monotonic, sleep
from typing import Any, Dict, Iterable, List, Optional, Tuple, Union
from urllib.parse import unquote

import boto3
import yaml

from tests.conftest import KMS_SIGNING_ALGORITHM, _simulate, iam_simulation_client
from tests.runnerd_host import RunnerdHost

LOG = logging.getLogger(__name__)

POLL_SECONDS = 15
#: How often to look at the group while a host's state changes: the test acts on the first sight of a new one.
STATE_POLL_SECONDS = 5

#: Text of a scaling activity's status message when Spot had no capacity for the group's request.
SPOT_CAPACITY_MARKS = (
    "InsufficientInstanceCapacity",
    "capacity-not-available",
    "UnfulfillableCapacity",
    "MaxSpotInstanceCountExceeded",
    "Spot",
)
#: EC2's reason code for an instance it ended to take its Spot capacity back.
SPOT_RECLAIM_CODE = "Server.SpotInstanceTermination"


class RunnerdInputs:
    """
    What the runnerd tests take from the test account: credentials for a plan, and an image with a large volume.

    :param boto3_session: Session with the test role's credentials.
    :param aws_region: The test's region.
    """

    #: Amazon's images for ECS, whose root volume of 30 GB is larger than that of a host of one small runner. No test
    #: boots one.
    LARGE_IMAGE_OWNER = "amazon"
    LARGE_IMAGE_NAME = "al2023-ami-ecs-hvm-2023.*-kernel-6.1-x86_64"

    def __init__(self, boto3_session: boto3.Session, aws_region: str):
        self._boto3_session = boto3_session
        self._aws_region = aws_region

    # --- Public properties ---

    @property
    def aws_credentials(self) -> Dict[str, str]:
        """
        :return: The test role's credentials, as the environment variables the AWS provider reads.
        """
        credentials = self._boto3_session.get_credentials().get_frozen_credentials()
        environment = {
            "AWS_ACCESS_KEY_ID": credentials.access_key,
            "AWS_SECRET_ACCESS_KEY": credentials.secret_key,
        }
        if credentials.token:
            environment["AWS_SESSION_TOKEN"] = credentials.token
        return environment

    @property
    def large_image(self) -> Tuple[str, int]:
        """
        :return: The ID of the latest of Amazon's images for ECS in the region, and its root volume's size, in GB.
        """
        images = self._boto3_session.client(
            "ec2", region_name=self._aws_region
        ).describe_images(
            Owners=[self.LARGE_IMAGE_OWNER],
            Filters=[
                {"Name": "name", "Values": [self.LARGE_IMAGE_NAME]},
                {"Name": "state", "Values": ["available"]},
            ],
        )[
            "Images"
        ]
        assert images, f"No image named {self.LARGE_IMAGE_NAME} in {self._aws_region}"
        image = max(images, key=lambda image: image["CreationDate"])
        size = next(
            mapping["Ebs"]["VolumeSize"]
            for mapping in image["BlockDeviceMappings"]
            if mapping["DeviceName"] == image["RootDeviceName"]
        )
        LOG.info("%s (%s) has %d GB", image["ImageId"], image["Name"], size)
        return image["ImageId"], size


class RunnerdPoolChecks:
    """
    Checks of one runnerd pool, in the test account.

    :param boto3_session: Boto3 session for the test account.
    :param aws_region: The pool's region.
    :param asg_name: The pool's Auto Scaling group.
    """

    #: The contract with SEC-94's Puppet role: the role's name, the termination hook's, and the facts it reads.
    PUPPET_ROLE = "runnerd_host"
    TERMINATION_HOOK_NAME = "drain"
    #: Canonical's account.
    UBUNTU_OWNER = "099720109477"
    #: The hook a new host completes once its runners listen.
    LAUNCH_HOOK_NAME = "ready"
    #: EC2's limit for user data, before base64.
    USER_DATA_LIMIT = 16384
    FACT_NAMES = {
        "github_org_name",
        "github_app_id",
        "github_app_kms_key_arn",
        "labels",
        "slots",
        "slot_vcpus",
        "slot_memory_gb",
        "slot_disk_gb",
        "slot_image_bucket",
        "packages",
        "apt_repositories",
        "prepull_images",
        "termination_hook_name",
        "asg_name",
        "aws_region",
        "cloudwatch_log_group",
    }
    #: Both hooks' time. A host holds its launch and its end by heartbeats; a dead one's action times out after this.
    HEARTBEAT_TIMEOUT = 1800
    #: AWS's limit for one lifecycle action: 100 heartbeat timeouts, but at most 48 hours.
    GLOBAL_TIMEOUT = 48 * 3600
    #: How long the group's launch activity may take to be Successful once the host is in service. The group has no
    #: warmup, so it is about at once.
    LAUNCH_ACTIVITY_TIMEOUT = 120
    NO_LISTENING_RUNNER_ALARM = "RunnerdNoListeningRunner-{asg_name}"
    HOSTS_BELOW_SIZE_ALARM = "RunnerdHostsBelowSize-{asg_name}"
    #: How long each alarm's condition lasts before it fires, in minutes. A new pool's first host builds the slot
    #: image before it is in service, and the alarm on the hosts must not take that for a host that is late.
    NO_LISTENING_RUNNER_MINUTES = 10
    HOSTS_BELOW_SIZE_MINUTES = 20
    #: The mode-off alarms on the group, none of which a runnerd pool has.
    MODE_OFF_ALARMS = (
        "IdleRunnersTooLow-{asg_name}",
        "IdleRunnersTooHigh-{asg_name}",
        "RunnerRegistrationGap-{asg_name}",
        "WarmPoolEmpty-{asg_name}",
        "ASGAtMax-{asg_name}",
        "ASGSaturatedAtMax-{asg_name}",
    )
    #: The mode-off Lambdas, none of which a runnerd pool has. record_metric stays: it counts the listening runners.
    MODE_OFF_FUNCTIONS = ("{asg_name}_registration", "{asg_name}_deregistration")
    RECORD_METRIC_FUNCTION = "{asg_name}_record_metric"
    #: What the host's role may not do to its own log group.
    LOG_ACTIONS_NOT_GRANTED = (
        "logs:CreateLogGroup",
        "logs:DeleteLogGroup",
        "logs:DeleteLogStream",
        "logs:DeleteRetentionPolicy",
        "logs:DescribeLogStreams",
        "logs:FilterLogEvents",
        "logs:GetLogEvents",
        "logs:PutRetentionPolicy",
        "logs:StartQuery",
    )
    #: Resource types the mode doesn't create, by their Terraform type.
    MODE_OFF_RESOURCE_TYPES = (
        "tls_private_key",
        "aws_key_pair",
        "aws_vpc_security_group_ingress_rule",
        "aws_autoscaling_lifecycle_hook",
    )

    def __init__(self, boto3_session: boto3.Session, aws_region: str, asg_name: str):
        self._asg_name = asg_name
        self._aws_region = aws_region
        self._boto3_session = boto3_session
        self._autoscaling = boto3_session.client("autoscaling", region_name=aws_region)
        self._cloudwatch = boto3_session.client("cloudwatch", region_name=aws_region)
        self._ec2 = boto3_session.client("ec2", region_name=aws_region)
        self._events = boto3_session.client("events", region_name=aws_region)
        self._iam = iam_simulation_client(boto3_session)
        self._lambda = boto3_session.client("lambda", region_name=aws_region)
        self._logs = boto3_session.client("logs", region_name=aws_region)

    # --- Public properties ---

    @property
    def group(self) -> Dict:
        """
        :return: The pool's group, as ``DescribeAutoScalingGroups`` reports it.
        """
        groups = self._autoscaling.describe_auto_scaling_groups(
            AutoScalingGroupNames=[self._asg_name]
        )["AutoScalingGroups"]
        assert groups, f"There is no Auto Scaling group {self._asg_name}"
        return groups[0]

    @property
    def launch_template_data(self) -> Dict:
        """
        :return: The launch template version the group's mixed instances policy names, as EC2 reports it.
        """
        specification = self.group["MixedInstancesPolicy"]["LaunchTemplate"][
            "LaunchTemplateSpecification"
        ]
        return self._ec2.describe_launch_template_versions(
            LaunchTemplateId=specification["LaunchTemplateId"],
            Versions=[specification["Version"]],
        )["LaunchTemplateVersions"][0]["LaunchTemplateData"]

    @property
    def states(self) -> Dict[str, str]:
        """
        :return: The lifecycle state of each of the group's instances, by its ID.
        """
        return {
            instance["InstanceId"]: instance["LifecycleState"]
            for instance in self.group["Instances"]
        }

    # --- Public methods ---

    def assert_alarms(self, topic_arn: str, hosts: int) -> None:
        """
        Fail unless the pool alarms when no runner listens for ten minutes, and when fewer hosts are in service than
        the group's size for twenty minutes, both to the pool's SNS topic.

        record_metric counts the pool's online runners on GitHub with the App's token and publishes the idle ones as
        ``GitHubRunners/IdleRunners``: a listening runner is one online and waiting for a job. The host's role can't
        publish a metric.

        :param topic_arn: The pool's SNS topic, the ``alarm_topic_arn`` output.
        :param hosts: The group's size.
        :raises AssertionError: If an alarm is missing or has other settings.
        """
        listening = self._metric_alarm(
            self.NO_LISTENING_RUNNER_ALARM.format(asg_name=self._asg_name)
        )
        assert (listening["Namespace"], listening["MetricName"]) == (
            "GitHubRunners",
            "IdleRunners",
        ), listening
        assert listening["Dimensions"] == [
            {"Name": "asg_name", "Value": self._asg_name}
        ], listening
        assert (listening["Statistic"], listening["Period"]) == (
            "Maximum",
            60,
        ), listening
        assert (listening["ComparisonOperator"], listening["Threshold"]) == (
            "LessThanThreshold",
            1,
        ), listening
        assert (listening["EvaluationPeriods"], listening["DatapointsToAlarm"]) == (
            self.NO_LISTENING_RUNNER_MINUTES,
            self.NO_LISTENING_RUNNER_MINUTES,
        ), listening
        # No data means nothing counts the runners: as bad as none listening.
        assert listening["TreatMissingData"] == "breaching", listening
        assert topic_arn in listening["AlarmActions"], listening

        below = self._metric_alarm(
            self.HOSTS_BELOW_SIZE_ALARM.format(asg_name=self._asg_name)
        )
        queries = {query["Id"]: query for query in below["Metrics"]}
        assert queries["e1"]["Expression"] == "IF(m_is < m_dc, 1, 0)", below
        assert (
            queries["m_is"]["MetricStat"]["Metric"]["MetricName"]
            == "GroupInServiceInstances"
        ), below
        assert (
            queries["m_dc"]["MetricStat"]["Metric"]["MetricName"]
            == "GroupDesiredCapacity"
        ), below
        for query_id in ("m_is", "m_dc"):
            assert queries[query_id]["MetricStat"]["Metric"]["Dimensions"] == [
                {"Name": "AutoScalingGroupName", "Value": self._asg_name}
            ], below
        assert (below["ComparisonOperator"], below["Threshold"]) == (
            "GreaterThanOrEqualToThreshold",
            1,
        ), below
        for query_id in ("m_is", "m_dc"):
            assert queries[query_id]["MetricStat"]["Period"] == 60, below
        assert (below["EvaluationPeriods"], below["DatapointsToAlarm"]) == (
            self.HOSTS_BELOW_SIZE_MINUTES,
            self.HOSTS_BELOW_SIZE_MINUTES,
        ), below
        # A new group has no datapoint for the minutes before it was there. Counted as breaching, they would fire the
        # alarm at its first real one: twenty real minutes count, and only those.
        assert below["TreatMissingData"] == "notBreaching", below
        assert topic_arn in below["AlarmActions"], below
        assert self.group["DesiredCapacity"] == hosts, self.group

    def assert_canonical_image(self, instance_id: str) -> str:
        """
        Fail unless a host booted an image of Canonical's, by its owner's account, of Ubuntu 24.04.

        :param instance_id: The host.
        :return: The image's ID.
        :raises AssertionError: If it booted another image.
        """
        image_id = self._instance(instance_id)["ImageId"]
        image = self._ec2.describe_images(ImageIds=[image_id])["Images"][0]
        LOG.info("%s boots %s, %s", instance_id, image_id, image["Name"])
        assert image["OwnerId"] == self.UBUNTU_OWNER, image
        assert "ubuntu-noble-24.04-amd64" in image["Name"], image
        return image_id

    def assert_host(self, instance_id: str, root_volume_gb: int) -> None:
        """
        Fail unless EC2 reports the host with nested virtualization, IMDSv2 required with hop limit 1, and an
        encrypted gp3 root volume of the size the module worked out, as the instance runs, not as Terraform's state
        has it.

        :param instance_id: The host.
        :param root_volume_gb: The root volume's size, in GB: the ``runnerd_pool`` output's.
        :raises AssertionError: If the host differs.
        """
        instance = self._instance(instance_id)
        LOG.info(
            "Host %s: CpuOptions %s, MetadataOptions %s",
            instance_id,
            instance.get("CpuOptions"),
            instance.get("MetadataOptions"),
        )
        assert (
            instance.get("CpuOptions", {}).get("NestedVirtualization") == "enabled"
        ), instance.get("CpuOptions")
        metadata = instance["MetadataOptions"]
        assert metadata["HttpTokens"] == "required", metadata
        assert metadata["HttpEndpoint"] == "enabled", metadata
        assert metadata["HttpPutResponseHopLimit"] == 1, metadata

        root_volume_id = next(
            mapping["Ebs"]["VolumeId"]
            for mapping in instance["BlockDeviceMappings"]
            if mapping["DeviceName"] == instance["RootDeviceName"]
        )
        volume = self._ec2.describe_volumes(VolumeIds=[root_volume_id])["Volumes"][0]
        LOG.info(
            "Host %s root volume %s: %s, %s GB, encrypted %s",
            instance_id,
            root_volume_id,
            volume["VolumeType"],
            volume["Size"],
            volume["Encrypted"],
        )
        assert volume["VolumeType"] == "gp3", volume
        assert volume["Size"] == root_volume_gb, volume
        assert volume["Encrypted"] is True, volume

    def assert_hosts_below_size_never_fired(self) -> None:
        """
        Fail if the alarm on hosts below the group's size has fired since it was created, even for a moment: a pool
        whose first host starts in its time, and whose replacement launches before the old host ends, is never short of
        a host for twenty minutes.

        :raises AssertionError: If it fired, or if CloudWatch hasn't evaluated it, which would prove nothing.
        """
        name = self.HOSTS_BELOW_SIZE_ALARM.format(asg_name=self._asg_name)
        changes = [
            (
                item["Timestamp"],
                json.loads(item["HistoryData"])["newState"]["stateValue"],
                item["HistorySummary"],
            )
            for page in self._cloudwatch.get_paginator(
                "describe_alarm_history"
            ).paginate(AlarmName=name, HistoryItemType="StateUpdate")
            for item in page["AlarmHistoryItems"]
        ]
        LOG.info("Alarm %s's changes of state: %s", name, changes)
        fired = [change for change in changes if change[1] == "ALARM"]
        assert not fired, f"{name} fired: {fired}"
        state = self._metric_alarm(name)["StateValue"]
        assert state == "OK", f"{name} is {state}, not OK"

    def assert_launch_hook(self) -> None:
        """
        Fail unless the group has one launch hook, which gives up a host that doesn't complete it.

        :raises AssertionError: If the hook is missing or has other settings.
        """
        hooks = [
            hook
            for hook in self._lifecycle_hooks()
            if hook["LifecycleTransition"] == "autoscaling:EC2_INSTANCE_LAUNCHING"
        ]
        LOG.info("Launch hooks of %s: %s", self._asg_name, hooks)
        assert len(hooks) == 1, f"{self._asg_name} has launch hooks {hooks}"
        hook = hooks[0]
        assert hook["LifecycleHookName"] == self.LAUNCH_HOOK_NAME, hook
        assert hook["HeartbeatTimeout"] == self.HEARTBEAT_TIMEOUT, hook
        assert hook["DefaultResult"] == "ABANDON", hook

    def assert_mode_off_resources_absent(self, state_addresses: Iterable[str]) -> None:
        """
        Fail if the pool has anything only a pool with the mode off has: the registration and deregistration
        Lambdas with their EventBridge rules, log groups and alarms; the warm pool; the idle-runner alarms and
        scaling policies; its launch hooks; the generated key pair; an inbound rule; the gha_runner user data.

        :param state_addresses: Every resource address in the test's Terraform state.
        :raises AssertionError: If any of them exists.
        """
        state_addresses = list(state_addresses)
        leftovers = [
            address
            for address in state_addresses
            if re.search(r"module\.(registration|deregistration)\b", address)
            or any(
                f".{resource_type}." in f".{address}"
                for resource_type in self.MODE_OFF_RESOURCE_TYPES
            )
        ]
        assert (
            not leftovers
        ), f"The runnerd pool's state has mode-off resources: {leftovers}"

        for function_template in self.MODE_OFF_FUNCTIONS:
            function_name = function_template.format(asg_name=self._asg_name)
            assert not self._function_exists(
                function_name
            ), f"Lambda {function_name} exists"
            log_groups = self._logs.describe_log_groups(
                logGroupNamePrefix=f"/aws/lambda/{function_name}"
            )["logGroups"]
            assert not log_groups, f"Log groups of {function_name} exist: {log_groups}"
            alarms = self._cloudwatch.describe_alarms(AlarmNamePrefix=function_name)[
                "MetricAlarms"
            ]
            assert (
                not alarms
            ), f"Alarms of {function_name} exist: {[alarm['AlarmName'] for alarm in alarms]}"
        for alarm_template in self.MODE_OFF_ALARMS:
            alarm_name = alarm_template.format(asg_name=self._asg_name)
            assert not self._cloudwatch.describe_alarms(AlarmNames=[alarm_name])[
                "MetricAlarms"
            ], f"Alarm {alarm_name} exists"

        # Every EventBridge rule of the pool targets record_metric, the one Lambda the mode keeps.
        record_metric = self.RECORD_METRIC_FUNCTION.format(asg_name=self._asg_name)
        assert self._function_exists(
            record_metric
        ), f"Lambda {record_metric} doesn't exist"
        targets = {
            rule["Name"]: [
                target["Arn"]
                for target in self._events.list_targets_by_rule(Rule=rule["Name"])[
                    "Targets"
                ]
            ]
            for rule in self._events.list_rules(NamePrefix=self._asg_name[:38])["Rules"]
        }
        LOG.info("The pool's EventBridge rules and their targets: %s", targets)
        assert (
            targets
        ), f"No EventBridge rule of {self._asg_name}: record_metric must run every minute"
        other_targets = [
            arn
            for arns in targets.values()
            for arn in arns
            if not arn.endswith(f":function:{record_metric}")
        ]
        assert (
            not other_targets
        ), f"EventBridge rules of {self._asg_name} target {other_targets}"

        # As the repository's other callers read it: no key, or an empty one, is no warm pool.
        warm_pool = self._autoscaling.describe_warm_pool(
            AutoScalingGroupName=self._asg_name
        )
        assert not warm_pool.get(
            "WarmPoolConfiguration"
        ), f"{self._asg_name} has a warm pool: {warm_pool}"
        policies = self._autoscaling.describe_policies(
            AutoScalingGroupName=self._asg_name
        )["ScalingPolicies"]
        assert (
            not policies
        ), f"{self._asg_name} has scaling policies: {[p['PolicyName'] for p in policies]}"
        hooks = {hook["LifecycleHookName"] for hook in self._lifecycle_hooks()}
        assert hooks == {
            self.LAUNCH_HOOK_NAME,
            self.TERMINATION_HOOK_NAME,
        }, f"{self._asg_name} has the hooks {hooks}"

        launch_template = self.launch_template_data
        assert (
            "KeyName" not in launch_template
        ), f"The launch template has a key pair: {launch_template['KeyName']}"
        puppet = self._user_data_file(
            launch_template, "/etc/puppetlabs/facter/facts.d/puppet.yaml"
        )
        assert yaml.safe_load(puppet)["puppet_role"] == self.PUPPET_ROLE, puppet
        assert "gha_runner" not in self._user_data(
            launch_template
        ), "The user data is the gha_runner role's"

    def assert_no_inbound_rule(self, instance_id: str) -> None:
        """
        Fail unless every security group of the host has no inbound rule.

        :param instance_id: The host.
        :raises AssertionError: If a group has one.
        """
        group_ids = [
            group["GroupId"] for group in self._instance(instance_id)["SecurityGroups"]
        ]
        assert group_ids, f"Host {instance_id} has no security group"
        rules = self._ec2.describe_security_group_rules(
            Filters=[{"Name": "group-id", "Values": group_ids}]
        )["SecurityGroupRules"]
        inbound = [rule for rule in rules if not rule["IsEgress"]]
        assert (
            not inbound
        ), f"Host {instance_id}'s security groups {group_ids} have inbound rules: {inbound}"

    def assert_role(
        self,
        role_arn: str,
        key_arn: str,
        pem_secret_arn: str,
        token_secret_prefix: str,
        bucket: str,
        log_group: str,
    ) -> None:
        """
        Fail unless the host's role may do what the ticket lists and nothing else.

        The role has two policies: AWS's ``AmazonSSMManagedInstanceCore`` and the module's, whose document must be
        exactly the ticket's statements and the Deny of the registration-token secrets, read from IAM, so that any
        other grant fails. Then ``iam:SimulatePrincipalPolicy`` checks the decisions: it may sign with the App's key
        with the Lambdas' algorithm only, and with no other key; complete and extend the lifecycle actions of its own
        group, of no other; read and write the slot images and the locks of its pool's bucket, of no other bucket,
        and change nothing of the bucket itself; create streams in its pool's log group and write to them, in no other
        group, and neither read nor remove what is there; use SSM. It reads no secret, publishes no metric, and has no
        grant of the mode-off role's.

        :param role_arn: The host's role, the ``runner_role_arn`` output.
        :param key_arn: The KMS key with the GitHub App's key.
        :param pem_secret_arn: The secret with the App's PEM key.
        :param token_secret_prefix: The pool's ``registration_token_secret_prefix`` output.
        :param bucket: The pool's slot image bucket, the host's fact ``slot_image_bucket``.
        :param log_group: The pool's log group, the host's fact ``cloudwatch_log_group``.
        :raises AssertionError: If a decision differs, or the role has other policies.
        """
        role_name = role_arn.split("/")[-1]
        attached = self._iam.list_attached_role_policies(RoleName=role_name)[
            "AttachedPolicies"
        ]
        inline = self._iam.list_role_policies(RoleName=role_name)["PolicyNames"]
        LOG.info("Role %s: attached %s, inline %s", role_name, attached, inline)
        assert not inline, f"Role {role_name} has inline policies {inline}"
        managed = sorted(
            policy["PolicyArn"]
            for policy in attached
            if ":aws:policy/" in policy["PolicyArn"]
        )
        assert [arn.split("/")[-1] for arn in managed] == [
            "AmazonSSMManagedInstanceCore"
        ], attached
        assert (
            len(attached) == 2
        ), f"Role {role_name} has policies besides SSM's and the module's: {attached}"
        module_policy_arn = next(
            policy["PolicyArn"]
            for policy in attached
            if ":aws:policy/" not in policy["PolicyArn"]
        )
        self._assert_role_policy_document(
            module_policy_arn, key_arn, token_secret_prefix, bucket, log_group
        )

        group_arn = self.group["AutoScalingGroupARN"]
        other_group_arn = re.sub(
            r"autoScalingGroupName/.*$", "autoScalingGroupName/another-group", group_arn
        )
        other_key_arn = re.sub(
            r"key/.*$", "key/00000000-0000-0000-0000-000000000000", key_arn
        )
        token_secret_arn = re.sub(
            r"secret:.*$",
            f"secret:{token_secret_prefix}-i-0123456789abcdef0-AbCdEf",
            pem_secret_arn,
        )
        partition_arn = group_arn.split(":autoscaling:")[0]
        bucket_arn = f"{partition_arn}:s3:::{bucket}"
        other_bucket_arn = f"{partition_arn}:s3:::another-pools-slot-images"
        logs_arn = group_arn.split(":autoScalingGroup:")[0].replace(
            ":autoscaling:", ":logs:"
        )
        log_group_arn = f"{logs_arn}:log-group:{log_group}"
        # Another pool's group; one whose name starts with this one's, and one whose name this one's starts with, which
        # a pattern would let in; and a Lambda's.
        other_log_group_arns = [
            f"{logs_arn}:log-group:{name}"
            for name in (
                f"{log_group[:-6]}AbC123",
                f"{log_group}-another",
                log_group[:-1],
                f"/aws/lambda/{self.RECORD_METRIC_FUNCTION.format(asg_name=self._asg_name)}",
            )
        ]
        expected = [
            ("kms:Sign", key_arn, KMS_SIGNING_ALGORITHM, ("allowed",)),
            ("kms:Sign", key_arn, "RSASSA_PSS_SHA_256", ("implicitDeny",)),
            ("kms:Sign", key_arn, None, ("implicitDeny",)),
            ("kms:Sign", other_key_arn, KMS_SIGNING_ALGORITHM, ("implicitDeny",)),
            ("kms:Decrypt", key_arn, None, ("implicitDeny",)),
            ("kms:GetPublicKey", key_arn, None, ("implicitDeny",)),
            ("autoscaling:CompleteLifecycleAction", group_arn, None, ("allowed",)),
            (
                "autoscaling:RecordLifecycleActionHeartbeat",
                group_arn,
                None,
                ("allowed",),
            ),
            (
                "autoscaling:CompleteLifecycleAction",
                other_group_arn,
                None,
                ("implicitDeny",),
            ),
            (
                "autoscaling:RecordLifecycleActionHeartbeat",
                other_group_arn,
                None,
                ("implicitDeny",),
            ),
            # What the mode-off role has and a host doesn't.
            ("autoscaling:SetInstanceProtection", group_arn, None, ("implicitDeny",)),
            ("autoscaling:SetInstanceHealth", group_arn, None, ("implicitDeny",)),
            ("autoscaling:DescribeAutoScalingInstances", "*", None, ("implicitDeny",)),
            ("ec2:DescribeInstances", "*", None, ("implicitDeny",)),
            (
                "ec2:DeleteTags",
                f"{partition_arn}:ec2:*:*:instance/*",
                None,
                ("implicitDeny",),
            ),
            ("cloudwatch:PutMetricData", "*", None, ("implicitDeny",)),
            # What instance-profile adds to every role it makes, which the host's role isn't.
            ("ec2:DescribeTags", "*", None, ("implicitDeny",)),
            ("inspector2:StartCisSession", "*", None, ("implicitDeny",)),
            # No secret: not the App's PEM, and not a registration-token secret, which the Deny covers.
            (
                "secretsmanager:GetSecretValue",
                pem_secret_arn,
                None,
                ("implicitDeny", "explicitDeny"),
            ),
            (
                "secretsmanager:GetSecretValue",
                token_secret_arn,
                None,
                ("explicitDeny",),
            ),
            (
                "secretsmanager:GetSecretValue",
                "*",
                None,
                ("implicitDeny", "explicitDeny"),
            ),
            # The slot image and its lock, in the pool's bucket: a host looks for them, reads them, and writes them.
            ("s3:ListBucket", bucket_arn, None, ("allowed",)),
            *[
                (action, f"{bucket_arn}/images/an-image", None, ("allowed",))
                for action in (
                    "s3:GetObject",
                    "s3:PutObject",
                    "s3:AbortMultipartUpload",
                )
            ],
            *[
                (action, f"{bucket_arn}/locks/a-lock", None, ("allowed",))
                for action in ("s3:GetObject", "s3:PutObject", "s3:DeleteObject")
            ],
            # An image stays until its lifecycle rule expires it: no host deletes one.
            (
                "s3:DeleteObject",
                f"{bucket_arn}/images/an-image",
                None,
                ("implicitDeny",),
            ),
            (
                "s3:AbortMultipartUpload",
                f"{bucket_arn}/locks/a-lock",
                None,
                ("implicitDeny",),
            ),
            # Nothing outside the two prefixes, and nothing of the bucket itself.
            *[
                (action, f"{bucket_arn}/elsewhere", None, ("implicitDeny",))
                for action in ("s3:GetObject", "s3:PutObject", "s3:DeleteObject")
            ],
            *[
                (action, bucket_arn, None, ("implicitDeny",))
                for action in (
                    "s3:DeleteBucket",
                    "s3:GetBucketPolicy",
                    "s3:PutBucketPolicy",
                    "s3:DeleteBucketPolicy",
                    "s3:PutLifecycleConfiguration",
                    "s3:PutBucketVersioning",
                )
            ],
            # No other bucket: not another pool's images or locks, and not a list of the account's buckets.
            ("s3:ListBucket", other_bucket_arn, None, ("implicitDeny",)),
            *[
                (action, f"{other_bucket_arn}/{key}", None, ("implicitDeny",))
                for key in ("images/an-image", "locks/a-lock")
                for action in ("s3:GetObject", "s3:PutObject", "s3:DeleteObject")
            ],
            ("s3:ListAllMyBuckets", "*", None, ("implicitDeny",)),
            # The host's logs: it writes to any stream of its pool's log group.
            *[
                (action, f"{log_group_arn}:log-stream:a-stream", None, ("allowed",))
                for action in ("logs:CreateLogStream", "logs:PutLogEvents")
            ],
            # And to no other group's.
            *[
                (action, f"{arn}:log-stream:a-stream", None, ("implicitDeny",))
                for arn in other_log_group_arns
                for action in ("logs:CreateLogStream", "logs:PutLogEvents")
            ],
            # It can neither read nor remove what it or another host has sent, nor change the group. On the group's ARN
            # in both of its forms, and on a stream's.
            *[
                (action, resource_arn, None, ("implicitDeny",))
                for resource_arn in (
                    log_group_arn,
                    f"{log_group_arn}:*",
                    f"{log_group_arn}:log-stream:a-stream",
                )
                for action in self.LOG_ACTIONS_NOT_GRANTED
            ],
            ("logs:DescribeLogGroups", "*", None, ("implicitDeny",)),
            # SSM, through AmazonSSMManagedInstanceCore.
            ("ssm:UpdateInstanceInformation", "*", None, ("allowed",)),
        ]
        for action, resource_arn, algorithm, decisions in expected:
            actual = _simulate(self._iam, role_arn, action, resource_arn, algorithm)
            LOG.info(
                "%s: %s on %s with %s: %s",
                role_name,
                action,
                resource_arn,
                algorithm,
                actual,
            )
            assert actual in decisions, (
                f"Host role {role_name}: {action} on {resource_arn} with signing algorithm {algorithm} is {actual}, "
                f"expected {' or '.join(decisions)}."
            )

    def assert_spot_from_group(
        self, instance_id: str, instance_types: List[str], hosts: int
    ) -> None:
        """
        Fail unless the host is Spot and the group launched it, through its mixed instances policy with no
        On-Demand capacity, from the instance types given.

        :param instance_id: The host.
        :param instance_types: The types the policy must list, instance_type first.
        :param hosts: The group's size.
        :raises AssertionError: If the host or the group differs.
        """
        group = self.group
        LOG.info(
            "Group %s: min %s, max %s, desired %s, MixedInstancesPolicy %s, InstanceMaintenancePolicy %s",
            self._asg_name,
            group["MinSize"],
            group["MaxSize"],
            group["DesiredCapacity"],
            json.dumps(group.get("MixedInstancesPolicy"), default=str),
            group.get("InstanceMaintenancePolicy"),
        )
        assert (
            "LaunchTemplate" not in group
        ), "The group names a launch template outside its mixed instances policy"
        policy = group["MixedInstancesPolicy"]
        distribution = policy["InstancesDistribution"]
        assert distribution["OnDemandBaseCapacity"] == 0, distribution
        assert distribution["OnDemandPercentageAboveBaseCapacity"] == 0, distribution
        overrides = [
            override["InstanceType"]
            for override in policy["LaunchTemplate"].get("Overrides", [])
        ]
        assert (
            overrides == instance_types
        ), f"The policy's types are {overrides}, expected {instance_types}"
        # A fixed size, with room for a replacement to launch before the host it replaces ends.
        assert (group["MinSize"], group["DesiredCapacity"]) == (hosts, hosts), group
        assert group["MaxSize"] == 2 * hosts, group
        assert group.get("InstanceMaintenancePolicy") == {
            "MinHealthyPercentage": 100,
            "MaxHealthyPercentage": 200,
        }, group.get("InstanceMaintenancePolicy")

        instance = self._instance(instance_id)
        LOG.info(
            "Host %s: InstanceLifecycle %s, InstanceType %s",
            instance_id,
            instance.get("InstanceLifecycle"),
            instance["InstanceType"],
        )
        assert (
            instance.get("InstanceLifecycle") == "spot"
        ), f"Host {instance_id} isn't Spot: {instance}"
        assert instance["InstanceType"] in instance_types, instance["InstanceType"]
        tags = {tag["Key"]: tag["Value"] for tag in instance.get("Tags", [])}
        assert tags.get("aws:autoscaling:groupName") == self._asg_name, tags
        # The group launched it: a scaling activity of the group, not a run-instances call, made it.
        self._wait_for_launch_activity(instance_id)

    def assert_no_warmup(self) -> None:
        """
        Fail if the group waits after a host is in service before it counts it healthy: such a host listens already.

        A group without a default instance warmup, or with 0, takes its health check grace period instead, which is 0.

        :raises AssertionError: If it waits.
        """
        group = self.group
        warmup = group.get("DefaultInstanceWarmup")
        LOG.info(
            "%s: DefaultInstanceWarmup %s, HealthCheckGracePeriod %s",
            self._asg_name,
            warmup,
            group["HealthCheckGracePeriod"],
        )
        assert not warmup, group
        assert group["HealthCheckGracePeriod"] == 0, group

    def assert_termination_hook(self) -> None:
        """
        Fail unless the group's one termination hook lets a host hold its end by heartbeats for up to 48 hours, and
        a host that never completes the action still ends when a heartbeat is missed.

        For a termination, either default result ends the instance; ``CONTINUE`` lets any later hook run.

        :raises AssertionError: If the hook is missing or has other settings.
        """
        hooks = [
            hook
            for hook in self._lifecycle_hooks()
            if hook["LifecycleTransition"] == "autoscaling:EC2_INSTANCE_TERMINATING"
        ]
        LOG.info("Termination hooks of %s: %s", self._asg_name, hooks)
        assert (
            len(hooks) == 1
        ), f"{self._asg_name} has termination hooks {hooks}, expected one"
        hook = hooks[0]
        assert hook["LifecycleHookName"] == self.TERMINATION_HOOK_NAME, hook
        assert hook["HeartbeatTimeout"] == self.HEARTBEAT_TIMEOUT, hook
        assert hook["GlobalTimeout"] == self.GLOBAL_TIMEOUT, hook
        assert hook["DefaultResult"] == "CONTINUE", hook

    def assert_user_data_fits(self) -> None:
        """
        Fail unless the user data is within EC2's limit.

        :raises AssertionError: If it is over the limit.
        """
        size = len(base64.b64decode(self.launch_template_data["UserData"]))
        LOG.info("User data: %d bytes of %d", size, self.USER_DATA_LIMIT)
        assert size <= self.USER_DATA_LIMIT, size

    def facts(self) -> Dict:
        """
        :return: The custom facts the launch template's user data gives Puppet, SEC-94's contract.
        """
        return json.loads(
            self._user_data_file(
                self.launch_template_data, "/etc/puppetlabs/facter/facts.d/custom.json"
            )
        )

    def spot_reclaim(self) -> Optional[str]:
        """
        Say whether EC2 took Spot capacity back from a host of the group, for a test that is about to fail: the group
        didn't end that host, and nothing in the test did.

        :return: A sentence that names each such host, with its type, its zone and EC2's words for when; None if EC2
            took none back. EC2 forgets a terminated instance after about an hour.
        """
        instance_ids = sorted(
            {
                instance_id
                for activity in self._autoscaling.describe_scaling_activities(
                    AutoScalingGroupName=self._asg_name
                )["Activities"]
                for instance_id in re.findall(
                    r"\bi-[0-9a-f]+\b", activity["Description"]
                )
            }
        )
        if not instance_ids:
            return None
        reclaimed = [
            f"{instance['InstanceId']} ({instance['InstanceType']} in {instance['Placement']['AvailabilityZone']}): "
            f"{instance.get('StateTransitionReason', '')}"
            for reservation in self._ec2.describe_instances(
                Filters=[{"Name": "instance-id", "Values": instance_ids}]
            )["Reservations"]
            for instance in reservation["Instances"]
            if instance.get("StateReason", {}).get("Code") == SPOT_RECLAIM_CODE
        ]
        if not reclaimed:
            return None
        return (
            f"EC2 took Spot capacity back from a host of {self._asg_name} while the test ran: {'; '.join(reclaimed)}. "
            "The test proves Spot through the group's mixed instances policy, so it doesn't fall back to On-Demand."
        )

    @staticmethod
    def state_addresses(terraform_module_dir: str) -> List[str]:
        """
        List every resource address in a Terraform configuration's state.

        :param terraform_module_dir: The configuration's directory.
        :return: The addresses, data sources included.
        """
        state = json.loads(
            subprocess.run(
                ["terraform", "show", "-json", "-no-color"],
                cwd=terraform_module_dir,
                check=True,
                capture_output=True,
                text=True,
            ).stdout
        )
        addresses: List[str] = []
        modules: List[Dict] = [state.get("values", {}).get("root_module", {})]
        while modules:
            module = modules.pop()
            addresses += [
                resource["address"] for resource in module.get("resources", [])
            ]
            modules.extend(module.get("child_modules", []))
        return addresses

    def launched_and_in_service(self, instance_id: str) -> Tuple[datetime, datetime]:
        """
        :param instance_id: A host that is in service.
        :return: When EC2 launched it, and when the group's activity that launched it ended, with it in service.
        """
        activity = self._wait_for_launch_activity(instance_id)
        return self._instance(instance_id)["LaunchTime"], activity["EndTime"]

    def log_hosts(self) -> None:
        """
        Log what each of the group's hosts says about itself, for a test that is about to fail.
        """
        for instance_id, state in self.states.items():
            LOG.error(
                "%s is %s. %s", instance_id, state, self._host(instance_id).diagnostics
            )

    def wait_for_end(self, instance_id: str, timeout: int = 600) -> datetime:
        """
        Wait until EC2 is ending a host, and then until it has left the group.

        :param instance_id: The host.
        :param timeout: How long to wait, in seconds.
        :return: When EC2 was first seen ending it.
        :raises AssertionError: If it is still there after ``timeout`` seconds.
        """
        deadline = monotonic() + timeout
        ended: Optional[datetime] = None
        while True:
            state = self.state(instance_id)
            if ended is None and state in ("shutting-down", "terminated"):
                ended = datetime.now(timezone.utc)
                LOG.info("%s is %s", instance_id, state)
            if ended is not None and instance_id not in self.states:
                LOG.info("%s has left %s", instance_id, self._asg_name)
                return ended
            assert (
                monotonic() < deadline
            ), f"{instance_id} is {state} after {timeout} seconds: {self.states}"
            sleep(STATE_POLL_SECONDS)

    def wait_for_host(self, old: Optional[str] = None, timeout: int = 1200) -> str:
        """
        Wait until a new host of the group is in service. On the way there it must be seen held by the launch hook, and
        the host it replaces, if any, must stay in service.

        The wait is shorter than the host's own, so a host whose runners don't listen is still there to say why.

        :param old: The host it replaces.
        :param timeout: How long to wait, in seconds.
        :return: The host's instance ID, at the first sight of it in service.
        :raises AssertionError: If no host is in service after ``timeout`` seconds, the group gave one up, it wasn't
            held, or the old host went first. When the group's scaling activities show that Spot had no capacity, the
            message says so: the test never falls back to On-Demand.
        """
        started = monotonic()
        seen: Dict[str, List[str]] = {}
        while monotonic() - started < timeout:
            states = self.states
            for instance_id, state in states.items():
                if seen.setdefault(instance_id, [])[-1:] != [state]:
                    seen[instance_id].append(state)
                    LOG.info(
                        "%s: %s after %d s", instance_id, state, monotonic() - started
                    )
            new = {
                instance_id: state
                for instance_id, state in states.items()
                if instance_id != old
            }
            in_service = [i for i, state in new.items() if state == "InService"]
            if in_service:
                assert (
                    "Pending:Wait" in seen[in_service[0]]
                ), f"The launch hook didn't hold {in_service[0]}: {seen}"
                return in_service[0]
            assert (
                old is None or states.get(old) == "InService"
            ), f"{old} went before another host was in service: {seen}"
            if any(state.startswith("Terminating") for state in new.values()):
                break
            sleep(STATE_POLL_SECONDS)

        failures = self._failed_activities()
        waited = f"{monotonic() - started:.0f} seconds"
        hosts = "\n".join(
            self._host(instance_id).diagnostics
            for instance_id in seen
            if instance_id != old
        )
        if not hosts and any(
            mark in failure for failure in failures for mark in SPOT_CAPACITY_MARKS
        ):
            raise AssertionError(
                f"No Spot capacity: {self._asg_name} launched no host on Spot in {waited}. The test proves "
                f"Spot through the group's mixed instances policy, so it doesn't fall back to On-Demand. "
                f"The group's failed activities: {failures}"
            )
        raise AssertionError(
            f"No new host of {self._asg_name} is in service after {waited}: {seen}. Failed activities: {failures}. "
            f"{hosts or 'It launched none.'}"
        )

    def state(self, instance_id: str) -> str:
        """
        :param instance_id: A host.
        :return: EC2's state of it, e.g. ``running``.
        """
        return self._instance(instance_id)["State"]["Name"]

    # --- Private methods ---

    def _assert_role_policy_document(
        self,
        policy_arn: str,
        key_arn: str,
        token_secret_prefix: str,
        bucket: str,
        log_group: str,
    ) -> None:
        """
        Fail unless the default version of the host role's own policy holds exactly the ticket's statements and the
        Deny: the signature, the lifecycle actions, the slot image bucket's three, and the log group's.

        :param policy_arn: The module's policy attached to the host's role.
        :param key_arn: The KMS key with the GitHub App's key.
        :param token_secret_prefix: The pool's ``registration_token_secret_prefix`` output.
        :param bucket: The pool's slot image bucket.
        :param log_group: The pool's log group.
        :raises AssertionError: If the document has another statement, or one of these differs.
        """
        version = self._iam.get_policy(PolicyArn=policy_arn)["Policy"][
            "DefaultVersionId"
        ]
        document = self._iam.get_policy_version(
            PolicyArn=policy_arn, VersionId=version
        )["PolicyVersion"]["Document"]
        # botocore decodes the URL-encoded JSON; older ones return the string.
        if isinstance(document, str):
            document = json.loads(unquote(document))
        LOG.info("Policy %s version %s: %s", policy_arn, version, json.dumps(document))

        group_arn = self.group["AutoScalingGroupARN"]
        partition, region, account = (
            group_arn.split(":")[1],
            group_arn.split(":")[3],
            group_arn.split(":")[4],
        )
        expected = {
            self._statement(
                "SignGitHubAppJWT",
                "Allow",
                ["kms:Sign"],
                [key_arn],
                {"StringEquals": {"kms:SigningAlgorithm": KMS_SIGNING_ALGORITHM}},
            ),
            self._statement(
                "OwnGroupLifecycleActions",
                "Allow",
                [
                    "autoscaling:CompleteLifecycleAction",
                    "autoscaling:RecordLifecycleActionHeartbeat",
                ],
                [
                    f"arn:{partition}:autoscaling:{region}:{account}:autoScalingGroup:*:"
                    f"autoScalingGroupName/{self._asg_name}"
                ],
                None,
            ),
            self._statement(
                "ListSlotImageBucket",
                "Allow",
                ["s3:ListBucket"],
                [f"arn:{partition}:s3:::{bucket}"],
                None,
            ),
            self._statement(
                "SlotImages",
                "Allow",
                ["s3:AbortMultipartUpload", "s3:GetObject", "s3:PutObject"],
                [f"arn:{partition}:s3:::{bucket}/images/*"],
                None,
            ),
            self._statement(
                "SlotImageLocks",
                "Allow",
                ["s3:DeleteObject", "s3:GetObject", "s3:PutObject"],
                [f"arn:{partition}:s3:::{bucket}/locks/*"],
                None,
            ),
            self._statement(
                "WriteHostLogs",
                "Allow",
                ["logs:CreateLogStream", "logs:PutLogEvents"],
                [
                    f"arn:{partition}:logs:{region}:{account}:log-group:{log_group}:log-stream:*"
                ],
                None,
            ),
            self._statement(
                "DenyRegistrationTokenSecrets",
                "Deny",
                ["secretsmanager:*"],
                [f"arn:{partition}:secretsmanager:*:*:secret:{token_secret_prefix}-*"],
                None,
            ),
        }
        statements = document["Statement"]
        statements = statements if isinstance(statements, list) else [statements]
        for statement in statements:
            self._assert_statement_shape(statement)
        actual = {
            self._statement(
                statement.get("Sid"),
                statement["Effect"],
                statement["Action"],
                statement["Resource"],
                statement.get("Condition"),
            )
            for statement in statements
        }
        assert actual == expected, (
            f"Policy {policy_arn} of the host's role isn't the ticket's grants and the Deny: "
            f"extra {sorted(map(str, actual - expected))}, missing {sorted(map(str, expected - actual))}"
        )

    @classmethod
    def _assert_statement_shape(cls, statement: Any) -> None:
        """
        Fail unless a statement has the shape IAM gives one, before ``_statement`` normalizes it: a set made of an
        object's keys, or a condition dropped because it is empty, would look like the statement it isn't.

        :param statement: The statement, as the policy document has it.
        :raises AssertionError: If a part is missing, is one that no statement of the role has, or has another shape.
        """
        said = f"Not a statement of the host's role: {json.dumps(statement)}"
        assert isinstance(statement, dict), said
        required = {"Effect", "Action", "Resource"}
        assert required <= set(statement) <= required | {"Sid", "Condition"}, said
        for key in {"Sid", "Effect"} & set(statement):
            assert isinstance(statement[key], str) and statement[key], said
        for key in ("Action", "Resource"):
            assert cls._is_one_or_more_strings(statement[key]), said
        if "Condition" in statement:
            condition = statement["Condition"]
            assert isinstance(condition, dict) and condition, said
            for keys in condition.values():
                assert isinstance(keys, dict) and keys, said
                assert all(map(cls._is_one_or_more_strings, keys.values())), said

    def _function_exists(self, function_name: str) -> bool:
        """
        :param function_name: A Lambda function's name.
        :return: Whether the function exists.
        """
        try:
            self._lambda.get_function(FunctionName=function_name)
        except self._lambda.exceptions.ResourceNotFoundException:
            return False
        return True

    def _failed_activities(self) -> List[str]:
        """
        :return: The group's failed and cancelled scaling activities, each with what it says.
        """
        return [
            f"{activity['StatusCode']}: {activity['Description']}: {activity.get('StatusMessage', '')}"
            for activity in self._autoscaling.describe_scaling_activities(
                AutoScalingGroupName=self._asg_name
            )["Activities"]
            if activity["StatusCode"] in ("Failed", "Cancelled")
        ]

    def _host(self, instance_id: str) -> RunnerdHost:
        """
        :param instance_id: A host.
        :return: The host, over SSM.
        """
        return RunnerdHost(self._boto3_session, self._aws_region, instance_id)

    def _instance(self, instance_id: str) -> Dict:
        """
        :param instance_id: An instance's ID.
        :return: The instance, as ``DescribeInstances`` reports it.
        """
        return self._ec2.describe_instances(InstanceIds=[instance_id])["Reservations"][
            0
        ]["Instances"][0]

    @staticmethod
    def _is_one_or_more_strings(value: Any) -> bool:
        """
        :param value: A part of a policy statement.
        :return: Whether it is a string or a list of them, IAM's two forms, and not empty.
        """
        values = value if isinstance(value, list) else [value]
        return bool(values) and all(isinstance(one, str) and one for one in values)

    def _lifecycle_hooks(self) -> List[Dict]:
        """
        :return: The group's lifecycle hooks, as ``DescribeLifecycleHooks`` reports them.
        """
        return self._autoscaling.describe_lifecycle_hooks(
            AutoScalingGroupName=self._asg_name
        )["LifecycleHooks"]

    def _metric_alarm(self, alarm_name: str) -> Dict:
        """
        :param alarm_name: A metric alarm's name.
        :return: The alarm, as ``DescribeAlarms`` reports it.
        :raises AssertionError: If there is no such alarm.
        """
        alarms = self._cloudwatch.describe_alarms(
            AlarmNames=[alarm_name], AlarmTypes=["MetricAlarm"]
        )["MetricAlarms"]
        assert alarms, f"Alarm {alarm_name} doesn't exist"
        LOG.info("Alarm %s: %s", alarm_name, json.dumps(alarms[0], default=str))
        return alarms[0]

    @staticmethod
    def _statement(
        sid: Optional[str],
        effect: str,
        actions: Union[str, List[str], None],
        resources: Union[str, List[str], None],
        condition: Optional[Dict],
    ) -> Tuple:
        """
        A policy statement in a form that compares equal however IAM orders or nests its lists.

        :param sid: The statement's ``Sid``.
        :param effect: ``Allow`` or ``Deny``.
        :param actions: ``Action``: one, or a list.
        :param resources: ``Resource``: one, or a list.
        :param condition: ``Condition``, or ``None``.
        :return: A hashable tuple of the statement's parts.
        """

        def as_set(value: Union[str, List[str], None]) -> frozenset:
            if value is None:
                return frozenset()
            return frozenset([value] if isinstance(value, str) else value)

        return (
            sid,
            effect,
            as_set(actions),
            as_set(resources),
            (
                json.dumps(
                    {
                        operator: {
                            key: sorted([value] if isinstance(value, str) else value)
                            for key, value in keys.items()
                        }
                        for operator, keys in condition.items()
                    },
                    sort_keys=True,
                )
                if condition
                else None
            ),
        )

    @staticmethod
    def _user_data(launch_template_data: Dict) -> str:
        """
        :param launch_template_data: A launch template version's data.
        :return: Its user data: the cloud-init MIME document, unzipped if it is gzipped.
        """
        raw = base64.b64decode(launch_template_data["UserData"])
        if raw[:2] == b"\x1f\x8b":
            raw = gzip.decompress(raw)
        return raw.decode()

    @classmethod
    def _user_data_file(cls, launch_template_data: Dict, path: str) -> str:
        """
        :param launch_template_data: A launch template version's data.
        :param path: The path of a file the user data's cloud-config writes.
        :return: The file's content.
        :raises AssertionError: If the cloud-config writes no such file.
        """
        message = email.message_from_string(cls._user_data(launch_template_data))
        parts = message.walk() if message.is_multipart() else [message]
        for part in parts:
            if part.get_content_type() != "text/cloud-config":
                continue
            config = yaml.safe_load(part.get_payload(decode=True).decode())
            for write_file in config.get("write_files", []):
                if write_file["path"] == path:
                    return write_file["content"]
        raise AssertionError(f"The user data writes no {path}")

    def _wait_for_launch_activity(self, instance_id: str) -> Dict:
        """
        Wait until the group's activity that launched the host is ``Successful``.

        :param instance_id: The host.
        :return: The activity.
        :raises AssertionError: If the activity is ``Failed`` or ``Cancelled``, or isn't ``Successful`` after
            ``LAUNCH_ACTIVITY_TIMEOUT`` seconds, or the group has no activity that launched the host.
        """
        description = f"Launching a new EC2 instance: {instance_id}"
        deadline = monotonic() + self.LAUNCH_ACTIVITY_TIMEOUT
        while True:
            activities = [
                activity
                for activity in self._autoscaling.describe_scaling_activities(
                    AutoScalingGroupName=self._asg_name
                )["Activities"]
                if description in activity["Description"]
            ]
            statuses = [activity["StatusCode"] for activity in activities]
            LOG.info(
                "%s's activity launching %s: %s", self._asg_name, instance_id, statuses
            )
            if "Successful" in statuses:
                return activities[statuses.index("Successful")]
            assert not {"Failed", "Cancelled"} & set(
                statuses
            ), f"{self._asg_name}'s activity launching {instance_id} ended {statuses}: {activities}"
            assert monotonic() < deadline, (
                f"No activity of {self._asg_name} launched {instance_id} successfully in "
                f"{self.LAUNCH_ACTIVITY_TIMEOUT} seconds: {activities}"
            )
            sleep(POLL_SECONDS)
