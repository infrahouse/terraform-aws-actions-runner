import configparser
import json
import os
import platform
import re
import subprocess
from dataclasses import dataclass
from datetime import datetime, timedelta
from os import path as osp, remove
from pathlib import Path
from shutil import copytree, ignore_patterns, rmtree
from textwrap import dedent
from time import monotonic, sleep
from typing import Any, Dict, Iterable, List, Optional, Tuple

import boto3
import pytest
from infrahouse_core.github import GitHubActions, GitHubAuth
from pytest_infrahouse import terraform_apply

from tests.alarms_topic import AlarmsTopic
from tests.conftest import (
    LOG,
    TERRAFORM_ROOT_DIR,
    GITHUB_ORG_NAME,
    PoolRunners,
    assert_deregistration_token_deletes_runner,
    assert_error_rate_alarm,
    assert_immediate_error_alarm,
    assert_lambda_memory_within_limit,
    assert_lambda_roles_sign_only,
    assert_lambdas_use_kms_key,
    assert_no_inspector_exclusion_tag,
    assert_record_metric_publishes,
    assert_role_name_prefixes,
    assert_role_outputs,
    ensure_runners,
    get_tmp_token,
    invoke_deregistration_sweep,
    log_record_metric_token_times,
    DEREGISTRATION_ERROR_RATE_PERIOD,
    GH_APP_ID,
    NestedVirtualizationTypes,
    RECORD_METRIC_ERROR_RATE_PERIOD,
)
from tests.registration_delivery import PoolRegistrationChecks
from tests.runnerd_bucket import SlotImageBucket
from tests.runnerd_checks import RunnerdInputs, RunnerdPoolChecks
from tests.runnerd_host import RunnerdHost
from tests.runnerd_job import (
    RUNNER_NAME_RE,
    ListeningAnswer,
    ListeningWatch,
    SlotJob,
)
from tests.runnerd_logs import HostLogGroup
from tests.runnerd_slot_checks import (
    Main as SlotChecks,
    Requests,
    SlotContents,
    SlotReach,
)


@pytest.mark.parametrize("aws_provider_version", ["~> 6.0"], ids=["aws-6"])
@pytest.mark.parametrize(
    "secret_type, ubuntu_codename",
    [
        ("token", "noble"),
        # SEC-46: the GitHub App's key in a KMS key, imported fresh on every run.
        ("kms", "noble"),
    ],
)
def test_module(
    request,
    service_network,
    test_role_arn,
    keep_after,
    github_token,
    github_app_pem_secret_arn,
    secret_type,
    ubuntu_codename,
    aws_region,
    boto3_session,
    aws_provider_version,
):
    subnet_public_ids = service_network["subnet_public_ids"]["value"]
    subnet_private_ids = service_network["subnet_private_ids"]["value"]

    # Every case checks the runners on GitHub with the token, whatever the pool authenticates with.
    assert github_token, "Set GitHub token value with --github-token CLI argument."
    if secret_type == "pem":
        assert (
            github_app_pem_secret_arn
        ), "Set a secret ARN containing GitHub APP PEM key token value with --github-app-pem-secret CLI argument."
    # Only the kms case creates a key, so the fixture is requested here rather than as an argument.
    kms_key_arn = (
        request.getfixturevalue("github_app_kms_key_arn")
        if secret_type == "kms"
        else None
    )

    terraform_module_dir = osp.join(TERRAFORM_ROOT_DIR, "actions-runner")

    # Clean up state files to ensure fresh terraform init
    state_files = [
        osp.join(terraform_module_dir, ".terraform"),
        osp.join(terraform_module_dir, ".terraform.lock.hcl"),
    ]
    for state_file in state_files:
        try:
            if osp.isdir(state_file):
                rmtree(state_file)
            elif osp.isfile(state_file):
                remove(state_file)
        except FileNotFoundError:
            pass

    # Generate terraform.tf with specified AWS provider version
    with open(osp.join(terraform_module_dir, "terraform.tf"), "w") as fp:
        fp.write(dedent(f"""
                terraform {{
                  required_version = "~> 1.5"
                  //noinspection HILUnresolvedReference
                  required_providers {{
                    aws = {{
                      source = "hashicorp/aws"
                      version = "{aws_provider_version}"
                    }}
                  }}
                }}
                """))

    # The Lambdas run on the module's default runtime, not on the Python running the tests. CI sets
    # up Python 3.13, as the aws-control CDs do, so the apply packages python3.12 Lambdas from a
    # 3.13 host: lambda-monitored must install their dependencies with a CPython 3.12 (lambda-monitored#43).
    with open(osp.join(terraform_module_dir, "terraform.tfvars"), "w") as fp:
        asg_max_size = 2
        fp.write(dedent(f"""
                    region          = "{aws_region}"
                    github_org_name = "{GITHUB_ORG_NAME}"
                    ubuntu_codename = "{ubuntu_codename}"

                    subnet_ids         = {json.dumps(subnet_public_ids)}
                    lambda_subnet_ids  = {json.dumps(subnet_private_ids)}
                    architecture       = "{platform.machine()}"
                    python_version     = "{DEFAULT_PYTHON_VERSION}"
                    asg_max_size = {asg_max_size}
                    """))
        if test_role_arn:
            fp.write(dedent(f"""
                    role_arn        = "{test_role_arn}"
                    """))

        if secret_type == "token":
            fp.write(f'github_token = "{github_token}"')
        elif secret_type == "kms":
            # No token or PEM for the module: its Lambdas sign with the key only.
            fp.write(dedent(f"""
                github_app_kms_key_arn = "{kms_key_arn}"
                github_app_id = {GH_APP_ID}
                """))
        else:
            fp.write(dedent(f"""
                github_app_pem_secret_arn = "{github_app_pem_secret_arn}"
                github_app_id = {GH_APP_ID}
                """))

    with terraform_apply(
        terraform_module_dir,
        destroy_after=not keep_after,
        json_output=True,
    ) as tf_output:
        LOG.info("%s", json.dumps(tf_output, indent=4))
        gha = GitHubActions(GitHubAuth(github_token, GITHUB_ORG_NAME))
        # Only this pool's runners: other test runs use the org too (see EXTRA_LABEL).
        label = f"installation_id:{tf_output['installation_id']['value']}"
        try:
            # Issue #109: a policy must be able to select the Lambda roles by name
            # pattern without also selecting the instance role. Issue #111: the
            # instance role is named from the same <pool> as the Lambda roles.
            asg_name = tf_output["autoscaling_group_name"]["value"]
            lambda_role_arns = assert_role_name_prefixes(
                boto3_session,
                aws_region,
                tf_output["runner_role_arn"]["value"],
                asg_name,
                {
                    "reg": tf_output["registration_lambda_name"]["value"],
                    "dereg": tf_output["deregistration_lambda_name"]["value"],
                    "metric": tf_output["record_metric_lambda_name"]["value"],
                },
            )
            assert_role_outputs(boto3_session, tf_output, asg_name, lambda_role_arns)

            # Issue #91: each Lambda's error alarm must be able to fire at the rate the
            # function runs. Registration runs on launch events, deregistration every 30
            # minutes and record_metric every minute.
            cloudwatch_client = boto3_session.client(
                "cloudwatch", region_name=aws_region
            )
            registration_lambda_name = tf_output["registration_lambda_name"]["value"]
            deregistration_lambda_name = tf_output["deregistration_lambda_name"][
                "value"
            ]
            record_metric_lambda_name = tf_output["record_metric_lambda_name"]["value"]
            assert_immediate_error_alarm(cloudwatch_client, registration_lambda_name)
            assert_error_rate_alarm(
                cloudwatch_client,
                deregistration_lambda_name,
                DEREGISTRATION_ERROR_RATE_PERIOD,
            )
            assert_error_rate_alarm(
                cloudwatch_client,
                record_metric_lambda_name,
                RECORD_METRIC_ERROR_RATE_PERIOD,
            )

            # Issue #135: the module's own alarms publish to its topic, which is encrypted with a key of the module's
            # that CloudWatch can use.
            alarms_topic = AlarmsTopic(boto3_session, aws_region, asg_name)
            alarms_topic.assert_encrypted_with_own_key()
            alarms_topic.assert_alarm_publishes()

            autoscaling_client = boto3_session.client(
                "autoscaling", region_name=aws_region
            )
            ensure_runners(
                gha,
                aws_region,
                autoscaling_client,
                label,
                timeout_time=900
                + asg_max_size
                * 900,  # 300 seconds to provision, 300 - warmup, 300 - cooldown old.
                test_role_arn=test_role_arn,
            )

            # Runners only reach "online" after the bootstrap script signals the
            # lifecycle hook, and the exclusion tag is dropped just before that
            # signal. A registered runner still carrying the tag means Inspector
            # is not scanning an instance that is already taking jobs.
            assert_no_inspector_exclusion_tag(
                gha,
                aws_region,
                label,
                test_role_arn=test_role_arn,
            )

            # SEC-46, slice 3: each runner got its registration token over SSM, in one key request and one
            # delivery, and kept only the marker. No registration-token secret was created, and the instance
            # role, which any job can use, can't read or delete one.
            registration_checks = PoolRegistrationChecks(
                boto3_session,
                aws_region,
                asg_name,
                tf_output["registration_token_secret_prefix"]["value"],
                PoolRunners(gha, label),
            )
            registration_checks.assert_no_token_secrets()
            in_service = registration_checks.in_service_instance_ids
            for instance_id in in_service:
                registration_checks.assert_deliveries(instance_id, (1, 1))
            registration_checks.assert_delivery_cleaned_up(in_service)
            registration_checks.assert_instance_role_denies_token_secrets(
                tf_output["runner_role_arn"]["value"]
            )

            # runner_registration and record_metric fire naturally while the ASG
            # comes up (launch lifecycle hook and 1-minute schedule, respectively).
            # runner_deregistration's OOM-prone path is the _clean_runners sweep
            # that normally runs on a 30-minute schedule, so the test has to
            # invoke it explicitly to get coverage on the real failure mode.
            lambda_client = boto3_session.client("lambda", region_name=aws_region)
            invoke_deregistration_sweep(lambda_client, deregistration_lambda_name)

            # record_metric publishes the runner counts that drive autoscaling, with the token it
            # gets under a five-second timeout. Terraform creates it after the ASG, so it has only
            # just started to run every minute: wait for a few runs.
            assert_record_metric_publishes(
                cloudwatch_client, asg_name, record_metric_lambda_name
            )
            log_record_metric_token_times(
                boto3_session, aws_region, record_metric_lambda_name
            )

            if secret_type == "kms":
                # SEC-46: a kms pool's Lambdas sign with the key, with RS256's algorithm only,
                # and can read neither a token nor the PEM.
                assert_lambdas_use_kms_key(
                    lambda_client,
                    [
                        registration_lambda_name,
                        deregistration_lambda_name,
                        record_metric_lambda_name,
                    ],
                    kms_key_arn,
                )
                assert_lambda_roles_sign_only(
                    boto3_session,
                    lambda_role_arns,
                    kms_key_arn,
                    github_app_pem_secret_arn,
                )

            for lambda_name in (
                registration_lambda_name,
                deregistration_lambda_name,
                record_metric_lambda_name,
            ):
                assert_lambda_memory_within_limit(cloudwatch_client, lambda_name)

            # SEC-46, slice 3: a warm-pool instance registers before it hibernates, and comes back into service
            # with the same runner and no second delivery. Before the kms step below, which deletes a runner.
            registration_checks.assert_warm_pool_runner_resumes()
            registration_checks.assert_no_token_secrets()

            if secret_type == "kms":
                # The deregistration Lambda deletes a runner only when its instance is gone,
                # which a test run may not get to. A token minted as that Lambda mints it
                # deletes one runner here, so the down-scoped permission covers that call too.
                assert_deregistration_token_deletes_runner(
                    boto3_session, kms_key_arn, label
                )
        finally:
            if not keep_after:
                try:
                    # Delete secrets with the registration token prefix
                    registration_token_secret_prefix = tf_output[
                        "registration_token_secret_prefix"
                    ]["value"]
                    secrets_client = boto3_session.client(
                        "secretsmanager", region_name=aws_region
                    )
                    paginator = secrets_client.get_paginator("list_secrets")
                    for page in paginator.paginate():
                        for secret in page["SecretList"]:
                            if secret["Name"].startswith(
                                registration_token_secret_prefix
                            ):
                                LOG.info(f"Deleting secret: {secret['Name']}")
                                secrets_client.delete_secret(
                                    SecretId=secret["Name"],
                                    ForceDeleteWithoutRecovery=True,
                                )
                finally:
                    # Whatever happened to the secrets.
                    PoolRunners(gha, label).deregister_all()


