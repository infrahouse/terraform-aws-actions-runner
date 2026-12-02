"""
Test upgrades from earlier releases to the current version.

- From 3.0.3 (custom Lambda setup) to the terraform-aws-lambda-monitored based version: the moved
  blocks must carry the deregistration log group over instead of destroying and recreating it.
  Skipped: 3.0.3 no longer bootstraps a runner (see the skip reason).
- From 4.4.1, the last release before issue #109: the Lambda and instance roles are replaced with
  ones carrying the new name prefixes, and the runners must roll, so that no runner keeps
  credentials of the deleted instance role.
- From 5.0.0, the last release with ``role_name`` (issue #111): the instance role
  ``actions-runner-instance-<role_name>`` is replaced with ``actions-runner-instance-<pool>``, and
  the runners must roll for the same reason.

Both releases take ``role_name``, so phase 1 sets it, as callers who run more than one pool do.
Phase 2 doesn't: the current version has no such input.

Each upgrade is applied to a settled pool while every runner in service is protected from
scale-in, as the runner that runs a CD job is (``gha_prerun.sh``). The protection is lifted after
the apply, as ``gha_postrun.sh`` does when the job ends: once the refresh has ended, or after
half an hour if it hasn't. The instance refresh must wait for it and then replace those runners,
not skip them and report success (issue #112).
"""

import json
import platform
import sys
import time
from os import path as osp, remove
from secrets import token_hex
from shutil import rmtree
from subprocess import run
from textwrap import dedent
from typing import Dict, Optional, Set

import boto3
import pytest
from infrahouse_core.github import GitHubActions, GitHubAuth
from pytest_infrahouse import terraform_apply
from pytest_infrahouse.terraform import run_with_retries

from tests.conftest import (
    LOG,
    TERRAFORM_ROOT_DIR,
    GITHUB_ORG_NAME,
    assert_role_name_prefixes,
    ensure_runners,
    get_tmp_token,
    GH_APP_ID,
)

# How long after the upgrade's apply the runners stay protected from scale-in at most: the rest
# of the CD job that ran the apply, which can outlast the refresh. Long enough for a refresh that
# ignores protected runners to replace the warm pool and end, and well under the hour that a
# refresh with ScaleInProtectedInstances=Wait waits for the protection to be lifted.
PROTECTION_HOLD_SECONDS = 1800

# How long the pool may take to settle before the upgrade: a warm pool instance bootstraps
# before it hibernates, and the bootstrap lifecycle hook times out after 20 minutes.
SETTLE_TIMEOUT_SECONDS = 1800

# How often to look at the pool and the refresh while waiting.
POLL_SECONDS = 30

# The pool's id in the state of the test's configuration, in every release the test upgrades from.
INSTALLATION_ID_ADDRESS = "module.actions-runner.random_uuid.installation-id"


def installation_id_in_state(terraform_module_dir: str) -> Optional[str]:
    """
    Return the pool's installation id from the configuration's Terraform state.

    A failed apply keeps in state what it created. The id is in the runners' launch template, so
    it is in state before any runner of the pool exists.

    :param terraform_module_dir: The directory of the configuration.
    :return: The installation id, or None if the state has none.
    """
    state = json.loads(
        run(
            ["terraform", "show", "-json", "-no-color"],
            cwd=terraform_module_dir,
            check=True,
            capture_output=True,
            text=True,
        ).stdout
    )
    modules = [state.get("values", {}).get("root_module", {})]
    while modules:
        module = modules.pop()
        for resource in module.get("resources", []):
            if resource["address"] == INSTALLATION_ID_ADDRESS:
                return resource["values"]["result"]
        modules.extend(module.get("child_modules", []))
    return None