@pytest.mark.parametrize("aws_provider_version", ["~> 6.0"], ids=["aws-6"])
def test_runnerd_mode(
    service_network: Dict[str, Any],
    test_role_arn: Optional[str],
    keep_after: bool,
    github_token: Optional[str],
    github_app_kms_key_arn: str,
    github_app_pem_secret_arn: str,
    aws_region: str,
    boto3_session: boto3.Session,
    aws_provider_version: str,
) -> None:
    """
    SEC-95, slices 2 to 5: a runnerd host takes jobs, and the group replaces it without a gap and without losing one.
    The pool is the one the module works out for 3 runners of 2 vCPUs, 4 GiB and 30 GB: one host, with 125 GB.

    The hosts boot Canonical's image, and nothing is made for them ahead of the test: the first one builds the image
    of its slots, and its replacement downloads that. In order of the letters, which the log has too:

    a. The launch hook holds the host, and once it is in service, every slot has a runner that listens.
    b. What Terraform and Auto Scaling made: the group's size and the ``runnerd_pool`` output, Spot from the group's
       mixed instances policy, nested virtualization, IMDS, the root volume and its size, no inbound rule, nothing of a
       mode-off pool, the hooks, no warmup, the alarms, the user data with SEC-94's facts, the host's role, and the
       slot image bucket: its lifecycle, no public access, and its policy, tried as the test's own role. And the hosts'
       log group: its name, retention, tags and encryption, and that it is older than the Auto Scaling group.
    c. The host converged as SEC-94's Puppet role should make it, and no GitHub token is anywhere on it.
    d. A job runs in a slot.
    e. A Puppet run during the job leaves runnerd as it was.
    f. The hosts get other user data while the job runs, a marker file's: the group launches a host with it, and the
       old one stays in service until the new one is. The slots' contents are the same, and so is their image.
    g. All that time, GitHub lists a listening runner of the pool. And from the group's creation on, the alarm on
       hosts below its size has not fired: not while the first host started, nor during the replacement.
    h. The old host drains: the job finishes there, and then the host ends.
    i. The two hosts leave each other's runners alone.
    j. After the destroy, no runner of the pool is left.
    k. The destroy took the bucket, with an image and a lock that the test left in it.
    l. The destroy took the log group, with a line in it that the new host wrote, with its own role, just before the
       destroy. The same write to a log group of the test's own was refused.
    m. The first host built the slot image and uploaded it: the bucket has it, with the SHA-256 of the host's own copy,
       and no lock.
    n. The first host's slots are the pool's: three, with a runner's vCPUs, memory and disk.
    o. The job found the pool's packages, apt repository and pulled image in its slot. And it reached DNS, the internet
       and AWS's API from there, but no metadata token, nor the host, the VPC's resolver or another slot: each of them
       answered the same request from the host itself.
    p. The second host downloaded the first one's image, and built none.
    q. How long each of the two took from its launch to Puppet's end, to the ready script's start and to in service.
    r. The log group has the first host's bootstrap output, by its first line, its last one and those that the start is
       read from: while the host was in service, and still after its end.
    s. An alarm of the module, set by hand, published to the module's topic, which is encrypted with a key of the
       module's own (issue #135). It is not the alarm of g.

    :param service_network: The outputs of pytest-infrahouse's network, with the pool's subnets.
    :param test_role_arn: The role the test's AWS provider assumes, if any.
    :param keep_after: Whether to keep the pool after the test.
    :param github_token: A token that lists the organization's runners and pushes the job's branch.
    :param github_app_kms_key_arn: The KMS key with the private key of the tests' GitHub App.
    :param github_app_pem_secret_arn: The secret with that key, which no role of the pool may read.
    :param aws_region: The test's region.
    :param boto3_session: Session with the test role's credentials.
    :param aws_provider_version: The AWS provider's version constraint.
    """
    assert github_token, "Set GitHub token value with --github-token CLI argument."
    slots = 3
    # What the module must work out for the fixture's runners (test_data/runnerd).
    pool = {
        "hosts": 1,
        "runners_per_host": slots,
        "runners": slots,
        "root_volume_size": 125,
    }
    terraform_module_dir = osp.join(TERRAFORM_ROOT_DIR, "runnerd")
    # What a job finds in its VM. The job reads the same file, to look for it.
    contents = json.loads(
        (Path(REPO_ROOT) / SlotChecks.CONTENTS).read_text(encoding="utf-8")
    )
    s3_client = boto3_session.client("s3", region_name=aws_region)
    bucket: Optional[SlotImageBucket] = None
    log_group: Optional[HostLogGroup] = None
    ec2_client = boto3_session.client("ec2", region_name=aws_region)
    # Up to six types: more Spot capacity for the group, each with nested virtualization and room for the slots.
    instance_types = NestedVirtualizationTypes(ec2_client).supported[:6]
    assert (
        len(instance_types) >= 4
    ), f"Too few candidate instance types have nested virtualization in {aws_region}: {instance_types}"
    # Of the first host, and of its replacement.
    markers = ("first", "second")
    slot_job = SlotJob(github_token)
    # By the job's own label, which the test knows before the pool has an installation ID.
    runners = PoolRunners(
        GitHubActions(GitHubAuth(github_token, GITHUB_ORG_NAME)), slot_job.branch
    )

    for leftover in (".terraform", ".terraform.lock.hcl"):
        leftover_path = osp.join(terraform_module_dir, leftover)
        if osp.isdir(leftover_path):
            rmtree(leftover_path)
        elif osp.isfile(leftover_path):
            remove(leftover_path)
    with open(osp.join(terraform_module_dir, "terraform.tf"), "w") as fp:
        fp.write(dedent(f"""
                terraform {{
                  required_version = "~> 1.5"
                  required_providers {{
                    aws = {{
                      source  = "hashicorp/aws"
                      version = "{aws_provider_version}"
                    }}
                  }}
                }}
                """))
    tfvars_path = Path(terraform_module_dir) / "terraform.tfvars"
    tfvars = dedent(f"""
        region                 = "{aws_region}"
        github_org_name        = "{GITHUB_ORG_NAME}"
        github_app_id          = {GH_APP_ID}
        github_app_kms_key_arn = "{github_app_kms_key_arn}"
        subnet_ids             = {json.dumps(service_network["subnet_private_ids"]["value"])}
        host_marker            = "{markers[0]}"
        instance_type          = "{instance_types[0]}"
        extra_instance_types   = {json.dumps(instance_types[1:])}
        architecture           = "{platform.machine()}"
        python_version         = "{DEFAULT_PYTHON_VERSION}"
        job_label              = "{slot_job.branch}"
        runner_packages         = {json.dumps(contents["packages"])}
        runner_apt_repositories = {json.dumps(contents["apt_repositories"])}
        runner_prepull_images   = {json.dumps(contents["prepull_images"])}
        """)
    if test_role_arn:
        tfvars += f'role_arn               = "{test_role_arn}"\n'
    tfvars_path.write_text(tfvars)

    try:
        with terraform_apply(
            terraform_module_dir,
            destroy_after=not keep_after,
            json_output=True,
        ) as tf_output:
            LOG.info("%s", json.dumps(tf_output, indent=4))
            asg_name = tf_output["autoscaling_group_name"]["value"]
            checks = RunnerdPoolChecks(boto3_session, aws_region, asg_name)
            labels = [
                "self-hosted",
                "Linux",
                "X64",
                f"installation_id:{tf_output['installation_id']['value']}",
                "awesome",
                slot_job.branch,
            ]
            try:
                old_id = checks.wait_for_host()
                old_host = RunnerdHost(boto3_session, aws_region, old_id)
                listening = assert_slots_listen(runners, old_host, slots, labels)
                LOG.info(
                    "11a: %s was held in Pending:Wait, and is in service with %s listening",
                    old_id,
                    listening,
                )

                assert tf_output["runnerd_pool"]["value"] == pool, tf_output
                checks.assert_spot_from_group(
                    old_id, instance_types, hosts=pool["hosts"]
                )
                checks.assert_canonical_image(old_id)
                checks.assert_host(old_id, pool["root_volume_size"])
                checks.assert_no_inbound_rule(old_id)
                # The module's outputs for the two Lambdas are null in runnerd mode, and Terraform keeps no root
                # output whose value is null: `terraform output -json` leaves them out. AWS has neither Lambda (below).
                for name in ("registration_lambda_name", "deregistration_lambda_name"):
                    assert tf_output.get(name, {}).get("value") is None, tf_output
                checks.assert_mode_off_resources_absent(
                    RunnerdPoolChecks.state_addresses(terraform_module_dir)
                )
                checks.assert_launch_hook()
                checks.assert_termination_hook()
                checks.assert_no_warmup()
                checks.assert_user_data_fits()
                checks.assert_alarms(
                    tf_output["alarm_topic_arn"]["value"], hosts=pool["hosts"]
                )
                alarms_topic = AlarmsTopic(boto3_session, aws_region, asg_name)
                alarms_topic.assert_encrypted_with_own_key()
                alarms_topic.assert_alarm_publishes()
                LOG.info(
                    "11s: an alarm of the module published to the module's topic, which has the module's own key"
                )

                # The no-listening-runner alarm reads what record_metric counts on GitHub with the App's KMS-signed
                # token. Its role signs and reads no secret, as in every kms pool.
                record_metric_lambda_name = tf_output["record_metric_lambda_name"][
                    "value"
                ]
                lambda_role_arns = assert_role_name_prefixes(
                    boto3_session,
                    aws_region,
                    tf_output["runner_role_arn"]["value"],
                    asg_name,
                    {"metric": record_metric_lambda_name},
                )
                assert_lambdas_use_kms_key(
                    boto3_session.client("lambda", region_name=aws_region),
                    [record_metric_lambda_name],
                    github_app_kms_key_arn,
                )
                assert_lambda_roles_sign_only(
                    boto3_session,
                    lambda_role_arns,
                    github_app_kms_key_arn,
                    github_app_pem_secret_arn,
                )
                assert_record_metric_publishes(
                    boto3_session.client("cloudwatch", region_name=aws_region),
                    asg_name,
                    record_metric_lambda_name,
                )

                # SEC-94's contract: the Puppet role and its facts.
                facts = checks.facts()
                LOG.info("The host's facts: %s", json.dumps(facts, indent=4))
                runnerd_facts = facts["runnerd"]
                assert set(runnerd_facts) == RunnerdPoolChecks.FACT_NAMES, runnerd_facts
                log_group_name = f"{HostLogGroup.NAME_PREFIX}{asg_name}"
                assert tf_output["runnerd_log_group"]["value"] == log_group_name
                bucket_name = runnerd_facts["slot_image_bucket"]
                assert bucket_name.startswith(SlotImageBucket.NAME_PREFIX), bucket_name
                assert runnerd_facts == {
                    "github_org_name": GITHUB_ORG_NAME,
                    "github_app_id": GH_APP_ID,
                    "github_app_kms_key_arn": github_app_kms_key_arn,
                    "labels": labels,
                    # A slot is a runner's VM: the host's runners, and a runner's size.
                    "slots": pool["runners_per_host"],
                    "slot_vcpus": 2,
                    "slot_memory_gb": 4,
                    "slot_disk_gb": 30,
                    "slot_image_bucket": bucket_name,
                    **contents,
                    "termination_hook_name": RunnerdPoolChecks.TERMINATION_HOOK_NAME,
                    "asg_name": asg_name,
                    "aws_region": aws_region,
                    "cloudwatch_log_group": log_group_name,
                }, runnerd_facts
                checks.assert_role(
                    tf_output["runner_role_arn"]["value"],
                    github_app_kms_key_arn,
                    github_app_pem_secret_arn,
                    tf_output["registration_token_secret_prefix"]["value"],
                    bucket_name,
                    log_group_name,
                )
                log_group = HostLogGroup(
                    boto3_session.client("logs", region_name=aws_region), log_group_name
                )
                group = checks.group
                log_group.assert_settings(
                    retention_days=365,
                    tags={
                        "environment": "development",
                        "service": "actions-runner",
                        "account": group["AutoScalingGroupARN"].split(":")[4],
                        "created_by": "infrahouse/terraform-aws-actions-runner",
                        "created_by_module": "infrahouse/actions-runner/aws",
                    },
                    hosts_since=group["CreatedTime"],
                )
                bucket = SlotImageBucket(s3_client, bucket_name)
                # Before the test writes to the bucket itself.
                old_start = old_host.report_start()
                built = old_start.assert_built()
                old_image = old_host.slot_image_file
                bucket.assert_host_image(built.image_id, *old_image)
                LOG.info(
                    "11m: %s built the slot image in %.0f s and uploaded it in %.0f s, and the bucket has it",
                    old_id,
                    built.seconds["built"],
                    built.seconds["uploaded"],
                )
                bucket.assert_lifecycle()
                bucket.assert_private()
                bucket.assert_policy()
                # They stay until the destroy, which must take the bucket with them.
                left_in_bucket = bucket.leave_an_image_and_a_lock()
                LOG.info(
                    "11b: slice 1's checks passed, with both hooks, and slice 4's: %s, and the bucket %s, which now "
                    "holds %s, and slice 3's: the log group %s, and the role's grant to write to it",
                    pool,
                    bucket_name,
                    left_in_bucket,
                    log_group_name,
                )

                old_host.assert_converged(runnerd_facts)
                for line in old_host.ready_log:
                    LOG.info("%s: %s", old_id, line)
                old_host.assert_no_token()
                old_host.assert_utc_and_sources()
                LOG.info("11c: steps 1, 2 and 5 of the acceptance run passed")
                old_host.assert_slots(runnerd_facts)
                LOG.info(
                    "11n: %s has %d slots of a runner's size",
                    old_id,
                    pool["runners_per_host"],
                )
                bootstrap = old_host.bootstrap_lines(old_start)
                LOG.info(
                    "11r: %s has the %d lines of the bootstrap's output of %s, read with the test's own role",
                    log_group_name,
                    log_group.assert_bootstrap_shipped(old_id, bootstrap),
                    old_id,
                )

                slot_job.push()
                job_runner = slot_job.wait_until_running()["runner_name"]
                assert (
                    RUNNER_NAME_RE.match(job_runner)["host"] == old_id
                ), f"The job runs on {job_runner}, not on {old_id}"
                LOG.info("11d: the job runs on %s", job_runner)
                slot_job.wait_until_checked()
                old_host.assert_control()

                runnerd_pid = old_host.runnerd_pid
                puppet_exit = old_host.run_puppet()
                assert runnerd_pid and old_host.runnerd_pid == runnerd_pid
                LOG.info(
                    "11e: Puppet exited %d during the job, and runnerd is still process %d",
                    puppet_exit,
                    runnerd_pid,
                )

                old_runners = {
                    runner.name
                    for runner in runners.snapshot()
                    if runner.name.startswith(f"{old_id}-")
                }
                watch = ListeningWatch(runners, slots)
                watch.start()
                try:
                    # From before the apply: GitHub has answered once when the new marker is written.
                    watch.wait_for_first_answer()
                    tfvars_path.write_text(
                        re.sub(
                            rf'(host_marker +=) "{markers[0]}"',
                            rf'\1 "{markers[1]}"',
                            tfvars,
                        )
                    )
                    with terraform_apply(
                        terraform_module_dir, destroy_after=False, json_output=False
                    ):
                        new_id = checks.wait_for_host(old=old_id)
                    in_service = monotonic()
                    new_host = RunnerdHost(boto3_session, aws_region, new_id)
                    listening = assert_slots_listen(runners, new_host, slots, labels)
                    for host, marker in zip((old_host, new_host), markers):
                        assert host.output("cat /etc/runnerd-test-marker") == marker
                    LOG.info(
                        "11f: %s has the new user data and is in service, with %s listening; %s was in service until "
                        "then",
                        new_id,
                        listening,
                        old_id,
                    )
                    job, journal = drain_with_job(checks, old_host, slot_job)
                    ended = checks.wait_for_end(old_id)
                finally:
                    watch.stop()

                watch.assert_always_listening(job_runner)
                checks.assert_hosts_below_size_never_fired()
                LOG.info(
                    "11g: a runner listened in every one of GitHub's %d answers; the longest time between two was "
                    "%.1f s",
                    len(watch.answers),
                    watch.longest_gap,
                )

                assert job["conclusion"] == "success", job
                assert job["runner_name"] == job_runner, job
                old_host.assert_drained_by_heartbeats(journal)
                completed = SlotJob.github_time(job["completed_at"])
                drained = completed - journal_start(journal)
                assert drained >= timedelta(
                    minutes=5
                ), f"The job ended {drained} into the drain: make its sleep longer"
                assert (
                    timedelta(0) < ended - completed < timedelta(minutes=5)
                ), f"The job ended at {completed}, the host at {ended}"
                LOG.info(
                    "11h: the job ended with success %s into the drain, and the host %s after the job",
                    drained,
                    ended - completed,
                )

                LOG.info(
                    "11r: %s ended, and its bootstrap's %d lines are still there",
                    old_id,
                    log_group.assert_bootstrap_shipped(old_id, bootstrap),
                )

                watch.assert_registered(old_runners, until=in_service)
                new_host.assert_leaves_runners_alone(old_id)
                LOG.info("11i: neither host took the other's runners")

                slot_job.assert_checked(
                    SlotContents(contents).checks.names
                    + SlotReach([], Requests()).reach.names
                )
                LOG.info(
                    "11o: the job found the pool's contents in its slot, and reached from there what it may and "
                    "nothing else"
                )
                new_start = new_host.report_start()
                downloaded = new_start.assert_downloaded(old_start)
                assert new_host.slot_image_file == old_image
                LOG.info(
                    "11p: %s downloaded that image in %.0f s, and built none",
                    new_id,
                    downloaded.seconds["downloaded"],
                )
                for host_id, start, how in (
                    (old_id, old_start, "built its slot image"),
                    (new_id, new_start, "downloaded it"),
                ):
                    LOG.info(
                        "11q: %s, which %s, with %d failed steps, took from its launch, in seconds: %s",
                        host_id,
                        how,
                        len(start.failures),
                        start.times(*checks.launched_and_in_service(host_id)),
                    )

                line = log_group.assert_written_by(new_host, aws_region)
                LOG.info(
                    "11l: the host wrote %r into %s with its own role, and was refused another log group and the "
                    "reading of its own",
                    line,
                    log_group_name,
                )
            except BaseException as error:
                checks.log_hosts()
                reclaim = checks.spot_reclaim()
                if reclaim and isinstance(error, Exception):
                    raise AssertionError(f"{reclaim} What failed: {error}") from error
                raise

        if not keep_after:
            left = [runner.name for runner in runners.snapshot()]
            assert not left, f"The destroyed pool left runners on GitHub: {left}"
            LOG.info("11j: GitHub lists no runner of the destroyed pool")
            assert bucket is not None and not bucket.exists, "The bucket is still there"
            LOG.info(
                "11k: the destroy took the bucket, with the image and the lock in it"
            )
            assert (
                log_group is not None and not log_group.exists
            ), "The log group is still there"
            LOG.info("11l: the destroy took the log group, with the host's line in it")
    finally:
        # Each of these, whatever happened before it.
        try:
            slot_job.delete_branch()
        finally:
            if not keep_after:
                runners.deregister_all()


def assert_slots_listen(
    runners: PoolRunners, host: RunnerdHost, slots: int, labels: List[str]
) -> List[str]:
    """
    Fail unless GitHub lists one online runner for each slot of a host, with the pool's labels.

    A slot may have none if its runner has taken a job already: a runner is for one job, and the next one comes once
    the slot is restored. Other repositories' jobs may land on the pool (SEC-100).

    :param runners: The pool's runners.
    :param host: The host.
    :param slots: Its slots.
    :param labels: The pool's labels.
    :return: The runners' names.
    :raises AssertionError: If a slot has none otherwise, or two, or one that is offline or has other labels.
    """
    names: Dict[int, List[str]] = {}
    for runner in runners.snapshot():
        match = RUNNER_NAME_RE.match(runner.name)
        assert match, f"A runner of the pool is named {runner.name}"
        if match["host"] != host.instance_id:
            continue
        assert ListeningAnswer.state(runner) != "offline", f"{runner.name} is offline"
        assert set(runner.labels) == set(labels), f"{runner.name}: {runner.labels}"
        names.setdefault(int(match["slot"]), []).append(runner.name)
    assert all(len(of_slot) == 1 for of_slot in names.values()), names
    missing = set(range(1, slots + 1)) - set(names)
    if missing:
        taken = host.slots_with_a_job
        LOG.warning("Slots %s have no runner; jobs ran in %s", missing, taken)
        assert (
            missing <= taken
        ), f"{host.instance_id} is in service, and slots {missing - taken} have no runner: {names}"
    return sorted(name for of_slot in names.values() for name in of_slot)


def drain_with_job(
    checks: RunnerdPoolChecks, host: RunnerdHost, slot_job: SlotJob
) -> Tuple[Dict, List[Tuple[datetime, str]]]:
    """
    Follow a host that the group ends while the test's job runs on it, until the job is over.

    :param checks: The pool's checks.
    :param host: The host.
    :param slot_job: The job.
    :return: The job at its end, and the last of the drain's journal that the host gave.
    :raises AssertionError: If the drain doesn't start, a Puppet run starts runnerd again or fails, or the host ends
        before the job.
    """
    deadline = monotonic() + 300
    while not any(message == host.DRAINING for _, message in host.drain_journal):
        assert monotonic() < deadline, f"{host.instance_id} doesn't drain"
        sleep(10)
    puppet_exit = host.run_puppet()
    state = host.runnerd_state
    assert state == "deactivating", f"runnerd is {state} after a Puppet run"
    LOG.info(
        "%s drains: Puppet exited %d, and runnerd is %s",
        host.instance_id,
        puppet_exit,
        state,
    )
    deadline = monotonic() + 1800
    journal = host.drain_journal
    while True:
        # In this order: a host that is gone while its job isn't over fails here.
        state = checks.state(host.instance_id)
        job = slot_job.job
        if job.get("status") == "completed":
            return job, journal
        assert (
            state == "running"
        ), f"{host.instance_id} is {state}, and its job isn't over: {job}"
        assert monotonic() < deadline, f"The job isn't over: {job}"
        journal = host.drain_journal
        sleep(15)


def journal_start(journal: List[Tuple[datetime, str]]) -> datetime:
    """
    :param journal: A drain's journal.
    :return: When the drain saw that the group ends the host.
    """
    return next(when for when, message in journal if message == RunnerdHost.DRAINING)


# The input validation tests below need no AWS account: Terraform rejects an invalid
# literal module argument while validating the configuration, which `terraform plan`
# does before it configures any provider. The environment is stripped of AWS settings
# so that a missing validation fails the test instead of reaching an account.
REPO_ROOT = osp.abspath(osp.join(osp.dirname(__file__), ".."))
DEFAULT_PYTHON_VERSION = "python3.12"
# Text only this module's validation rule produces. lambda-monitored validates python_version
# too, with the same "Invalid value for variable" summary, so the test looks for this to
# prove the root module rejects it.
PYTHON_VERSION_ERROR = "python_version must be python3.12 or python3.13. Got"

# SEC-46: text only this module's credential checks produce. The rules that compare inputs are
# preconditions, which Terraform evaluates at plan; KMS_KEY_ARN_ERROR is a variable validation.
CREDENTIALS_NONE_ERROR = "No GitHub credential is set."
CREDENTIALS_KMS_COMBINED_ERROR = "github_app_kms_key_arn can't be combined with"
CREDENTIALS_APP_ID_ERROR = "github_app_id is required"
KMS_KEY_ARN_ERROR = "github_app_kms_key_arn must be a KMS key ARN"
# SEC-95: text only the runnerd mode's checks produce. They are preconditions, which a pool with the mode off doesn't
# have. The instance type checks are postconditions of a data source, so they need an AWS account.
RUNNERD_INPUT_ERROR = "runnerd's runners, runner_vcpus, runner_memory_gb and runner_disk_gb must be whole numbers"
RUNNERD_OLD_INPUTS_ERROR = "runnerd has inputs that 8.0.x took and this version doesn't"
RUNNERD_CONTENTS_ERROR = "runnerd would refuse these contents of a runner's VM"
RUNNERD_CREDENTIALS_ERROR = (
    "enable_runnerd needs github_app_kms_key_arn and github_app_id"
)
RUNNERD_MODE_OFF_INPUTS_ERROR = "only a pool with runnerd mode off reads"
RUNNERD_ROLE_GRANTS_ERROR = (
    "enable_runnerd takes no extra_policies or extra_instance_profile_permissions"
)
RUNNERD_APT_AUTH_ERROR = (
    "authFrom reads a secret, and the runnerd host's role can't read one"
)
RUNNERD_NESTED_VIRTUALIZATION_ERROR = "has no nested virtualization"
RUNNERD_MEMORY_ERROR = "lacks the memory for one runner"
RUNNERD_VCPUS_ERROR = "lacks the vCPUs for one runner"
RUNNERD_VOLUME_ERROR = "runnerd.runner_disk_gb is too large"
MODULE_INPUT_ERRORS = [
    PYTHON_VERSION_ERROR,
    CREDENTIALS_NONE_ERROR,
    CREDENTIALS_KMS_COMBINED_ERROR,
    CREDENTIALS_APP_ID_ERROR,
    KMS_KEY_ARN_ERROR,
    RUNNERD_INPUT_ERROR,
    RUNNERD_OLD_INPUTS_ERROR,
    RUNNERD_CONTENTS_ERROR,
    RUNNERD_CREDENTIALS_ERROR,
    RUNNERD_MODE_OFF_INPUTS_ERROR,
    RUNNERD_ROLE_GRANTS_ERROR,
    RUNNERD_APT_AUTH_ERROR,
    RUNNERD_NESTED_VIRTUALIZATION_ERROR,
    RUNNERD_MEMORY_ERROR,
    RUNNERD_VCPUS_ERROR,
    RUNNERD_VOLUME_ERROR,
]

# Credential inputs for the validation root. The ARNs are well formed but name nothing: the
# validation tests never reach an account.
TOKEN_SECRET_ARN = (
    "arn:aws:secretsmanager:us-west-2:123456789012:secret:GITHUB_TOKEN-AbCdEf"
)
PEM_SECRET_ARN = (
    "arn:aws:secretsmanager:us-west-2:123456789012:secret:github-app-pem-AbCdEf"
)
KMS_KEY_ARN = (
    "arn:aws:kms:us-west-2:123456789012:key/1234abcd-12ab-34cd-56ef-1234567890ab"
)
# The validation root's credential unless a test passes its own.
DEFAULT_CREDENTIALS = {"github_token_secret_arn": "placeholder"}