def in_service_instance_ids(autoscaling_client, asg_name: str) -> Set[str]:
    """
    Return the ids of the ASG's instances that are in service.

    Instances in a ``Terminating*`` state are on their way out and are not counted.

    :param autoscaling_client: Boto3 Auto Scaling client.
    :param asg_name: Auto Scaling group name.
    :return: Instance ids whose lifecycle state is ``InService``.
    """
    response = autoscaling_client.describe_auto_scaling_groups(
        AutoScalingGroupNames=[asg_name]
    )
    return {
        instance["InstanceId"]
        for group in response["AutoScalingGroups"]
        for instance in group["Instances"]
        if instance["LifecycleState"] == "InService"
    }


def instance_profile_of_role(iam_client, role_name: str) -> Dict:
    """
    Return the one instance profile that holds a role.

    :param iam_client: Boto3 IAM client.
    :param role_name: Name of the role.
    :return: The instance profile, as ``ListInstanceProfilesForRole`` describes it.
    :raises AssertionError: If the role isn't in exactly one instance profile.
    """
    profiles = iam_client.list_instance_profiles_for_role(RoleName=role_name)[
        "InstanceProfiles"
    ]
    assert len(profiles) == 1, f"Role {role_name} is in instance profiles {profiles}"
    return profiles[0]


def set_scale_in_protection(
    autoscaling_client, asg_name: str, instance_ids: Set[str], protected: bool
) -> None:
    """
    Protect instances from scale-in, or lift the protection.

    ``gha_prerun.sh`` protects a runner when a job starts, and ``gha_postrun.sh`` lifts the
    protection when the job ends.

    :param autoscaling_client: Boto3 Auto Scaling client.
    :param asg_name: Auto Scaling group name.
    :param instance_ids: Instances to change. They must be in service.
    :param protected: True to protect the instances, False to lift the protection.
    """
    LOG.info(
        "%s scale-in protection on %s",
        "Setting" if protected else "Lifting",
        sorted(instance_ids),
    )
    if instance_ids:
        autoscaling_client.set_instance_protection(
            InstanceIds=sorted(instance_ids),
            AutoScalingGroupName=asg_name,
            ProtectedFromScaleIn=protected,
        )


def log_instance_refresh(autoscaling_client, asg_name: str, when: str) -> None:
    """
    Log the ASG's most recent instance refresh: status, reason, progress, times and preferences.

    :param autoscaling_client: Boto3 Auto Scaling client.
    :param asg_name: Auto Scaling group name.
    :param when: The point in the test, for the log message.
    """
    refreshes = autoscaling_client.describe_instance_refreshes(
        AutoScalingGroupName=asg_name, MaxRecords=1
    )["InstanceRefreshes"]
    if not refreshes:
        LOG.info("No instance refresh of %s %s", asg_name, when)
        return
    refresh = refreshes[0]
    LOG.info(
        "Instance refresh %s %s: Status %s, StatusReason %r, PercentageComplete %s, "
        "StartTime %s, EndTime %s, Preferences %s",
        refresh["InstanceRefreshId"],
        when,
        refresh["Status"],
        refresh.get("StatusReason"),
        refresh.get("PercentageComplete"),
        refresh.get("StartTime"),
        refresh.get("EndTime"),
        json.dumps(refresh.get("Preferences"), default=str),
    )