# SEC-95: a runnerd pool's inputs, which a refusal test changes one at a time. The image ID is well formed but names
# nothing; left out, the module looks Canonical's up. The host signs the GitHub App's JWT in KMS, so the KMS key and the
# App ID are its only credential.
RUNNERD_ARGUMENTS = {
    "enable_runnerd": True,
    "ami_id": "ami-0123456789abcdef0",
    "instance_type": "m7i-flex.xlarge",
}
RUNNERD_CREDENTIALS = {
    "github_app_kms_key_arn": KMS_KEY_ARN,
    "github_app_id": GH_APP_ID,
}
# What a runnerd pool must not set, because only a pool with the mode off reads it: a value that isn't the input's
# default, by input name.
RUNNERD_MODE_OFF_INPUTS = {
    "asg_min_size": 1,
    "asg_max_size": 2,
    "on_demand_base_capacity": 0,
    "warm_pool_min_size": 1,
    "warm_pool_max_size": 1,
    "idle_runners_target_count": 2,
    "autoscaling_step": 2,
    "autoscaling_scaleout_evaluation_period": 120,
    "keypair_name": "my-key",
    "lambda_subnet_ids": ["subnet-lambda"],
    "allowed_drain_time": 600,
    # The module works a host's volume out, from its runners and their disk.
    "root_volume_size": 60,
}
# What 8.0.x took in runnerd, each with a value it took and the words that say what to write instead.
RUNNERD_OLD_INPUTS = {
    "hosts": (1, "Set runnerd.runners"),
    "slots": (3, "set runnerd.runners"),
    "slot_vcpus": (2, "it is runnerd.runner_vcpus now"),
    "slot_memory_gb": (4, "it is runnerd.runner_memory_gb now"),
}
# An apt repository of the runners' VMs that runnerd takes: a refusal test changes one of its keys.
RUNNER_APT_REPOSITORY = {
    "name": "example",
    "url": "https://apt.example.com/ubuntu/",
    "suite": "noble",
    "components": ["main"],
    "key_url": "https://apt.example.com/key.gpg",
    "key_fingerprint": "0123456789ABCDEF0123456789ABCDEF01234567",
}
# In every kind of refused value below: a caller may write a password or a token in any of them, and a plan's output
# goes to CI logs and pull request comments. No error may repeat it.
RUNNERD_SECRET = "hunter2"
# Contents that runnerd refuses when it reads its config, by the input they are in: each value with what the plan's
# error says of it, after the input and the value's index in it. None: the plan has nothing against it. A value is a
# package, an image, or a repository's changed keys; what isn't a dict takes the place of a repository.
RUNNERD_REFUSED_CONTENTS = {
    "runner_packages": [
        ("Golang", " isn't a Debian package name"),
        ("g", " isn't a Debian package name"),
        # apt-get install reads a trailing - as a package to remove, and a leading one as an option.
        ("golang-", " isn't a Debian package name"),
        ("-golang", " isn't a Debian package name"),
        ("golang nodejs", " isn't a Debian package name"),
        ("golang;id", " isn't a Debian package name"),
        ("$(id)", " isn't a Debian package name"),
        # The end of the name is the end of the text, not the place before a last line feed.
        ("golang\n", " isn't a Debian package name"),
        (
            f"https://ci:{RUNNERD_SECRET}@apt.example.com/tool.deb",
            " isn't a Debian package name",
        ),
        # runnerd takes strings only. Terraform would turn these into strings, and hide them, for a list(string).
        (12, " isn't a string"),
        (True, " isn't a string"),
        (None, " isn't a string"),
        ({"tool": RUNNERD_SECRET}, " isn't a string"),
    ],
    "runner_prepull_images": [
        ("postgres 18", " isn't an image"),
        ("Postgres:18", " isn't an image"),
        ("postgres:18;id", " isn't an image"),
        ("postgres@sha256:abc", " isn't an image"),
        ("-postgres", " isn't an image"),
        (f"ci:{RUNNERD_SECRET}@registry.example.com/tool:1", " isn't an image"),
        (f"ghcr.io/{RUNNERD_SECRET}/" + "a" * 250, " is over 255 characters"),
        (18, " isn't a string"),
        ([f"ci:{RUNNERD_SECRET}@registry.example.com/tool:1"], " isn't a string"),
    ],
    "runner_apt_repositories": [
        ({"name": "Example_1"}, ".name isn't a repository's name"),
        ({"name": "a" * 64}, ".name isn't a repository's name"),
        (
            {"name": f"https://ci:{RUNNERD_SECRET}@apt.example.com/"},
            ".name isn't a repository's name",
        ),
        (
            {"name": "http", "url": "http://apt.example.com/"},
            ".url isn't an https URL",
        ),
        # How a private repository's address is mostly written.
        (
            {
                "name": "password",
                "url": f"https://ci:{RUNNERD_SECRET}@apt.example.com/",
            },
            ".url isn't an https URL",
        ),
        (
            {"name": "query", "url": f"https://apt.example.com/?a={RUNNERD_SECRET}"},
            ".url isn't an https URL",
        ),
        (
            {
                "name": "key-token",
                "key_url": f"https://apt.example.com/key?token={RUNNERD_SECRET}",
            },
            ".key_url isn't an https URL",
        ),
        (
            {"name": "fragment", "key_url": "https://apt.example.com/key#1"},
            ".key_url isn't an https URL",
        ),
        (
            {"name": "suite", "suite": f"no {RUNNERD_SECRET}"},
            ".suite isn't a suite or a component",
        ),
        (
            {"name": "no-components", "components": []},
            ".components must be a list of one or more",
        ),
        (
            {"name": "components-a-string", "components": f"main {RUNNERD_SECRET}"},
            ".components must be a list of one or more",
        ),
        (
            {"name": "component-a-number", "components": ["main", 1.5]},
            ".components[1] isn't a string",
        ),
        (
            {"name": "component", "components": ["main", f"non {RUNNERD_SECRET}"]},
            ".components[1] isn't a suite or a component",
        ),
        (
            {"name": "short-fingerprint", "key_fingerprint": "0123456789ABCDEF"},
            ".key_fingerprint isn't a key's full fingerprint",
        ),
        (
            {
                "name": "spaced-fingerprint",
                "key_fingerprint": "0123 4567 89AB CDEF 0123 4567 89AB CDEF 0123 4567",
            },
            ".key_fingerprint isn't a key's full fingerprint",
        ),
        (
            {"name": "not-a-fingerprint", "key_fingerprint": RUNNERD_SECRET},
            ".key_fingerprint isn't a key's full fingerprint",
        ),
        ({"name": "suite-a-number", "suite": 24.04}, ".suite isn't a string"),
        (
            {"name": "url-an-object", "url": {"password": RUNNERD_SECRET}},
            ".url isn't a string",
        ),
        # A key that runnerd doesn't take, by its name alone. An object type would drop it without a word.
        (
            {"name": "unknown-key", "password": RUNNERD_SECRET},
            " has password, which runnerd doesn't take",
        ),
        (
            {"name": "unknown-keys", "arch": "amd64", "Suite": None},
            " has Suite, arch, which runnerd doesn't take",
        ),
        # Two of one name: the second would take the first's keyring and source.
        ({"name": "example"}, None),
        ({"name": "example"}, ".name is an earlier repository's name too"),
        (None, " isn't a repository"),
        (
            f"deb https://ci:{RUNNERD_SECRET}@apt.example.com/ noble main",
            " isn't a repository",
        ),
    ],
}
# The numbers of runnerd, each one that the mode refuses. The module divides by three of them.
RUNNERD_REFUSED_NUMBERS = {
    "runners": 0,
    "runner_vcpus": 0,
    "runner_memory_gb": 0,
    "runner_disk_gb": -1,
}
# What isn't a list at all, by input: runnerd takes each only as a list.
RUNNERD_CONTENTS_NOT_LISTS = {
    "runner_packages": f"golang {RUNNERD_SECRET}",
    "runner_prepull_images": {
        "tool": f"ci:{RUNNERD_SECRET}@registry.example.com/tool:1"
    },
    "runner_apt_repositories": {**RUNNER_APT_REPOSITORY, "password": RUNNERD_SECRET},
}
# Contents that runnerd takes: every form at its edges.
RUNNERD_CONTENTS = {
    "runner_packages": ["golang", "g++", "libstdc++6", "python3.12", "0ad", "a."],
    "runner_prepull_images": [
        "postgres:18",
        "ghcr.io/owner/tool:1.2",
        "localhost:5000/team/tool_1",
        "postgres@sha256:" + "a" * 64,
        "registry.example.com:5000/team/a-b__c.d:v1@sha256:" + "0" * 64,
        # 255 characters is the longest.
        "ghcr.io/" + "a" * 247,
    ],
    "runner_apt_repositories": [
        RUNNER_APT_REPOSITORY,
        {
            **RUNNER_APT_REPOSITORY,
            "name": "a" * 63,
            "url": "https://apt.example.com:8443",
            "suite": "noble-updates_1.0",
            "components": ["main", "non-free"],
            # runnerd reads a fingerprint in either case, and a newer key's has 64 digits.
            "key_fingerprint": "0123456789abcdef" * 4,
        },
        {
            **RUNNER_APT_REPOSITORY,
            "name": "0-lower",
            "key_fingerprint": "0123456789abcdef0123456789abcdef01234567",
        },
    ],
}


# An AWS provider that configures with no AWS account. Without credentials the provider fails
# to configure, and Terraform stops before it expands any count or for_each that needs it.
# With these, every AWS call is refused (401), after Terraform has expanded them.
DUMMY_AWS_PROVIDER = [
    'provider "aws" {',
    '  region                      = "us-west-2"',
    '  access_key                  = "dummy"',
    '  secret_key                  = "dummy"',
    "  skip_credentials_validation = true",
    "  skip_requesting_account_id  = true",
    "  skip_metadata_api_check     = true",
    "  max_retries                 = 1",
    "}",
]


@dataclass(frozen=True)
class KnownAfterApply:
    """
    A module argument whose value Terraform learns only at apply.

    That is what a caller passes when it creates the credential in the same apply, as
    ``test_data/actions-runner`` creates its token secret. The validation root passes the
    output of a new ``terraform_data`` resource, which is unknown at plan.

    :param value: The value the argument has after apply.
    """

    value: str