def wait_for_settled_pool(
    autoscaling_client, asg_name: str, timeout: int = SETTLE_TIMEOUT_SECONDS
) -> None:
    """
    Wait until every instance of the ASG is in service and its warm pool is full and warmed.

    A pool that runs its own CD applies an upgrade from a settled pool. Right after the ASG
    is created its warm pool instances are still bootstrapping, and a refresh that starts then
    waits for them before it gets to the protected runners.

    :param autoscaling_client: Boto3 Auto Scaling client.
    :param asg_name: Auto Scaling group name.
    :param timeout: How long to wait, in seconds.
    :raises AssertionError: If the pool hasn't settled after ``timeout`` seconds.
    """
    deadline = time.time() + timeout
    while True:
        group = autoscaling_client.describe_auto_scaling_groups(
            AutoScalingGroupNames=[asg_name]
        )["AutoScalingGroups"][0]
        unsettled = [
            f"{instance['InstanceId']} {instance['LifecycleState']}"
            for instance in group["Instances"]
            if instance["LifecycleState"] != "InService"
        ]
        warm_pool = autoscaling_client.describe_warm_pool(AutoScalingGroupName=asg_name)
        config = warm_pool.get("WarmPoolConfiguration")
        if config:
            warmed = f"Warmed:{config['PoolState']}"
            unsettled += [
                f"{instance['InstanceId']} {instance['LifecycleState']}"
                for instance in warm_pool["Instances"]
                if instance["LifecycleState"] != warmed
            ]
            if len(warm_pool["Instances"]) < config["MinSize"]:
                unsettled.append(
                    f"warm pool has {len(warm_pool['Instances'])} of at least "
                    f"{config['MinSize']} instances"
                )
        if not unsettled:
            LOG.info("ASG %s has settled", asg_name)
            return
        assert (
            time.time() < deadline
        ), f"ASG {asg_name} hasn't settled after {timeout} seconds: {unsettled}"
        LOG.info("Waiting for ASG %s to settle: %s", asg_name, ", ".join(unsettled))
        time.sleep(POLL_SECONDS)


def wait_for_instance_refresh_end(
    autoscaling_client, asg_name: str, timeout: int = PROTECTION_HOLD_SECONDS
) -> None:
    """
    Wait until the latest instance refresh has ended, or for ``timeout`` seconds at most.

    A refresh that ignores protected instances leaves them out only while they are protected:
    if the protection is lifted before the refresh ends, the refresh replaces them after all.
    So it skips them only if it ends first, as it does at once when it has nothing else to
    replace. A refresh that waits for protected instances doesn't end while they are, and this
    returns after ``timeout`` seconds.

    :param autoscaling_client: Boto3 Auto Scaling client.
    :param asg_name: Auto Scaling group name.
    :param timeout: How long to wait at most, in seconds.
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        refreshes = autoscaling_client.describe_instance_refreshes(
            AutoScalingGroupName=asg_name, MaxRecords=1
        )["InstanceRefreshes"]
        if refreshes and refreshes[0]["Status"] not in ("Pending", "InProgress"):
            LOG.info(
                "Instance refresh %s has ended: Status %s",
                refreshes[0]["InstanceRefreshId"],
                refreshes[0]["Status"],
            )
            return
        time.sleep(POLL_SECONDS)
    LOG.info(
        "The instance refresh of %s hasn't ended after %d seconds", asg_name, timeout
    )


def assert_in_service_on_asg_launch_template_version(
    autoscaling_client, asg_name: str
) -> None:
    """
    Fail unless every instance in service runs the launch template version the ASG uses.

    A refresh that skips a runner leaves it on the version from before the upgrade, while the
    ASG already points at the new one.

    :param autoscaling_client: Boto3 Auto Scaling client.
    :param asg_name: Auto Scaling group name.
    :raises AssertionError: If an instance in service is on another launch template or version.
    """
    group = autoscaling_client.describe_auto_scaling_groups(
        AutoScalingGroupNames=[asg_name]
    )["AutoScalingGroups"][0]
    assert "LaunchTemplate" in group, f"ASG {asg_name} has no launch template"
    asg_template = group["LaunchTemplate"]
    LOG.info(
        "ASG %s uses launch template %s version %s",
        asg_name,
        asg_template["LaunchTemplateId"],
        asg_template["Version"],
    )
    stale = {}
    for instance in group["Instances"]:
        if instance["LifecycleState"] != "InService":
            continue
        template = instance["LaunchTemplate"]
        LOG.info(
            "Instance %s uses launch template %s version %s",
            instance["InstanceId"],
            template["LaunchTemplateId"],
            template["Version"],
        )
        if (template["LaunchTemplateId"], template["Version"]) != (
            asg_template["LaunchTemplateId"],
            asg_template["Version"],
        ):
            stale[instance["InstanceId"]] = template["Version"]
    assert not stale, (
        f"Instances in service on a launch template version other than the ASG's "
        f"{asg_template['Version']} (instance: version): {stale}"
    )


def write_main_tf(
    terraform_module_dir: str,
    source: str,
    version: Optional[str] = None,
    role_name: Optional[str] = None,
) -> None:
    """
    Generate main.tf for the test with specified source and version.

    :param terraform_module_dir: Directory where main.tf should be written.
    :param source: Terraform module source (registry or local path).
    :param version: Module version (only used with registry source).
    :param role_name: Value for the module's ``role_name`` input, which releases before
        6.0.0 take. ``None`` leaves the argument out.
    """
    version_line = f'  version = "{version}"\n' if version else ""
    role_name_line = f"  role_name = {json.dumps(role_name)}\n" if role_name else ""
    # As in the committed main.tf: releases older than the current version have no such output.
    current_version_outputs = dedent("""
        # Here, not in outputs.tf: the migration test applies releases without this output from this directory too, and
        # writes this file for each version.
        output "installation_id" {
          description = "The pool's unique id, in its runners' label installation_id:<id>."
          value       = module.actions-runner.installation_id
        }
        """)

    with open(osp.join(terraform_module_dir, "main.tf"), "w") as fp:
        fp.write(dedent(f"""
                module "actions-runner" {{
                  source  = "{source}"
                  {version_line}
                  {role_name_line}
                  instance_type             = "t3a.small"
                  asg_min_size              = 1
                  asg_max_size              = var.asg_max_size
                  subnet_ids                = var.subnet_ids
                  lambda_subnet_ids         = var.lambda_subnet_ids
                  environment               = local.environment
                  github_org_name           = var.github_org_name
                  github_app_pem_secret_arn = var.github_app_pem_secret_arn
                  github_token_secret_arn   = var.github_token != null ? aws_secretsmanager_secret.github_token.arn : null
                  puppet_hiera_config_path  = "/opt/infrahouse-puppet-data/environments/${{local.environment}}/hiera.yaml"
                  packages = [
                    "infrahouse-puppet-data"
                  ]
                  extra_labels    = ["awesome"]
                  github_app_id   = var.github_app_id
                  ubuntu_codename = var.ubuntu_codename
                  architecture    = var.architecture
                  python_version  = var.python_version
                  alarm_emails = [
                    "aleks+terraform-aws-actions-runner@infrahouse.com"
                  ]
                }}
                """) + (current_version_outputs if version is None else ""))


@pytest.mark.parametrize(
    "from_version",
    [
        pytest.param(
            "3.0.3",
            id="from-3.0.3",
            marks=pytest.mark.skip(
                reason="3.0.3 can't bootstrap a runner any more: its cloud-init 2.2.2 checks the InfraHouse "
                "noble apt key against a hard-coded fingerprint, and that key has been rotated. The repository "
                "isn't added, so puppet-code and infrahouse-toolkit don't install and the bootstrap hook "
                "times out."
            ),
        ),
        pytest.param("4.4.1", id="from-4.4.1"),
        pytest.param("5.0.0", id="from-5.0.0"),
    ],
)
@pytest.mark.parametrize("aws_provider_version", ["~> 6.0"], ids=["aws-6"])
@pytest.mark.parametrize(
    "secret_type, ubuntu_codename",
    [
        ("token", "noble"),
    ],
)
def test_module_migration(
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
    from_version,
):
    """
    Test the upgrade from ``from_version`` to the current version.

    1. Deploy ``from_version`` with a ``role_name`` that starts with ``actions-runner-``, and
       read the pool's label ``installation_id:<id>`` from its runners
    2. Verify the deregistration log group exists and write a test message to it
    3. Wait for the pool to settle, then protect every runner in service from scale-in, as
       ``gha_prerun.sh`` does for the runner that runs the CD job
    4. Upgrade to the current version, without ``role_name``
    5. Once the refresh has ended, or after ``PROTECTION_HOLD_SECONDS``, verify every
       protected runner is still in service (the refresh didn't cut its job short), then
       lift the protection, as ``gha_postrun.sh`` does
    6. Verify the log group has the same ARN and still holds the test message
    7. Verify the upgrade kept the installation id, and the runners come back online after the
       instance refresh
    8. Verify no instance in service before the upgrade still is, and every instance in
       service is on the ASG's launch template version: the refresh waited for the protected
       runners and replaced them. The instance role was replaced, and runners launched with
       the old role hold credentials of a deleted role
    9. Verify the instance role AWS reports is ``actions-runner-instance-<pool>`` and the
       Lambda roles carry the same ``<pool>``, the one the pool had before the upgrade
    10. Verify the instance profile from step 1 is the same profile and now holds the new role
    """
    subnet_public_ids = service_network["subnet_public_ids"]["value"]
    subnet_private_ids = service_network["subnet_private_ids"]["value"]

    if secret_type == "token":
        assert github_token, "Set GitHub token value with --github-token CLI argument."
    elif secret_type == "pem":
        assert (
            github_app_pem_secret_arn
        ), "Set a secret ARN containing GitHub APP PEM key token value with --github-app-pem-secret CLI argument."

    terraform_module_dir = osp.join(TERRAFORM_ROOT_DIR, "actions-runner-3")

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

    with open(osp.join(terraform_module_dir, "terraform.tfvars"), "w") as fp:
        asg_max_size = 2
        fp.write(dedent(f"""
                    region          = "{aws_region}"
                    github_org_name = "{GITHUB_ORG_NAME}"
                    ubuntu_codename = "{ubuntu_codename}"

                    subnet_ids         = {json.dumps(subnet_public_ids)}
                    lambda_subnet_ids  = {json.dumps(subnet_private_ids)}
                    architecture       = "{platform.machine()}"
                    python_version     = "python{sys.version_info.major}.{sys.version_info.minor}"
                    asg_max_size = {asg_max_size}
                    """))
        if test_role_arn:
            fp.write(dedent(f"""
                    role_arn        = "{test_role_arn}"
                    """))

        fp.write(
            f'github_token = "{github_token}"'
            if secret_type == "token"
            else dedent(f"""
                github_app_pem_secret_arn = "{github_app_pem_secret_arn}"
                github_app_id = {GH_APP_ID}
                """)
        )

    # PHASE 1: Deploy the old version
    LOG.info("=" * 80)
    LOG.info("PHASE 1: Deploying version %s (old version)", from_version)
    LOG.info("=" * 80)

    # Generate main.tf for Phase 1 with registry source. Callers who set role_name
    # usually started it with actions-runner-, which 5.0.0 turned into
    # actions-runner-instance-actions-runner-<codename> (issue #111). The random part
    # keeps the role clear of others in the shared test account: 4.x uses role_name
    # verbatim, and a role named actions-runner-noble may already exist there.
    write_main_tf(
        terraform_module_dir,
        source="registry.infrahouse.com/infrahouse/actions-runner/aws",
        version=from_version,
        role_name=f"actions-runner-{ubuntu_codename}-{token_hex(3)}",
    )
    LOG.info("Generated main.tf for %s from registry", from_version)

    gha = GitHubActions(GitHubAuth(github_token, GITHUB_ORG_NAME))
    # The pool's label, installation_id:<id>, once phase 1 has read it from the old version's runners, or a
    # failure before that from the state.
    label: Optional[str] = None

    # Phase 1 applies with destroy_after=False, and phase 2's terraform_apply destroys once it is entered. A failure
    # before that destroys the old version's stack here, while main.tf still matches .terraform: left in place, it
    # holds the network fixture's subnets, and that fixture's destroy fails too.
    try:
        with terraform_apply(
            terraform_module_dir,
            destroy_after=False,  # Don't destroy - we need to test migration
            json_output=True,
        ) as tf_output:
            LOG.info("Phase 1 output: %s", json.dumps(tf_output, indent=4))

            # Construct log group name from ASG name (v3.0.3 pattern)
            asg_name = tf_output["autoscaling_group_name"]["value"]

            autoscaling_client = boto3_session.client(
                "autoscaling", region_name=aws_region
            )
            old_instance_ids = in_service_instance_ids(autoscaling_client, asg_name)
            LOG.info("Instances in service before the upgrade: %s", old_instance_ids)
            assert old_instance_ids, f"{from_version} has no instances in service"

            # The old version has no installation_id output, so the id comes from its runners'
            # label. Phase 2 checks the upgrade keeps it; until then, a failure deregisters the
            # pool's runners by it.
            old_installation_labels = set()
            for instance_id in sorted(old_instance_ids):
                runner = gha.find_runner_by_label(f"instance_id:{instance_id}")
                assert runner, f"Instance {instance_id} is in service but has no runner"
                old_installation_labels |= {
                    runner_label
                    for runner_label in runner.labels
                    if runner_label.startswith("installation_id:")
                }
            assert (
                len(old_installation_labels) == 1
            ), f"{from_version}'s runners have the labels {old_installation_labels}, not one installation_id:<id>"
            label = old_installation_labels.pop()
            installation_id = label.removeprefix("installation_id:")
            LOG.info("%s's runners are labeled %s", from_version, label)

            iam_client = boto3_session.client("iam")
            old_role_name = tf_output["runner_role_arn"]["value"].split("/")[-1]
            old_instance_profile = instance_profile_of_role(iam_client, old_role_name)
            LOG.info(
                "Instance role before the upgrade: %s, in instance profile %s (%s)",
                old_role_name,
                old_instance_profile["InstanceProfileName"],
                old_instance_profile["InstanceProfileId"],
            )

            log_group_name = f"/aws/lambda/{asg_name}_deregistration"
            LOG.info(f"Deregistration log group (constructed): {log_group_name}")

            logs_client = boto3_session.client("logs", region_name=aws_region)

            # Check log group exists
            response = logs_client.describe_log_groups(
                logGroupNamePrefix=log_group_name
            )
            assert (
                len(response["logGroups"]) == 1
            ), f"Log group {log_group_name} should exist"
            old_log_group = response["logGroups"][0]
            old_log_group_arn = old_log_group["arn"]
            LOG.info(f"✓ Log group exists: {log_group_name} (ARN: {old_log_group_arn})")

            # Write a test message to the log group to verify data persists through migration
            test_log_stream = "migration-test-stream"
            test_message = f"TEST_MIGRATION_MARKER_{int(time.time())}"

            try:
                logs_client.create_log_stream(
                    logGroupName=log_group_name, logStreamName=test_log_stream
                )
                LOG.info(f"Created test log stream: {test_log_stream}")
            except logs_client.exceptions.ResourceAlreadyExistsException:
                LOG.info(f"Test log stream already exists: {test_log_stream}")

            # Put test log event
            logs_client.put_log_events(
                logGroupName=log_group_name,
                logStreamName=test_log_stream,
                logEvents=[
                    {"timestamp": int(time.time() * 1000), "message": test_message}
                ],
            )
            LOG.info(f"✓ Wrote test message to log group: {test_message}")

        # PHASE 2: Upgrade to the current version
        LOG.info("=" * 80)
        LOG.info("PHASE 2: Upgrading from %s to the current version", from_version)
        LOG.info("=" * 80)

        # The upgrade is applied by a CD job on one of the pool's own runners, and gha_prerun.sh
        # protects a runner from scale-in for the length of its job. Protect every runner in
        # service, so that the refresh the apply starts can replace none of them until the
        # protection is lifted.
        wait_for_settled_pool(autoscaling_client, asg_name)
        protected_instance_ids = in_service_instance_ids(autoscaling_client, asg_name)
        assert (
            protected_instance_ids
        ), "No instances in service to protect before the upgrade"
        old_instance_ids |= protected_instance_ids
        set_scale_in_protection(
            autoscaling_client, asg_name, protected_instance_ids, True
        )
    except BaseException:
        if not keep_after:
            LOG.error(
                "Destroying %s's stack: the test failed before the upgrade.",
                from_version,
            )
            try:
                # Phase 1's apply can fail after runners have registered, before the label is
                # read from them: the pool's instances bootstrap during the apply. The state has
                # the id, until the destroy.
                if label is None:
                    state_installation_id = installation_id_in_state(
                        terraform_module_dir
                    )
                    if state_installation_id is not None:
                        label = f"installation_id:{state_installation_id}"
            finally:
                run_with_retries(
                    [
                        "terraform",
                        "destroy",
                        "-var-file=terraform.tfvars",
                        "-input=false",
                        "-auto-approve",
                        "-no-color",
                    ],
                    cwd=terraform_module_dir,
                )
            # The destroy doesn't deregister the runners: the ASG's terminate hook and the
            # deregistration Lambda go with the stack. After the destroy, not before, so that a
            # GitHub error can't leave the stack in place.
            if label is not None:
                for runner in gha.find_runners_by_label(label):
                    LOG.info("Deregistering runner %s (%s)", runner.name, runner.status)
                    gha.deregister_runner(runner)
        raise

    # Generate main.tf for Phase 2 with local source. The current version has no
    # role_name input, so a caller upgrading deletes it from the module block.
    write_main_tf(terraform_module_dir, source="../..")
    LOG.info("Generated main.tf with local source")

    # Apply the migration
    with terraform_apply(
        terraform_module_dir,
        destroy_after=not keep_after,
        json_output=True,
    ) as migrated_output:
        LOG.info("Phase 2 output: %s", json.dumps(migrated_output, indent=4))
        log_instance_refresh(autoscaling_client, asg_name, "after the apply")

        # The apply starts the refresh and returns. The CD job goes on, can outlast the
        # refresh, and when it ends gha_postrun.sh lifts the protection. Lift it once the
        # refresh has ended, or after PROTECTION_HOLD_SECONDS if it waits for the runners.
        wait_for_instance_refresh_end(autoscaling_client, asg_name)
        log_instance_refresh(
            autoscaling_client, asg_name, "before the protection is lifted"
        )
        # Neither Wait nor Ignore touches a protected runner. A refresh that replaced one
        # while it was protected (ScaleInProtectedInstances=Refresh) would cut its job short,
        # and the checks after the lift would pass all the same.
        gone = protected_instance_ids - in_service_instance_ids(
            autoscaling_client, asg_name
        )
        assert not gone, (
            f"Instances {sorted(gone)} were protected from scale-in and left service before "
            "the protection was lifted: the instance refresh replaced a runner while it was "
            "protected, which would have cut its job short."
        )
        set_scale_in_protection(
            autoscaling_client, asg_name, protected_instance_ids, False
        )

        # Verify the log group still exists and wasn't recreated
        response = logs_client.describe_log_groups(logGroupNamePrefix=log_group_name)
        assert (
            len(response["logGroups"]) == 1
        ), f"Log group {log_group_name} should still exist after migration"
        new_log_group = response["logGroups"][0]
        new_log_group_arn = new_log_group["arn"]

        # Verify it's the SAME log group (same ARN) - this proves it wasn't destroyed/recreated
        assert (
            new_log_group_arn == old_log_group_arn
        ), f"Log group should not be recreated. Old ARN: {old_log_group_arn}, New ARN: {new_log_group_arn}"

        LOG.info(f"✓ Log group survived migration: {log_group_name}")

        # Verify the test message still exists in the log group (proves data was preserved)
        log_events_response = logs_client.get_log_events(
            logGroupName=log_group_name,
            logStreamName=test_log_stream,
            startFromHead=True,
        )

        messages = [event["message"] for event in log_events_response["events"]]
        assert test_message in messages, (
            f"Test message '{test_message}' not found in log stream. "
            f"Messages found: {messages}. This indicates log data was lost during migration!"
        )

        LOG.info(f"✓ Test message survived migration: {test_message}")
        LOG.info(
            "✓ Migration successful - resources were moved, not destroyed/recreated, and data was preserved"
        )

        # Verify runners work, only this pool's: other test runs use the org too (see EXTRA_LABEL).
        try:
            # The new Lambdas scope by the installation id, so they manage the old runners only
            # if the upgrade keeps it.
            assert migrated_output["installation_id"]["value"] == installation_id, (
                f"The upgrade from {from_version} changed the installation id from {installation_id} "
                f"to {migrated_output['installation_id']['value']}"
            )
            ensure_runners(
                gha,
                aws_region,
                autoscaling_client,
                label,
                timeout_time=900 + asg_max_size * 900,
                test_role_arn=test_role_arn,
            )

            # ensure_runners waited for the instance refresh. A runner it skipped stays on
            # the old launch template version and holds credentials of the instance role
            # that was just deleted.
            log_instance_refresh(
                autoscaling_client, asg_name, "after the runners are online"
            )
            new_instance_ids = in_service_instance_ids(autoscaling_client, asg_name)
            LOG.info("Instances in service before the upgrade: %s", old_instance_ids)
            LOG.info("Instances in service after the upgrade: %s", new_instance_ids)
            assert not old_instance_ids & new_instance_ids, (
                f"Instances {sorted(old_instance_ids & new_instance_ids)} were in service "
                f"before the upgrade from {from_version}, protected from scale-in after the "
                "apply until the refresh ended (or for at most "
                f"{PROTECTION_HOLD_SECONDS} seconds), and still are: the instance refresh "
                "did not replace them."
            )
            assert_in_service_on_asg_launch_template_version(
                autoscaling_client, asg_name
            )

            # asg_name is the pool's name before the upgrade, so this also proves the
            # upgrade kept <pool>, and that the instance role is named from it.
            new_role_arn = migrated_output["runner_role_arn"]["value"]
            assert_role_name_prefixes(
                boto3_session,
                aws_region,
                new_role_arn,
                asg_name,
                {
                    "reg": f"{asg_name}_registration",
                    "dereg": f"{asg_name}_deregistration",
                    "metric": f"{asg_name}_record_metric",
                },
            )

            # The instance profile keeps its name; only its role changes. A replaced
            # profile would get a new unique id even under the same name.
            new_role_name = new_role_arn.split("/")[-1]
            new_instance_profile = instance_profile_of_role(iam_client, new_role_name)
            LOG.info(
                "Instance role after the upgrade: %s, in instance profile %s (%s)",
                new_role_name,
                new_instance_profile["InstanceProfileName"],
                new_instance_profile["InstanceProfileId"],
            )
            assert (
                new_role_name != old_role_name
            ), f"The upgrade from {from_version} kept the instance role {old_role_name}"
            assert (
                new_instance_profile["InstanceProfileId"]
                == old_instance_profile["InstanceProfileId"]
            ), (
                f"Instance profile {old_instance_profile['Arn']} was replaced by "
                f"{new_instance_profile['Arn']}; it should only have changed its role"
            )
            assert [role["RoleName"] for role in new_instance_profile["Roles"]] == [
                new_role_name
            ], f"Instance profile {new_instance_profile['Arn']} holds {new_instance_profile['Roles']}"
        finally:
            if not keep_after:
                # Cleanup
                registration_token_secret_prefix = migrated_output[
                    "registration_token_secret_prefix"
                ]["value"]
                secrets_client = boto3_session.client(
                    "secretsmanager", region_name=aws_region
                )
                paginator = secrets_client.get_paginator("list_secrets")
                for page in paginator.paginate():
                    for secret in page["SecretList"]:
                        if secret["Name"].startswith(registration_token_secret_prefix):
                            LOG.info(f"Deleting secret: {secret['Name']}")
                            secrets_client.delete_secret(
                                SecretId=secret["Name"], ForceDeleteWithoutRecovery=True
                            )

                for runner in gha.find_runners_by_label(label):
                    gha.deregister_runner(runner)