def _terraform(
    args: List[str], cwd: str, aws_credentials: Optional[Dict[str, str]] = None
) -> subprocess.CompletedProcess:
    """
    Run terraform in ``cwd`` with no AWS credentials or configuration available, or with only the given ones.

    :param args: Terraform arguments, e.g. ``["plan", "-no-color"]``.
    :param cwd: Directory with the root module.
    :param aws_credentials: ``AWS_ACCESS_KEY_ID``, ``AWS_SECRET_ACCESS_KEY`` and ``AWS_SESSION_TOKEN``, by name, for
        a plan that reads data sources in the test account. ``None`` for none.
    :return: The completed process, with stdout and stderr captured as text.
    """
    env = {
        key: value for key, value in os.environ.items() if not key.startswith("AWS_")
    }
    env.update(
        {
            "AWS_CONFIG_FILE": os.devnull,
            "AWS_SHARED_CREDENTIALS_FILE": os.devnull,
            "AWS_EC2_METADATA_DISABLED": "true",
            **(aws_credentials or {}),
        }
    )
    return subprocess.run(
        ["terraform", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _write_validation_root(
    root_dir: str,
    arguments: Dict[str, Any],
    credentials: Optional[Dict[str, Any]] = None,
    dummy_aws_provider: bool = False,
    aws_region: Optional[str] = None,
    outputs: Iterable[str] = (),
) -> None:
    """
    Write a root module that calls this module with the given arguments as literals.

    The values are literals, not root variables, so that Terraform validates them
    before planning. The required inputs are placeholders that are never used.

    :param root_dir: Directory to write ``main.tf`` into.
    :param arguments: Module arguments to pass besides the required ones, by name.
        Each value is written as a JSON literal.
    :param credentials: The GitHub credential inputs, by name, written the same way.
        ``None`` passes ``DEFAULT_CREDENTIALS``, a token secret; ``{}`` passes none. A
        ``KnownAfterApply`` value is passed as the output of a ``terraform_data`` resource.
    :param dummy_aws_provider: Configure the AWS provider with ``DUMMY_AWS_PROVIDER``, so that
        the plan gets as far as expanding count and for_each.
    :param aws_region: Configure the AWS provider for this region, for a plan with the test account's credentials
        that reads the module's data sources.
    :param outputs: The module's outputs that the root passes on, by name.
    """
    if credentials is None:
        credentials = DEFAULT_CREDENTIALS
    lines = list(DUMMY_AWS_PROVIDER) if dummy_aws_provider else []
    if aws_region:
        lines += ['provider "aws" {', f'  region = "{aws_region}"', "}"]
    module_lines = [
        'module "actions-runner" {',
        # A module source is a path with "/", on Windows too.
        f'  source                  = "{Path(osp.relpath(REPO_ROOT, root_dir)).as_posix()}"',
        '  environment             = "development"',
        f'  github_org_name         = "{GITHUB_ORG_NAME}"',
        '  subnet_ids              = ["subnet-placeholder"]',
        '  alarm_emails            = ["placeholder@example.com"]',
    ]
    for name, value in {**credentials, **arguments}.items():
        if isinstance(value, KnownAfterApply):
            lines += [
                f'resource "terraform_data" "{name}" {{',
                f"  input = {json.dumps(value.value)}",
                "}",
            ]
            module_lines.append(f"  {name} = terraform_data.{name}.output")
        else:
            module_lines.append(f"  {name} = {json.dumps(value)}")
    lines += module_lines
    lines.append("}")
    for name in outputs:
        lines += [
            f'output "{name}" {{',
            f"  value = module.actions-runner.{name}",
            "}",
        ]
    with open(osp.join(root_dir, "main.tf"), "w") as fp:
        fp.write("\n".join(lines) + "\n")


def _plan_validation_root(
    root_dir: str, aws_credentials: Optional[Dict[str, str]] = None
) -> str:
    """
    Run ``terraform plan`` on the validation root, which has no AWS account to reach, or only to read from.

    The plan always fails: without credentials, the AWS provider can't be configured. Terraform
    still evaluates the module's variable validations and the preconditions that don't depend on
    the AWS provider, so their errors are in the output. With the test account's credentials, the
    data sources are read, and the placeholder subnet fails the plan: nothing is ever created.

    :param root_dir: Directory with the initialized validation root.
    :param aws_credentials: The test account's credentials, for a root written with ``aws_region``. ``None`` for none.
    :return: The plan's stdout and stderr, with whitespace collapsed, because Terraform wraps
        diagnostic messages.
    """
    result = _terraform(
        ["plan", "-input=false", "-no-color"], root_dir, aws_credentials
    )
    output = result.stdout + result.stderr
    LOG.info("terraform plan output:\n%s", output)
    assert result.returncode != 0, output
    return " ".join(output.split())


@pytest.fixture(scope="module")
def validation_root(tmp_path_factory) -> str:
    """
    Initialize a root module that calls this module, once for all validation tests.

    :return: Path to the initialized root module directory.
    """
    root_dir = str(tmp_path_factory.mktemp("variable-validation"))
    _write_validation_root(root_dir, {"python_version": DEFAULT_PYTHON_VERSION})
    result = _terraform(["init", "-input=false", "-no-color"], root_dir)
    assert result.returncode == 0, result.stdout + result.stderr
    return root_dir


@pytest.mark.parametrize(
    "arguments, credentials, expected_errors",
    [
        # lambda-monitored 2.x only supports the Amazon Linux 2023 runtimes. It rejects
        # python3.11 too, so only PYTHON_VERSION_ERROR shows this module does.
        (
            {"python_version": "python3.11"},
            None,
            [
                "Invalid value for variable",
                "var.python_version is",
                PYTHON_VERSION_ERROR,
            ],
        ),
        # Issue #111: the instance role is named from the pool, and role_name is gone.
        # A caller who still passes it, as 5.0.0 callers do, must be told at plan.
        (
            {"role_name": "actions-runner-noble"},
            None,
            [
                "Unsupported argument",
                'An argument named "role_name" is not expected here.',
            ],
        ),
        # SEC-46: the Lambdas need exactly one way to authenticate to GitHub.
        ({}, {}, ["Resource precondition failed", CREDENTIALS_NONE_ERROR]),
        # A KMS pool's Lambdas must not be able to read a token or a PEM.
        (
            {},
            {
                "github_app_kms_key_arn": KMS_KEY_ARN,
                "github_app_id": GH_APP_ID,
                "github_token_secret_arn": TOKEN_SECRET_ARN,
            },
            ["Resource precondition failed", CREDENTIALS_KMS_COMBINED_ERROR],
        ),
        (
            {},
            {
                "github_app_kms_key_arn": KMS_KEY_ARN,
                "github_app_id": GH_APP_ID,
                "github_app_pem_secret_arn": PEM_SECRET_ARN,
            },
            ["Resource precondition failed", CREDENTIALS_KMS_COMBINED_ERROR],
        ),
        # The App JWT names the App, so App authentication needs its ID.
        (
            {},
            {"github_app_kms_key_arn": KMS_KEY_ARN},
            ["Resource precondition failed", CREDENTIALS_APP_ID_ERROR],
        ),
        (
            {},
            {"github_app_pem_secret_arn": PEM_SECRET_ARN},
            ["Resource precondition failed", CREDENTIALS_APP_ID_ERROR],
        ),
        # The Lambdas' kms:Sign grant is on the key ARN, which an alias ARN or a key ID
        # wouldn't match.
        (
            {},
            {
                "github_app_kms_key_arn": "arn:aws:kms:us-west-2:123456789012:alias/github-app",
                "github_app_id": GH_APP_ID,
            },
            [
                "Invalid value for variable",
                "var.github_app_kms_key_arn is",
                KMS_KEY_ARN_ERROR,
            ],
        ),
        (
            {},
            {
                "github_app_kms_key_arn": "1234abcd-12ab-34cd-56ef-1234567890ab",
                "github_app_id": GH_APP_ID,
            },
            [
                "Invalid value for variable",
                "var.github_app_kms_key_arn is",
                KMS_KEY_ARN_ERROR,
            ],
        ),
    ],
    ids=[
        "python-3.11",
        "role-name-removed",
        "no-credentials",
        "kms-with-token",
        "kms-with-pem",
        "kms-without-app-id",
        "pem-without-app-id",
        "kms-alias-arn",
        "kms-key-id",
    ],
)
def test_invalid_input_fails_at_plan(
    validation_root, arguments, credentials, expected_errors
):
    """An argument this module rejects fails at plan, with this module's own error."""
    _write_validation_root(validation_root, arguments, credentials)
    flat_output = _plan_validation_root(validation_root)

    for expected_error in expected_errors:
        assert expected_error in flat_output, flat_output
    # Only the rule under test fires, so each case would fail without its own rule.
    for other_error in MODULE_INPUT_ERRORS:
        if other_error not in expected_errors:
            assert other_error not in flat_output, flat_output


# SEC-95, item 3: what a runnerd pool's plan refuses without reading AWS. Each case is RUNNERD_ARGUMENTS with
# RUNNERD_CREDENTIALS, but for one change.
RUNNERD_REFUSALS = [
    # The host signs the GitHub App's JWT in KMS: no other credential, and not without the App's ID.
    pytest.param(
        RUNNERD_ARGUMENTS,
        {"github_token_secret_arn": TOKEN_SECRET_ARN},
        ["Resource precondition failed", RUNNERD_CREDENTIALS_ERROR],
        id="runnerd-with-token",
    ),
    pytest.param(
        RUNNERD_ARGUMENTS,
        {"github_app_pem_secret_arn": PEM_SECRET_ARN, "github_app_id": GH_APP_ID},
        ["Resource precondition failed", RUNNERD_CREDENTIALS_ERROR],
        id="runnerd-with-pem",
    ),
    pytest.param(
        RUNNERD_ARGUMENTS,
        {**RUNNERD_CREDENTIALS, "github_token_secret_arn": TOKEN_SECRET_ARN},
        [
            "Resource precondition failed",
            CREDENTIALS_KMS_COMBINED_ERROR,
            RUNNERD_CREDENTIALS_ERROR,
        ],
        id="runnerd-with-kms-and-token",
    ),
    pytest.param(
        RUNNERD_ARGUMENTS,
        {"github_app_kms_key_arn": KMS_KEY_ARN},
        [
            "Resource precondition failed",
            CREDENTIALS_APP_ID_ERROR,
            RUNNERD_CREDENTIALS_ERROR,
        ],
        id="runnerd-kms-without-app-id",
    ),
    pytest.param(
        RUNNERD_ARGUMENTS,
        {},
        [
            "Resource precondition failed",
            CREDENTIALS_NONE_ERROR,
            RUNNERD_CREDENTIALS_ERROR,
        ],
        id="runnerd-without-credentials",
    ),
    # An input only a pool with the mode off reads, set to anything but its default, so a caller isn't misled.
    *[
        pytest.param(
            {**RUNNERD_ARGUMENTS, name: value},
            RUNNERD_CREDENTIALS,
            [
                "Resource precondition failed",
                RUNNERD_MODE_OFF_INPUTS_ERROR,
                f"reads them: {name}.",
            ],
            id=f"runnerd-with-{name}",
        )
        for name, value in RUNNERD_MODE_OFF_INPUTS.items()
    ],
    # The host's role is item 7's grants and nothing else.
    pytest.param(
        {
            **RUNNERD_ARGUMENTS,
            "extra_policies": {"read_only": "arn:aws:iam::aws:policy/ReadOnlyAccess"},
        },
        RUNNERD_CREDENTIALS,
        ["Resource precondition failed", RUNNERD_ROLE_GRANTS_ERROR],
        id="runnerd-with-extra-policies",
    ),
    pytest.param(
        {
            **RUNNERD_ARGUMENTS,
            "extra_instance_profile_permissions": json.dumps(
                {
                    "Version": "2012-10-17",
                    "Statement": [
                        {"Effect": "Allow", "Action": "s3:GetObject", "Resource": "*"}
                    ],
                }
            ),
        },
        RUNNERD_CREDENTIALS,
        ["Resource precondition failed", RUNNERD_ROLE_GRANTS_ERROR],
        id="runnerd-with-extra-instance-profile-permissions",
    ),
    # An APT repository's credentials come from a secret, which the host's role can't read.
    pytest.param(
        {
            **RUNNERD_ARGUMENTS,
            "extra_repos": {
                "private": {
                    "source": "deb [signed-by=$KEY_FILE] https://apt.example.com noble main",
                    "key": "placeholder",
                    "machine": "apt.example.com",
                    "authFrom": TOKEN_SECRET_ARN,
                }
            },
        },
        RUNNERD_CREDENTIALS,
        ["Resource precondition failed", RUNNERD_APT_AUTH_ERROR],
        id="runnerd-with-apt-auth",
    ),
    # A runner's size and the number of runners are whole and at least 1.
    *[
        pytest.param(
            {**RUNNERD_ARGUMENTS, "runnerd": {setting: value}},
            RUNNERD_CREDENTIALS,
            [
                "Resource precondition failed",
                RUNNERD_INPUT_ERROR,
                f"{setting} {value}",
            ],
            id=f"runnerd-{setting}-{value}",
        )
        for setting, value in [
            ("runners", 0),
            ("runner_vcpus", 0),
            ("runner_memory_gb", 0),
            ("runner_disk_gb", 0),
            ("runners", 1.5),
            ("runner_memory_gb", 0.5),
        ]
    ],
    # 8.0.x's names are refused, not ignored: Terraform would drop them without a word, and the pool would get the
    # defaults. Each error names the input to write instead.
    *[
        pytest.param(
            {**RUNNERD_ARGUMENTS, "runnerd": {name: value}},
            RUNNERD_CREDENTIALS,
            [
                "Resource precondition failed",
                RUNNERD_OLD_INPUTS_ERROR,
                f"runnerd.{name}:",
                instead,
            ],
            id=f"runnerd-old-{name}",
        )
        for name, (value, instead) in RUNNERD_OLD_INPUTS.items()
    ],
    # The call that 8.0.1's documentation showed.
    pytest.param(
        {
            **RUNNERD_ARGUMENTS,
            "root_volume_size": 60,
            "runnerd": {
                "hosts": 1,
                "slots": 3,
                "slot_vcpus": 2,
                "slot_memory_gb": 4,
                "extra_instance_types": ["m7i.xlarge", "c7i.2xlarge"],
            },
        },
        RUNNERD_CREDENTIALS,
        [
            "Resource precondition failed",
            RUNNERD_OLD_INPUTS_ERROR,
            *[f"runnerd.{name}:" for name in RUNNERD_OLD_INPUTS],
            *[instead for _, instead in RUNNERD_OLD_INPUTS.values()],
            RUNNERD_MODE_OFF_INPUTS_ERROR,
            "reads them: root_volume_size.",
        ],
        id="runnerd-8.0.1-documented-call",
    ),
    # What a job finds in its VM: a value that runnerd would refuse fails the plan, which says where it is. One plan for
    # each input, with every refused value in it.
    *[
        pytest.param(
            {
                **RUNNERD_ARGUMENTS,
                "runnerd": {
                    name: [
                        (
                            {**RUNNER_APT_REPOSITORY, **value}
                            if name == "runner_apt_repositories"
                            and isinstance(value, dict)
                            else value
                        )
                        for value, _ in refused
                    ]
                },
            },
            RUNNERD_CREDENTIALS,
            [
                "Resource precondition failed",
                RUNNERD_CONTENTS_ERROR,
                *[
                    f"runnerd.{name}[{index}]{said}"
                    for index, (_, said) in enumerate(refused)
                    if said
                ],
            ],
            id=f"runnerd-{name}".replace("_", "-"),
        )
        for name, refused in RUNNERD_REFUSED_CONTENTS.items()
    ],
    # A repository without some of its six keys.
    pytest.param(
        {
            **RUNNERD_ARGUMENTS,
            "runnerd": {
                "runner_apt_repositories": [
                    {
                        key: value
                        for key, value in RUNNER_APT_REPOSITORY.items()
                        if key not in ("key_url", "key_fingerprint")
                    },
                    {
                        key: value
                        for key, value in RUNNER_APT_REPOSITORY.items()
                        if key != "name"
                    },
                ]
            },
        },
        RUNNERD_CREDENTIALS,
        [
            "Resource precondition failed",
            RUNNERD_CONTENTS_ERROR,
            "runnerd.runner_apt_repositories[0] lacks key_fingerprint, key_url.",
            "runnerd.runner_apt_repositories[1] lacks name.",
        ],
        id="runnerd-runner-apt-repositories-without-a-key",
    ),
    pytest.param(
        {**RUNNERD_ARGUMENTS, "runnerd": RUNNERD_CONTENTS_NOT_LISTS},
        RUNNERD_CREDENTIALS,
        [
            "Resource precondition failed",
            RUNNERD_CONTENTS_ERROR,
            *[f"runnerd.{name} must be a list" for name in RUNNERD_CONTENTS_NOT_LISTS],
        ],
        id="runnerd-contents-not-lists",
    ),
]


@pytest.mark.parametrize("arguments, credentials, expected_errors", RUNNERD_REFUSALS)
def test_runnerd_invalid_input_fails_at_plan(
    validation_root: str,
    arguments: Dict[str, Any],
    credentials: Dict[str, Any],
    expected_errors: List[str],
) -> None:
    """
    A runnerd pool's input that the mode rejects fails at plan, with the mode's own error, and reads no AWS. The error
    never repeats a secret that is in the input.

    :param validation_root: Directory with the initialized validation root.
    :param arguments: The module's arguments.
    :param credentials: Its GitHub credential inputs.
    :param expected_errors: What the plan must say. It may say no other rule's error.
    """
    _write_validation_root(validation_root, arguments, credentials)
    flat_output = _plan_validation_root(validation_root)

    for expected_error in expected_errors:
        assert expected_error in flat_output, flat_output
    for other_error in MODULE_INPUT_ERRORS:
        if other_error not in expected_errors:
            assert other_error not in flat_output, flat_output
    assert RUNNERD_SECRET not in flat_output, flat_output


@pytest.fixture(scope="module")
def aws_validation_root(tmp_path_factory, aws_region) -> str:
    """
    Initialize a root module that calls this module with an AWS provider for the test's region.

    A plan of it reads the module's data sources with the test account's credentials, and fails on the
    placeholder subnet: it creates nothing.

    :return: Path to the initialized root module directory.
    """
    root_dir = str(tmp_path_factory.mktemp("runnerd-instance-types"))
    _write_validation_root(
        root_dir, RUNNERD_ARGUMENTS, RUNNERD_CREDENTIALS, aws_region=aws_region
    )
    result = _terraform(["init", "-input=false", "-no-color"], root_dir)
    assert result.returncode == 0, result.stdout + result.stderr
    return root_dir


@pytest.mark.parametrize(
    "case",
    [
        "type-without-nested-virtualization",
        "extra-type-without-nested-virtualization",
        "runner-exceeds-memory",
        "runner-exceeds-an-extra-types-memory",
        "runner-exceeds-vcpus",
        "fits",
    ],
)
def test_runnerd_instance_type_checked_at_plan(
    aws_validation_root: str, boto3_session: boto3.Session, aws_region: str, case: str
) -> None:
    """
    SEC-95: a runnerd pool's plan refuses an instance type without nested virtualization, one without the memory for
    one runner beside the host's own 2 GiB, and one with fewer vCPUs than one runner, whether it is instance_type or
    one of runnerd.extra_instance_types. The error names the type and what it lacks.

    EC2 tells which types have the feature, so Terraform can, and the plan reads it in the test account.
    The plan creates nothing.

    :param aws_validation_root: Directory with the initialized validation root, with an AWS provider.
    :param boto3_session: Session with the test role's credentials.
    :param aws_region: The test's region.
    :param case: What is wrong with the instance types, or ``fits``.
    """
    types = NestedVirtualizationTypes(
        boto3_session.client("ec2", region_name=aws_region)
    )
    supported = types.supported
    assert supported, f"No candidate type has nested virtualization in {aws_region}"
    host_type = supported[0]
    host = types.describe(host_type)
    host_vcpus = host["VCpuInfo"]["DefaultVCpus"]
    host_memory_gib = host["MemoryInfo"]["SizeInMiB"] // 1024
    without = NestedVirtualizationTypes.WITHOUT_FEATURE
    assert not types.has_feature(
        without
    ), f"{without} has nested virtualization in {aws_region}: pick another type for this test"
    # One runner of 1 vCPU and 1 GiB fits every type here, t3a.large included: a case about the feature fails on it
    # alone.
    small_runner = {"runners": 1, "runner_vcpus": 1, "runner_memory_gb": 1}
    # The most vCPUs and the most memory a runner can have on every supported type.
    fewest_vcpus = min(
        types.describe(instance_type)["VCpuInfo"]["DefaultVCpus"]
        for instance_type in supported
    )
    least_memory_gib = min(
        types.describe(instance_type)["MemoryInfo"]["SizeInMiB"] // 1024
        for instance_type in supported
    )
    # A type with more memory than the first one, for a runner that fits the first and not this one's sibling.
    smaller = types.SMALLER
    smaller_memory_gib = types.describe(smaller)["MemoryInfo"]["SizeInMiB"] // 1024
    assert smaller_memory_gib < host_memory_gib, (smaller, host_type)

    arguments, expected_errors = {
        "type-without-nested-virtualization": (
            {"instance_type": without, "runnerd": small_runner},
            [RUNNERD_NESTED_VIRTUALIZATION_ERROR, f"Instance type {without}"],
        ),
        "extra-type-without-nested-virtualization": (
            {
                "instance_type": host_type,
                "runnerd": {**small_runner, "extra_instance_types": [without]},
            },
            [RUNNERD_NESTED_VIRTUALIZATION_ERROR, f"Instance type {without}"],
        ),
        # The runners' memory can't be shared, and the host keeps 2 GiB: one GiB more than the rest doesn't fit.
        "runner-exceeds-memory": (
            {
                "instance_type": host_type,
                "runnerd": {"runners": 1, "runner_memory_gb": host_memory_gib - 1},
            },
            [
                RUNNERD_MEMORY_ERROR,
                f"Instance type {host_type}",
                "runnerd.runner_memory_gb",
            ],
        ),
        # Every type must fit a runner, not only the first: the one that doesn't is the one named.
        "runner-exceeds-an-extra-types-memory": (
            {
                "instance_type": host_type,
                "runnerd": {
                    "runners": 1,
                    "runner_memory_gb": smaller_memory_gib - 1,
                    "extra_instance_types": [smaller],
                },
            },
            [
                RUNNERD_MEMORY_ERROR,
                f"Instance type {smaller}",
                "runnerd.runner_memory_gb",
            ],
        ),
        # The runners share the host's vCPUs, but no runner can have more than the host.
        "runner-exceeds-vcpus": (
            {
                "instance_type": host_type,
                "runnerd": {
                    "runners": 1,
                    "runner_vcpus": host_vcpus + 1,
                    "runner_memory_gb": 1,
                },
            },
            [RUNNERD_VCPUS_ERROR, f"Instance type {host_type}", "runnerd.runner_vcpus"],
        ),
        # As many vCPUs as the smallest type has, and all of its memory but the host's 2 GiB, to the last MiB: both
        # limits are inclusive.
        "fits": (
            {
                "instance_type": host_type,
                "runnerd": {
                    "runners": 1,
                    "runner_vcpus": fewest_vcpus,
                    "runner_memory_gb": least_memory_gib - 2,
                    "extra_instance_types": supported[1:],
                },
            },
            [],
        ),
    }[case]
    _write_validation_root(
        aws_validation_root,
        {**RUNNERD_ARGUMENTS, **arguments},
        RUNNERD_CREDENTIALS,
        aws_region=aws_region,
    )
    flat_output = _plan_validation_root(
        aws_validation_root, RunnerdInputs(boto3_session, aws_region).aws_credentials
    )

    for expected_error in expected_errors:
        assert expected_error in flat_output, flat_output
    for other_error in MODULE_INPUT_ERRORS:
        if other_error not in expected_errors:
            assert other_error not in flat_output, flat_output


# What the runnerd_pool output reads: EC2's report of the instance types, and the image. A plan of these alone creates
# nothing and needs no subnet, and Terraform keeps a root output whose every resource is among a plan's targets.
RUNNERD_POOL_TARGETS = [
    "module.actions-runner.data.aws_ec2_instance_type.runnerd",
    "module.actions-runner.data.aws_ami.selected",
    "module.actions-runner.data.aws_ami.ubuntu",
]


@dataclass(frozen=True)
class RunnerdPool:
    """
    A runnerd pool as its caller asks for it, and what the module must work out for it.

    :param instance_type: ``instance_type``.
    :param runners: ``runnerd.runners``.
    :param runner: A runner's vCPUs, its memory in GiB and its disk in GB.
    :param hosts: The hosts the module must work out.
    :param runners_per_host: The runners of each host.
    :param root_volume_size: A host's root volume, in GB.
    :param extra_instance_types: ``runnerd.extra_instance_types``.
    """

    instance_type: str
    runners: int
    runner: Tuple[int, int, int]
    hosts: int
    runners_per_host: int
    root_volume_size: int
    extra_instance_types: Tuple[str, ...] = ()

    # --- Public properties ---

    @property
    def arguments(self) -> Dict[str, Any]:
        """
        :return: The module's arguments for the pool, with no ``ami_id``: Canonical's image, which the module looks up.
        """
        vcpus, memory_gb, disk_gb = self.runner
        return {
            "enable_runnerd": True,
            "instance_type": self.instance_type,
            "runnerd": {
                "runners": self.runners,
                "runner_vcpus": vcpus,
                "runner_memory_gb": memory_gb,
                "runner_disk_gb": disk_gb,
                "extra_instance_types": list(self.extra_instance_types),
            },
        }

    @property
    def output(self) -> Dict[str, int]:
        """
        :return: The ``runnerd_pool`` output the module must give.
        """
        return {
            "hosts": self.hosts,
            "runners_per_host": self.runners_per_host,
            "runners": self.hosts * self.runners_per_host,
            "root_volume_size": self.root_volume_size,
        }

    # --- Public methods ---

    @staticmethod
    def planned(root_dir: str, aws_credentials: Dict[str, str]) -> Dict[str, int]:
        """
        Plan what the ``runnerd_pool`` output reads, and nothing else, in the validation root.

        :param root_dir: Directory with the initialized validation root, which passes the output on.
        :param aws_credentials: The test account's credentials, to read the instance types and the image.
        :return: The output's value in the plan.
        :raises AssertionError: If the plan fails, or would create or change anything.
        """
        plan_file = osp.join(root_dir, "runnerd-pool.tfplan")
        result = _terraform(
            [
                "plan",
                "-input=false",
                "-no-color",
                f"-out={plan_file}",
                *[f"-target={target}" for target in RUNNERD_POOL_TARGETS],
            ],
            root_dir,
            aws_credentials,
        )
        output = result.stdout + result.stderr
        LOG.info("terraform plan output:\n%s", output)
        assert result.returncode == 0, output
        shown = _terraform(["show", "-json", plan_file], root_dir, aws_credentials)
        assert shown.returncode == 0, shown.stdout + shown.stderr
        plan = json.loads(shown.stdout)
        assert not plan.get("resource_changes"), plan["resource_changes"]
        return plan["planned_values"]["outputs"]["runnerd_pool"]["value"]

    @staticmethod
    def plan_errors(flat_output: str) -> List[str]:
        """
        Return the errors of a plan of the validation root that the module makes itself. The others are the AWS
        provider's: the root has no account to read, or a subnet that isn't there, so reading a data source fails.

        :param flat_output: The plan's output, with whitespace collapsed.
        :return: The start of each error that isn't of a data source's reading.
        """
        return re.findall(
            r"\bError: (?!reading |no matching EC2 Subnet found)(.{1,200})", flat_output
        )


# SEC-95, slice 4: the hosts the module works out. The first eight are the ticket's own table, by EC2's report of the
# types: an m7i-flex.large has 2 vCPUs and 8 GiB, an xlarge 4 and 16, a 2xlarge 8 and 32, a c7i-flex.2xlarge 8 and 16.
RUNNERD_POOLS = [
    pytest.param(RunnerdPool("m7i-flex.xlarge", 3, (2, 4, 30), 1, 3, 125), id="3"),
    pytest.param(RunnerdPool("m7i-flex.xlarge", 4, (2, 4, 30), 2, 2, 90), id="4"),
    # Spread evenly, so one runner more than asked for.
    pytest.param(RunnerdPool("m7i-flex.xlarge", 5, (2, 4, 30), 2, 3, 125), id="5"),
    pytest.param(RunnerdPool("m7i-flex.xlarge", 6, (2, 4, 30), 2, 3, 125), id="6"),
    # The vCPUs decide: two runner vCPUs for each of the type's four.
    pytest.param(
        RunnerdPool("m7i-flex.xlarge", 2, (4, 4, 30), 1, 2, 90), id="2-of-4-vcpus"
    ),
    # The memory decides: 14 GiB beside the host's 2 fit one runner of 8.
    pytest.param(
        RunnerdPool("m7i-flex.xlarge", 2, (2, 8, 30), 2, 1, 55), id="2-of-8-gib"
    ),
    pytest.param(
        RunnerdPool("m7i-flex.large", 6, (2, 4, 30), 6, 1, 55), id="6-on-large"
    ),
    pytest.param(
        RunnerdPool("m7i-flex.2xlarge", 7, (2, 4, 50), 1, 7, 405), id="7-on-2xlarge"
    ),
    # One runner, on a type far larger than it needs: one host, with that one.
    pytest.param(
        RunnerdPool("m7i-flex.2xlarge", 1, (1, 1, 30), 1, 1, 55), id="1-on-2xlarge"
    ),
    # A runner that takes a host's memory to the last MiB: 14 GiB beside the host's 2, of 16.
    pytest.param(
        RunnerdPool("m7i-flex.xlarge", 2, (2, 14, 30), 2, 1, 55), id="to-the-last-mib"
    ),
    # Several types: every host gets the same runners, so the type that fits the fewest counts, wherever it is listed.
    pytest.param(
        RunnerdPool(
            "m7i-flex.2xlarge",
            6,
            (2, 4, 30),
            6,
            1,
            55,
            extra_instance_types=("m7i-flex.xlarge", "m7i-flex.large"),
        ),
        id="smallest-of-three-types",
    ),
    # Its vCPUs make a type the smallest, not its memory: both have 16 GiB, and the first has 8 vCPUs for the other's 4.
    pytest.param(
        RunnerdPool(
            "c7i-flex.2xlarge",
            4,
            (4, 2, 30),
            2,
            2,
            90,
            extra_instance_types=("m7i-flex.xlarge",),
        ),
        id="fewest-vcpus-of-two-types",
    ),
]


@pytest.fixture(scope="module")
def runnerd_pool_root(tmp_path_factory: pytest.TempPathFactory, aws_region: str) -> str:
    """
    Initialize a root module that calls this module with an AWS provider for the test's region, and passes its
    ``runnerd_pool`` output on.

    :param tmp_path_factory: Pytest's temporary directories.
    :param aws_region: The test's region.
    :return: Path to the initialized root module directory.
    """
    root_dir = str(tmp_path_factory.mktemp("runnerd-pool"))
    _write_validation_root(
        root_dir,
        RUNNERD_POOLS[0].values[0].arguments,
        RUNNERD_CREDENTIALS,
        aws_region=aws_region,
        outputs=["runnerd_pool"],
    )
    result = _terraform(["init", "-input=false", "-no-color"], root_dir)
    assert result.returncode == 0, result.stdout + result.stderr
    return root_dir


@pytest.mark.parametrize("pool", RUNNERD_POOLS)
def test_runnerd_pool_worked_out_at_plan(
    runnerd_pool_root: str,
    boto3_session: boto3.Session,
    aws_region: str,
    pool: RunnerdPool,
) -> None:
    """
    SEC-95, slice 4: the user says what a runner is and how many there are, and the module works out the hosts, the
    runners of each and a host's root volume, from what EC2 reports of the instance types.

    The pool boots Canonical's image, which the module looks up: no ``ami_id``. The plan reads EC2 in the test account
    and creates nothing.

    :param runnerd_pool_root: Directory with the initialized root module, which passes the output on.
    :param boto3_session: Session with the test role's credentials.
    :param aws_region: The test's region.
    :param pool: The pool, and what the module must work out for it.
    """
    _write_validation_root(
        runnerd_pool_root,
        pool.arguments,
        RUNNERD_CREDENTIALS,
        aws_region=aws_region,
        outputs=["runnerd_pool"],
    )
    planned = RunnerdPool.planned(
        runnerd_pool_root, RunnerdInputs(boto3_session, aws_region).aws_credentials
    )
    assert planned == pool.output, (pool, planned)


class TargetedPlanRoot:
    """
    A root module that calls this module, and its plans of some of the module's resources and nothing else.

    The pool's random name is in the root's state, so that a plan knows the names made from it. A random string is
    Terraform's own: AWS gets nothing.

    :param root_dir: The root module's directory, which is empty.
    :param aws_region: The test's region.
    :param aws_credentials: The test account's credentials: the resources' tags have the account.
    """

    _MODULE = "module.actions-runner"
    #: The resources to plan, and the module's outputs that the root passes on. A subclass names them.
    _TARGETS: Tuple[str, ...] = ()
    _OUTPUTS: Tuple[str, ...] = ()

    def __init__(
        self, root_dir: str, aws_region: str, aws_credentials: Dict[str, str]
    ) -> None:
        self._root_dir = root_dir
        self._aws_region = aws_region
        self._aws_credentials = aws_credentials
        self._write(RUNNERD_ARGUMENTS, RUNNERD_CREDENTIALS)
        self._run("init", "-input=false", "-no-color")
        self._run(
            "apply",
            "-input=false",
            "-no-color",
            "-auto-approve",
            f"-target={self._MODULE}.random_string.asg_name",
        )
        state = json.loads((Path(root_dir) / "terraform.tfstate").read_text())
        managed = [
            resource for resource in state["resources"] if resource["mode"] == "managed"
        ]
        assert [resource["type"] for resource in managed] == ["random_string"], managed
        #: The pool's random name.
        self.pool: str = managed[0]["instances"][0]["attributes"]["result"]

    # --- Public methods ---

    @staticmethod
    def changes(plan: Dict[str, Any]) -> List[Dict[str, Any]]:
        """
        :param plan: A plan of the root.
        :return: Every resource the plan would create or change.
        """
        return [
            change
            for change in plan["resource_changes"]
            if change["change"]["actions"] not in (["no-op"], ["read"])
        ]

    @classmethod
    def expressions(cls, plan: Dict[str, Any], address: str) -> Dict[str, Any]:
        """
        :param plan: A plan of the root.
        :param address: A resource or a data source of the module.
        :return: Its arguments, as the module's configuration has them.
        :raises AssertionError: Unless the module has it.
        """
        found = [
            resource["expressions"]
            for resource in cls._module(plan)["resources"]
            if resource["address"] == address
        ]
        assert len(found) == 1, (address, found)
        return found[0]

    def plan(
        self, arguments: Dict[str, Any], credentials: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """
        Plan the targets, and nothing else.

        :param arguments: The module's arguments besides the required ones.
        :param credentials: The GitHub credential inputs. None for a token secret.
        :return: The plan, as JSON. Its configuration is the whole module's.
        :raises AssertionError: If the plan fails.
        """
        self._write(arguments, credentials)
        plan_file = osp.join(self._root_dir, "targeted.tfplan")
        self._run(
            "plan",
            "-input=false",
            "-no-color",
            f"-out={plan_file}",
            *(f"-target={self._MODULE}.{target}" for target in self._TARGETS),
        )
        return json.loads(self._run("show", "-json", plan_file))

    # --- Private methods ---

    @staticmethod
    def _module(plan: Dict[str, Any]) -> Dict[str, Any]:
        """
        :param plan: A plan of the root.
        :return: The configuration of this module.
        """
        return plan["configuration"]["root_module"]["module_calls"]["actions-runner"][
            "module"
        ]

    def _run(self, *args: str) -> str:
        """
        :param args: Terraform's arguments.
        :return: What Terraform prints on stdout.
        :raises AssertionError: If it fails.
        """
        result = _terraform(list(args), self._root_dir, self._aws_credentials)
        assert result.returncode == 0, result.stdout + result.stderr
        return result.stdout

    def _write(
        self, arguments: Dict[str, Any], credentials: Optional[Dict[str, Any]]
    ) -> None:
        """
        :param arguments: The module's arguments besides the required ones.
        :param credentials: The GitHub credential inputs. None for a token secret.
        """
        _write_validation_root(
            self._root_dir,
            arguments,
            credentials,
            aws_region=self._aws_region,
            outputs=self._OUTPUTS,
        )


class RunnerdLogGroupRoot(TargetedPlanRoot):
    """
    A root module that passes the module's ``runnerd_log_group`` output on, and its plans of the log group.
    """

    _TARGETS = ("aws_cloudwatch_log_group.this",)
    _OUTPUTS = ("runnerd_log_group",)

    @classmethod
    def fact_references(cls, plan: Dict[str, Any]) -> List[str]:
        """
        :param plan: A plan of the root.
        :return: What the facts of the hosts' user data are made from, as the module's configuration names it.
        """
        userdata = cls._module(plan)["module_calls"]["runnerd_userdata"]
        return userdata["expressions"]["custom_facts"]["references"]

    @classmethod
    def grant(cls, plan: Dict[str, Any], sid: str) -> Dict[str, Any]:
        """
        :param plan: A plan of the root.
        :param sid: The ``Sid`` of a statement of the host's role.
        :return: The statement, as the module's configuration has it.
        :raises AssertionError: Unless the policy document has one such statement.
        """
        document = cls.expressions(plan, "data.aws_iam_policy_document.runnerd")
        statements = [
            statement
            for statement in document["statement"]
            if statement.get("sid") == {"constant_value": sid}
        ]
        assert len(statements) == 1, document
        return statements[0]


class AlarmsKeyRoot(TargetedPlanRoot):
    """
    A root module and its plans of the alarms topic's key. The topic itself is named after the Auto Scaling group, which
    needs a real subnet to plan, so a plan has only the topic's configuration.
    """

    _TARGETS = ("aws_kms_key.alarms", "aws_kms_alias.alarms")


@pytest.fixture(scope="module")
def runnerd_log_group_root(
    tmp_path_factory: pytest.TempPathFactory,
    boto3_session: boto3.Session,
    aws_region: str,
) -> RunnerdLogGroupRoot:
    """
    :param tmp_path_factory: Pytest's temporary directories.
    :param boto3_session: Session with the test role's credentials.
    :param aws_region: The test's region.
    :return: The initialized root module.
    """
    return RunnerdLogGroupRoot(
        str(tmp_path_factory.mktemp("runnerd-log-group")),
        aws_region,
        RunnerdInputs(boto3_session, aws_region).aws_credentials,
    )


@pytest.mark.parametrize("retention", [None, 90], ids=["default", "90-days"])
def test_runnerd_log_group_at_plan(
    runnerd_log_group_root: RunnerdLogGroupRoot,
    boto3_session: boto3.Session,
    retention: Optional[int],
) -> None:
    """
    SEC-95, slice 3: a runnerd pool gets one log group for its hosts, named after its Auto Scaling group, which keeps
    events for ``cloudwatch_log_group_retention`` days, has the module's tags and the caller's, and goes with the
    pool. The ``runnerd_log_group`` output has its name.

    The hosts' role may do two things, on what is made from this group's ARN, and their facts are made from the group
    too. The plan doesn't know the ARN or the user data yet: ``test_runnerd_mode`` checks both as AWS has them.

    :param runnerd_log_group_root: The initialized root module.
    :param boto3_session: Session with the test role's credentials.
    :param retention: ``cloudwatch_log_group_retention``, or None for its default.
    """
    arguments = {**RUNNERD_ARGUMENTS, "tags": {"team": "platform"}}
    if retention is not None:
        arguments["cloudwatch_log_group_retention"] = retention
    plan = runnerd_log_group_root.plan(arguments, RUNNERD_CREDENTIALS)
    changes = runnerd_log_group_root.changes(plan)
    assert [(change["type"], change["change"]["actions"]) for change in changes] == [
        ("aws_cloudwatch_log_group", ["create"])
    ], changes
    group = changes[0]["change"]["after"]
    name = f"{HostLogGroup.NAME_PREFIX}actions-runner-runnerd-{runnerd_log_group_root.pool}"
    assert group["name"] == name, group
    assert group["retention_in_days"] == (retention or 365), group
    assert group["kms_key_id"] is None, group
    assert group["skip_destroy"] is False, group
    assert group["tags"] == {
        "environment": "development",
        "service": "actions-runner",
        "account": boto3_session.client("sts").get_caller_identity()["Account"],
        "created_by_module": "infrahouse/actions-runner/aws",
        "team": "platform",
    }, group
    output = plan["output_changes"]["runnerd_log_group"]
    assert output["after"] == name, output

    grant = runnerd_log_group_root.grant(plan, "WriteHostLogs")
    assert set(grant) == {"sid", "actions", "resources"}, grant
    assert grant["actions"] == {
        "constant_value": ["logs:CreateLogStream", "logs:PutLogEvents"]
    }, grant
    assert grant["resources"] == {
        "references": [
            "aws_cloudwatch_log_group.this[0].arn",
            "aws_cloudwatch_log_group.this[0]",
            "aws_cloudwatch_log_group.this",
        ]
    }, grant
    facts = runnerd_log_group_root.fact_references(plan)
    assert "aws_cloudwatch_log_group.this" in facts, facts


def test_no_runnerd_log_group_with_the_mode_off(
    runnerd_log_group_root: RunnerdLogGroupRoot,
) -> None:
    """
    SEC-95, slice 3: a pool with the mode off gets no log group for hosts, and its ``runnerd_log_group`` is null.

    :param runnerd_log_group_root: The initialized root module.
    """
    plan = runnerd_log_group_root.plan({})
    changes = runnerd_log_group_root.changes(plan)
    assert not changes, changes
    output = plan["output_changes"]["runnerd_log_group"]
    assert output["after"] is None and output["after_unknown"] is False, output


@pytest.fixture(scope="module")
def alarms_key_root(
    tmp_path_factory: pytest.TempPathFactory,
    boto3_session: boto3.Session,
    aws_region: str,
) -> AlarmsKeyRoot:
    """
    :param tmp_path_factory: Pytest's temporary directories.
    :param boto3_session: Session with the test role's credentials.
    :param aws_region: The test's region.
    :return: The initialized root module.
    """
    return AlarmsKeyRoot(
        str(tmp_path_factory.mktemp("alarms-key")),
        aws_region,
        RunnerdInputs(boto3_session, aws_region).aws_credentials,
    )


@pytest.mark.parametrize(
    "arguments, credentials",
    [({}, None), (RUNNERD_ARGUMENTS, RUNNERD_CREDENTIALS)],
    ids=["mode-off", "runnerd"],
)
def test_alarms_topic_key_at_plan(
    alarms_key_root: AlarmsKeyRoot,
    boto3_session: boto3.Session,
    aws_region: str,
    arguments: Dict[str, Any],
    credentials: Optional[Dict[str, Any]],
) -> None:
    """
    Issue #135: in both modes, the module makes one KMS key for its alarms topic, and an alias that names the pool. The
    account's IAM policies administer the key, and CloudWatch may use it for this account's alarms: the policy has
    nothing else.

    :param alarms_key_root: The initialized root module.
    :param boto3_session: Session with the test role's credentials.
    :param aws_region: The test's region.
    :param arguments: The mode's arguments of the module.
    :param credentials: The mode's GitHub credential inputs, or None for a token secret.
    """
    account = boto3_session.client("sts").get_caller_identity()["Account"]
    pool = alarms_key_root.pool
    plan = alarms_key_root.plan(
        {**arguments, "tags": {"team": "platform"}}, credentials
    )
    changes = {
        change["address"].removeprefix("module.actions-runner."): change["change"]
        for change in alarms_key_root.changes(plan)
    }
    assert {address: change["actions"] for address, change in changes.items()} == {
        "aws_kms_key.alarms": ["create"],
        "aws_kms_alias.alarms": ["create"],
    }

    # A failed comparison is in CI's log, which is public: without the account.
    key = json.loads(
        json.dumps(changes["aws_kms_key.alarms"]["after"]).replace(account, "ACCOUNT")
    )
    assert key["enable_key_rotation"] is True
    assert key["deletion_window_in_days"] == 7
    assert pool in key["description"]
    assert key["tags"] == {
        "environment": "development",
        "service": "actions-runner",
        "account": "ACCOUNT",
        "created_by_module": "infrahouse/actions-runner/aws",
        "team": "platform",
    }
    policy = json.loads(key["policy"])
    assert policy["Statement"] == [
        {
            "Sid": "AccountAdministersTheKey",
            "Effect": "Allow",
            "Principal": {"AWS": "arn:aws:iam::ACCOUNT:root"},
            "Action": "kms:*",
            "Resource": "*",
            "Condition": {"StringEquals": {"kms:CallerAccount": "ACCOUNT"}},
        },
        {
            "Sid": "AlarmsPublishToTheTopic",
            "Effect": "Allow",
            "Principal": {"Service": "cloudwatch.amazonaws.com"},
            "Action": ["kms:GenerateDataKey*", "kms:Decrypt"],
            "Resource": "*",
            "Condition": {
                "StringEquals": {"aws:SourceAccount": "ACCOUNT"},
                "ArnLike": {
                    "aws:SourceArn": f"arn:aws:cloudwatch:{aws_region}:ACCOUNT:alarm:*"
                },
            },
        },
    ]

    alias = changes["aws_kms_alias.alarms"]["after"]
    assert alias["name"] == f"alias/actions-runner-alarms-{pool}"
    for address, argument, attribute in (
        ("aws_kms_alias.alarms", "target_key_id", "key_id"),
        ("aws_sns_topic.alarms", "kms_master_key_id", "arn"),
    ):
        expressions = alarms_key_root.expressions(plan, address)
        assert expressions[argument] == {
            "references": [f"aws_kms_key.alarms.{attribute}", "aws_kms_key.alarms"]
        }, expressions


def test_runnerd_root_volume_is_no_smaller_than_the_images(
    runnerd_pool_root: str, boto3_session: boto3.Session, aws_region: str
) -> None:
    """
    SEC-95, slice 4: with ``ami_id`` set, a host boots that image, and its root volume is never smaller than the
    image's own, which a launch template can't ask for.

    The image is one of Amazon's, whose volume is larger than what one small runner asks for. Nothing boots it.

    :param runnerd_pool_root: Directory with the initialized root module, which passes the output on.
    :param boto3_session: Session with the test role's credentials.
    :param aws_region: The test's region.
    """
    inputs = RunnerdInputs(boto3_session, aws_region)
    image_id, image_volume = inputs.large_image
    # 20 GB for the host, and 1 + 5 GB for its one runner.
    assert image_volume > 26, (image_id, image_volume)
    pool = RunnerdPool("m7i-flex.xlarge", 1, (1, 1, 1), 1, 1, image_volume)
    _write_validation_root(
        runnerd_pool_root,
        {**pool.arguments, "ami_id": image_id},
        RUNNERD_CREDENTIALS,
        aws_region=aws_region,
        outputs=["runnerd_pool"],
    )
    planned = RunnerdPool.planned(runnerd_pool_root, inputs.aws_credentials)
    assert planned == pool.output, (image_id, planned)


@pytest.mark.parametrize(
    "enabled, runners, disk_gb, volume_gb",
    [
        # EC2's largest gp3 volume has 65536 GB: 20 for the host, and the runner's disk with 5 beside it.
        pytest.param(True, 1, 65511, None, id="the-largest"),
        pytest.param(True, 1, 65512, 65537, id="one-gb-over"),
        # 30 GB for each of three runners, written in MB.
        pytest.param(True, 3, 30000, 90035, id="megabytes"),
        # A pool with the mode off ignores runnerd.
        pytest.param(False, 3, 30000, None, id="mode-off"),
    ],
)
def test_runnerd_volume_over_the_largest_refused_at_plan(
    aws_validation_root: str,
    boto3_session: boto3.Session,
    aws_region: str,
    enabled: bool,
    runners: int,
    disk_gb: int,
    volume_gb: Optional[int],
) -> None:
    """
    SEC-95, slice 4: a runner's disk with which a host's root volume would be larger than EC2 makes one fails the plan.
    Otherwise EC2 would refuse every host that the group launches.

    The pool boots Canonical's image, whose volume the plan reads. The root doesn't pass ``runnerd_pool`` on: the check
    is made whether or not the caller reads the output.

    :param aws_validation_root: Directory with the initialized validation root.
    :param boto3_session: Session with the test role's credentials.
    :param aws_region: The test's region.
    :param enabled: The module's ``enable_runnerd``.
    :param runners: The pool's runners, which fit on one m7i-flex.xlarge.
    :param disk_gb: A runner's disk.
    :param volume_gb: The volume that the plan refuses, ``None`` if it refuses none.
    """
    _write_validation_root(
        aws_validation_root,
        {
            "enable_runnerd": enabled,
            "instance_type": "m7i-flex.xlarge",
            "runnerd": {"runners": runners, "runner_disk_gb": disk_gb},
        },
        RUNNERD_CREDENTIALS,
        aws_region=aws_region,
    )
    flat_output = _plan_validation_root(
        aws_validation_root, RunnerdInputs(boto3_session, aws_region).aws_credentials
    )

    # The plan got as far as the account, whose placeholder subnet isn't there.
    assert "no matching EC2 Subnet found" in flat_output, flat_output
    if volume_gb is None:
        assert not RunnerdPool.plan_errors(flat_output), flat_output
    else:
        assert RUNNERD_VOLUME_ERROR in flat_output, flat_output
        assert f"a root volume of {volume_gb} GB" in flat_output, flat_output


@pytest.mark.parametrize(
    "arguments, credentials",
    [
        ({}, None),
        ({"python_version": "python3.13"}, None),
        ({}, {"github_token_secret_arn": TOKEN_SECRET_ARN}),
        (
            {},
            {"github_app_pem_secret_arn": PEM_SECRET_ARN, "github_app_id": GH_APP_ID},
        ),
        ({}, {"github_app_kms_key_arn": KMS_KEY_ARN, "github_app_id": GH_APP_ID}),
        # Multi-Region keys have IDs of another form.
        (
            {},
            {
                "github_app_kms_key_arn": "arn:aws:kms:us-west-2:123456789012:key/"
                "mrk-1234abcd12ab34cd56ef1234567890ab",
                "github_app_id": GH_APP_ID,
            },
        ),
        # A token and a PEM together worked before SEC-46, with the token in use, so they
        # still do, even without github_app_id.
        (
            {},
            {
                "github_token_secret_arn": TOKEN_SECRET_ARN,
                "github_app_pem_secret_arn": PEM_SECRET_ARN,
            },
        ),
        # SEC-95: a runnerd pool with the default runners, and with its own.
        (RUNNERD_ARGUMENTS, RUNNERD_CREDENTIALS),
        (
            {
                **RUNNERD_ARGUMENTS,
                "instance_type": "m7i-flex.2xlarge",
                "runnerd": {
                    "runners": 12,
                    "runner_vcpus": 2,
                    "runner_memory_gb": 4,
                    "runner_disk_gb": 50,
                    "extra_instance_types": ["m7i.2xlarge", "c7i.4xlarge"],
                },
            },
            RUNNERD_CREDENTIALS,
        ),
        # Without ami_id, the module looks Canonical's image up, as with the mode off.
        (
            {key: value for key, value in RUNNERD_ARGUMENTS.items() if key != "ami_id"},
            RUNNERD_CREDENTIALS,
        ),
        # Contents that runnerd takes, at the edges of their forms.
        ({**RUNNERD_ARGUMENTS, "runnerd": RUNNERD_CONTENTS}, RUNNERD_CREDENTIALS),
        # With the mode off, runnerd is ignored, 8.0.x's names in it too: nothing changes for such a pool.
        (
            {
                "runnerd": {
                    "hosts": 1,
                    "slots": 3,
                    "runner_packages": ["Not A Package"],
                }
            },
            None,
        ),
        # A runnerd object that a pool with the mode off shares with others: 8.0.1 ignored it, whatever was in it.
        ({"runnerd": RUNNERD_REFUSED_NUMBERS}, None),
        ({"runnerd": RUNNERD_CONTENTS_NOT_LISTS}, None),
        # A mode-off input at its default isn't refused: only a value that would mislead is.
        (
            {
                **RUNNERD_ARGUMENTS,
                "idle_runners_target_count": 1,
                "autoscaling_step": 1,
                "allowed_drain_time": 900,
                "extra_policies": {},
            },
            RUNNERD_CREDENTIALS,
        ),
    ],
    ids=[
        "defaults",
        "python-3.13",
        "token",
        "pem",
        "kms",
        "kms-multi-region-key",
        "token-with-pem",
        "runnerd",
        "runnerd-settings",
        "runnerd-without-ami-id",
        "runnerd-contents",
        "mode-off-with-runnerd",
        "mode-off-with-refused-numbers",
        "mode-off-with-contents-not-lists",
        "runnerd-mode-off-defaults",
    ],
)
def test_valid_input_passes_validation(
    validation_root: str,
    arguments: Dict[str, Any],
    credentials: Optional[Dict[str, Any]],
) -> None:
    """
    The defaults, every runtime and every credential combination this module supports are not rejected.

    :param validation_root: Directory with the initialized validation root.
    :param arguments: The module's arguments.
    :param credentials: Its GitHub credential inputs, ``None`` for the validation root's own.
    """
    _write_validation_root(validation_root, arguments, credentials)
    result = _terraform(["validate", "-no-color"], validation_root)
    assert result.returncode == 0, result.stdout + result.stderr

    # terraform validate doesn't evaluate preconditions, so the plan has to show that no
    # rule rejects the input. It fails only because there are no AWS credentials.
    flat_output = _plan_validation_root(validation_root)
    assert "Resource precondition failed" not in flat_output, flat_output
    assert "Invalid value for variable" not in flat_output, flat_output
    for module_error in MODULE_INPUT_ERRORS:
        assert module_error not in flat_output, flat_output


@pytest.mark.parametrize(
    "credentials",
    [
        {"github_token_secret_arn": KnownAfterApply(TOKEN_SECRET_ARN)},
        {
            "github_app_pem_secret_arn": KnownAfterApply(PEM_SECRET_ARN),
            "github_app_id": GH_APP_ID,
        },
        {
            "github_app_kms_key_arn": KnownAfterApply(KMS_KEY_ARN),
            "github_app_id": GH_APP_ID,
        },
    ],
    ids=["token", "pem", "kms"],
)
def test_credential_known_after_apply_plans(validation_root, credentials):
    """
    A credential created in the same apply, so known only then, doesn't stop the plan.

    ``test_data/actions-runner`` creates its token secret with the pool, as a caller may. No
    count or for_each may depend on the credential's ARN or on the type derived from it.
    """
    _write_validation_root(validation_root, {}, credentials, dummy_aws_provider=True)
    flat_output = _plan_validation_root(validation_root)
    # The provider configured, so the plan got past expanding count and for_each.
    assert "Invalid provider configuration" not in flat_output, flat_output
    assert "Invalid count argument" not in flat_output, flat_output
    assert "Invalid for_each argument" not in flat_output, flat_output
    assert "Resource precondition failed" not in flat_output, flat_output


def test_runnerd_known_after_apply_plans(validation_root):
    """
    A runnerd pool whose KMS key and image are created in the same apply, so known only then, doesn't stop the plan.

    No count or for_each of the mode may depend on them: only on enable_runnerd and the host's settings.
    """
    _write_validation_root(
        validation_root,
        {**RUNNERD_ARGUMENTS, "ami_id": KnownAfterApply("ami-0123456789abcdef0")},
        {
            "github_app_kms_key_arn": KnownAfterApply(KMS_KEY_ARN),
            "github_app_id": GH_APP_ID,
        },
        dummy_aws_provider=True,
    )
    flat_output = _plan_validation_root(validation_root)
    assert "Invalid provider configuration" not in flat_output, flat_output
    assert "Invalid count argument" not in flat_output, flat_output
    assert "Invalid for_each argument" not in flat_output, flat_output
    assert "Resource precondition failed" not in flat_output, flat_output


@pytest.mark.parametrize(
    "runnerd",
    [RUNNERD_REFUSED_NUMBERS, RUNNERD_CONTENTS_NOT_LISTS],
    ids=["numbers", "contents"],
)
def test_runnerd_is_ignored_with_the_mode_off(
    validation_root: str, runnerd: Dict[str, Any]
) -> None:
    """
    A pool with the mode off plans with anything in ``runnerd``: Terraform works out the mode's locals for it too, and
    none of them may fail.

    :param validation_root: Directory with the initialized validation root.
    :param runnerd: The module's ``runnerd``, which a pool with the mode on would refuse.
    """
    _write_validation_root(
        validation_root, {"runnerd": runnerd}, dummy_aws_provider=True
    )
    flat_output = _plan_validation_root(validation_root)
    # The provider configured, so Terraform got to the mode's locals, which read no data source with the mode off.
    assert "Error: reading EC2 Subnet" in flat_output, flat_output
    assert not RunnerdPool.plan_errors(flat_output), flat_output


def test_runnerd_refused_numbers_break_no_arithmetic(
    aws_validation_root: str, boto3_session: boto3.Session, aws_region: str
) -> None:
    """
    A runnerd pool's refused numbers fail the plan with the mode's own error and no other, with the instance types
    read, from which the module works out the hosts: it divides by three of these numbers.

    :param aws_validation_root: Directory with the initialized validation root, with an AWS provider.
    :param boto3_session: Session with the test role's credentials.
    :param aws_region: The test's region.
    """
    _write_validation_root(
        aws_validation_root,
        {
            "enable_runnerd": True,
            "instance_type": "m7i-flex.xlarge",
            "runnerd": RUNNERD_REFUSED_NUMBERS,
        },
        RUNNERD_CREDENTIALS,
        aws_region=aws_region,
    )
    flat_output = _plan_validation_root(
        aws_validation_root, RunnerdInputs(boto3_session, aws_region).aws_credentials
    )
    errors = RunnerdPool.plan_errors(flat_output)
    assert len(errors) == 1, flat_output
    assert errors[0].startswith("Resource precondition failed"), flat_output
    assert RUNNERD_INPUT_ERROR in flat_output, flat_output


# The examples are validated the same way, with no AWS account, against this checkout rather
# than the published module: an example that only works with the release it pins would hide
# a change on this branch that breaks it.
EXAMPLES_DIR = osp.join(REPO_ROOT, "examples")
EXAMPLES = sorted(
    name for name in os.listdir(EXAMPLES_DIR) if osp.isdir(osp.join(EXAMPLES_DIR, name))
)
# An example calls the published module as a reader would copy it: the registry source, and
# an exact version on the next line.
REGISTRY_MODULE_RE = re.compile(
    r"^(?P<indent>[ \t]*)source[ \t]*=[ \t]*"
    r'"registry\.infrahouse\.com/infrahouse/actions-runner/aws"[ \t]*\n'
    r'[ \t]*version[ \t]*=[ \t]*"(?P<version>[^"]*)"[ \t]*\n',
    re.MULTILINE,
)


def _current_version() -> str:
    """
    Return the module's current version, the one a release bumps.

    :return: ``current_version`` from ``.bumpversion.cfg``.
    """
    config = configparser.ConfigParser(interpolation=None)
    config.read(osp.join(REPO_ROOT, ".bumpversion.cfg"))
    return config["bumpversion"]["current_version"]


def _point_example_at_checkout(root_dir: str) -> str:
    """
    Make the example in ``root_dir`` call this checkout instead of the registry module.

    ``main.tf`` is rewritten in place: the registry source and its version become a local source.

    :param root_dir: Directory with a copy of the example.
    :return: The version the example pins.
    :raises ValueError: If ``main.tf`` doesn't call the registry module exactly once, with its
        version on the line after the source. Otherwise the test could validate another module.
    """
    main_tf = osp.join(root_dir, "main.tf")
    with open(main_tf) as fp:
        content = fp.read()
    matches = list(REGISTRY_MODULE_RE.finditer(content))
    if len(matches) != 1:
        raise ValueError(
            f"{main_tf} must call registry.infrahouse.com/infrahouse/actions-runner/aws once, "
            f"with its version on the next line. Found {len(matches)} such calls."
        )
    match = matches[0]
    local_source = f'{match["indent"]}source = "{Path(osp.relpath(REPO_ROOT, root_dir)).as_posix()}"\n'
    with open(main_tf, "w") as fp:
        fp.write(content[: match.start()] + local_source + content[match.end() :])
    return match["version"]


@pytest.mark.parametrize("example", EXAMPLES)
def test_example_validates(example: str, tmp_path: Path) -> None:
    """An example pins the current version and passes init and validate against this checkout."""
    root_dir = str(tmp_path / example)
    copytree(
        osp.join(EXAMPLES_DIR, example),
        root_dir,
        ignore=ignore_patterns(
            ".terraform", ".terraform.lock.hcl", "terraform.tfstate*"
        ),
    )
    pinned_version = _point_example_at_checkout(root_dir)
    assert pinned_version == _current_version(), (
        f"examples/{example} pins version {pinned_version}, but the module is at "
        f"{_current_version()}. Add examples/{example}/main.tf to .bumpversion.cfg."
    )

    for args in (
        ["init", "-backend=false", "-input=false", "-no-color"],
        ["validate", "-no-color"],
    ):
        result = _terraform(args, root_dir)
        assert result.returncode == 0, result.stdout + result.stderr


def test_example_without_registry_source_is_rejected(tmp_path: Path) -> None:
    """An example that doesn't call the registry module fails instead of being validated."""
    (tmp_path / "main.tf").write_text(
        'module "actions_runner" {\n  source = "../.."\n}\n'
    )
    with pytest.raises(ValueError, match="Found 0 such calls"):
        _point_example_at_checkout(str(tmp_path))
