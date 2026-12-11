"""
The mode-off proof of SEC-95: a caller of 7.0.1 that upgrades with runnerd mode off gets a plan that creates,
updates, replaces and destroys nothing.

The test applies 7.0.1 from the registry, then points the same configuration at this checkout and plans. Every
resource and module call that the mode gives ``count`` keeps its address through a ``moved`` block, so the plan may
move objects and must do nothing else. A plan that moves an object needs no apply, so the test doesn't apply it: the
clean-up destroys the stack with 7.0.1's configuration, which matches the state.

One stack holds two pools, one for each of the module's two shapes of group: ``warm_pool``, the default, with a warm
pool, and ``spot``, on Spot with ``on_demand_base_capacity = 0``, as InfraHouse's own pools run. Terraform creates and
destroys them side by side, which keeps the test short enough for CI's time limit. The pools have no instances
(``asg_min_size = 0``, no warm pool instance): which resources a plan replaces doesn't depend on how many instances a
group runs, and a pool with none is quick to create and destroy.
"""

import json
import platform
from os import path as osp, remove, replace
from shutil import rmtree
from subprocess import CalledProcessError, run
from textwrap import dedent
from typing import Dict, List, Optional

import pytest
from pytest_infrahouse import terraform_apply
from pytest_infrahouse.terraform import run_with_retries

from tests.conftest import GITHUB_ORG_NAME, LOG, TERRAFORM_ROOT_DIR

# The release callers upgrade from: the last one before the runnerd mode.
FROM_VERSION = "7.0.1"
TERRAFORM_MODULE_DIR = osp.join(TERRAFORM_ROOT_DIR, "mode-off-upgrade")
# The Lambdas' runtime, the module's default.
PYTHON_VERSION = "python3.12"
# The stack's pools: the module call's name and its on_demand_base_capacity.
POOLS = {"warm_pool": None, "spot": 0}

# The addresses, under a pool's module call, that the mode gives count and that hold managed resources. Each must
# reach the plan as a move from its 7.0.1 address to index 0, so a moved block that is missing or names the wrong
# address fails the test. module.userdata gains count too, and has its moved block, but holds only data sources, which
# a plan doesn't list as moves.
MOVED_TO_INDEX_ZERO = [
    "module.registration",
    "module.deregistration",
    "module.instance-profile",
    "aws_iam_policy.required",
    "tls_private_key.actions-runner",
    "aws_key_pair.actions-runner",
    "aws_vpc_security_group_ingress_rule.ssh",
    "aws_vpc_security_group_ingress_rule.icmp",
    "aws_cloudwatch_metric_alarm.idle_runners_low",
    "aws_cloudwatch_metric_alarm.idle_runners_high",
    "aws_autoscaling_policy.scale_out",
    "aws_autoscaling_policy.scale_in",
    "aws_cloudwatch_metric_alarm.runner_registration_gap",
]


class ModeOffUpgrade:
    """
    The test's stack: 7.0.1 from the registry, then the same configuration with this checkout as the source.

    Its clean-up is the one path that destroys the stack, with 7.0.1's configuration, whatever stage the test reached.

    :param terraform_module_dir: The directory of the test's configuration.
    """

    def __init__(self, terraform_module_dir: str):
        self._dir = terraform_module_dir

    # --- Public methods ---

    def apply_from_version(self) -> None:
        """
        Apply 7.0.1 from the registry. Nothing is destroyed here: ``clean_up`` does it.

        :raises subprocess.CalledProcessError: If a Terraform command fails.
        """
        self._write_main_tf(
            source="registry.infrahouse.com/infrahouse/actions-runner/aws",
            version=FROM_VERSION,
        )
        with terraform_apply(
            self._dir, destroy_after=False, json_output=True
        ) as tf_output:
            LOG.info("%s's outputs: %s", FROM_VERSION, json.dumps(tf_output, indent=4))

    def clean_up(self) -> None:
        """
        Destroy the stack with 7.0.1's configuration, which matches the state: the checkout's plan was never applied.

        :raises subprocess.CalledProcessError: If ``terraform init`` or ``terraform destroy`` still fails after its
            retries.
        """
        LOG.info(
            "Destroying the stack in %s with %s's configuration.",
            self._dir,
            FROM_VERSION,
        )
        self._write_main_tf(
            source="registry.infrahouse.com/infrahouse/actions-runner/aws",
            version=FROM_VERSION,
        )
        run_with_retries(["terraform", "init", "-no-color"], cwd=self._dir)
        run_with_retries(
            [
                "terraform",
                "destroy",
                "-var-file=terraform.tfvars",
                "-input=false",
                "-auto-approve",
                "-no-color",
            ],
            cwd=self._dir,
        )

    def plan_checkout(self) -> Dict:
        """
        Point the configuration at this checkout, initialize it, and plan with the state 7.0.1 left.

        :return: The plan, as ``terraform show -json`` gives it.
        :raises subprocess.CalledProcessError: If a Terraform command fails.
        """
        self._write_main_tf(source="../..", version=None)
        run_with_retries(["terraform", "init", "-no-color"], cwd=self._dir)
        run_with_retries(
            [
                "terraform",
                "plan",
                "-var-file=terraform.tfvars",
                "-input=false",
                "-no-color",
                "-out=tfplan",
            ],
            cwd=self._dir,
        )
        return json.loads(
            run(
                ["terraform", "show", "-json", "-no-color", "tfplan"],
                cwd=self._dir,
                check=True,
                capture_output=True,
                text=True,
            ).stdout
        )

    @staticmethod
    def changes(plan: Dict) -> List[str]:
        """
        List what the plan would do besides moving objects and reading data sources.

        :param plan: The plan, as ``terraform show -json`` gives it.
        :return: One line per resource change, e.g. ``["update", "delete"] <address>``. Empty if the plan only moves.
        """
        return [
            f"{change['change']['actions']} {change['address']}"
            for change in plan.get("resource_changes", [])
            if change["change"]["actions"] not in (["no-op"], ["read"])
        ]

    @staticmethod
    def missing_moves(plan: Dict, pool: str) -> List[str]:
        """
        List the addresses of a pool that gained count but that the plan doesn't move to index 0.

        :param plan: The plan, as ``terraform show -json`` gives it.
        :param pool: The pool's module call, e.g. ``warm_pool``.
        :return: The addresses of ``MOVED_TO_INDEX_ZERO`` with no such move, under the pool's module call.
        """
        prefix = f"module.{pool}."
        moves = {
            change["previous_address"]
            .removeprefix(prefix): change["address"]
            .removeprefix(prefix)
            for change in plan.get("resource_changes", [])
            if change.get("previous_address", change["address"]) != change["address"]
            and change["previous_address"].startswith(prefix)
        }
        LOG.info(
            "The plan moves, in %s: %s",
            pool,
            json.dumps(moves, indent=4, sort_keys=True),
        )
        return [
            address
            for address in MOVED_TO_INDEX_ZERO
            if not any(
                (old == address or old.startswith(f"{address}."))
                and (new == f"{address}[0]" or new.startswith(f"{address}[0]."))
                for old, new in moves.items()
            )
        ]

    # --- Private methods ---

    def _write_main_tf(self, source: str, version: Optional[str]) -> None:
        """
        Write the test's ``main.tf``: a caller of the module for each pool of ``POOLS``, with the mode off.

        It goes to ``main.tf.new`` first, which Terraform ignores, then is renamed over ``main.tf``: a failed write
        leaves the old one.

        :param source: The module's source: the registry, or this checkout.
        :param version: The module's version with the registry source; ``None`` with a local one.
        """
        version_line = f'version = "{version}"' if version else ""
        main_tf = osp.join(self._dir, "main.tf")
        with open(f"{main_tf}.new", "w", encoding="utf-8") as fp:
            for pool, on_demand_base_capacity in POOLS.items():
                fp.write(dedent(f"""
                        module "{pool}" {{
                          source = "{source}"
                          {version_line}

                          environment             = "development"
                          github_org_name         = var.github_org_name
                          github_token_secret_arn = aws_secretsmanager_secret.github_token.arn
                          subnet_ids              = var.subnet_ids
                          lambda_subnet_ids       = var.lambda_subnet_ids
                          architecture            = var.architecture
                          python_version          = var.python_version
                          instance_type           = "t3a.small"
                          on_demand_base_capacity = {json.dumps(on_demand_base_capacity)}
                          # No instance: the group is empty, and its warm pool, if any, keeps none.
                          asg_min_size       = 0
                          asg_max_size       = 1
                          warm_pool_max_size = 0
                          extra_labels       = ["awesome"]
                          alarm_emails = [
                            "aleks+terraform-aws-actions-runner@infrahouse.com"
                          ]
                        }}
                        """))
        replace(f"{main_tf}.new", main_tf)


def _reset_terraform_dir(terraform_module_dir: str) -> None:
    """
    Remove what an earlier run left in the directory, so ``terraform init`` starts afresh.

    :param terraform_module_dir: The directory of the test's configuration.
    """
    for leftover in (".terraform", ".terraform.lock.hcl", "tfplan"):
        leftover_path = osp.join(terraform_module_dir, leftover)
        if osp.isdir(leftover_path):
            rmtree(leftover_path)
        elif osp.isfile(leftover_path):
            remove(leftover_path)


@pytest.mark.parametrize("aws_provider_version", ["~> 6.0"], ids=["aws-6"])
def test_upgrade_from_7_0_1_with_mode_off_changes_nothing(
    service_network,
    test_role_arn,
    keep_after,
    github_token,
    aws_region,
    aws_provider_version,
):
    """
    7.0.1 pools, upgraded to this checkout with runnerd mode off, get a plan that only moves objects.

    1. Apply 7.0.1 from the registry: a pool with a warm pool and a Spot pool
    2. Plan the same configuration with this checkout as the source
    3. Fail on any create, update, replacement or destroy in the plan
    4. Fail unless, in each pool, every address that gained count reached the plan as a move to index 0
    """
    assert github_token, "Set GitHub token value with --github-token CLI argument."
    _reset_terraform_dir(TERRAFORM_MODULE_DIR)

    with open(
        osp.join(TERRAFORM_MODULE_DIR, "terraform.tf"), "w", encoding="utf-8"
    ) as fp:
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
    with open(
        osp.join(TERRAFORM_MODULE_DIR, "terraform.tfvars"), "w", encoding="utf-8"
    ) as fp:
        fp.write(dedent(f"""
                region            = "{aws_region}"
                github_org_name   = "{GITHUB_ORG_NAME}"
                github_token      = "{github_token}"
                subnet_ids        = {json.dumps(service_network["subnet_public_ids"]["value"])}
                lambda_subnet_ids = {json.dumps(service_network["subnet_private_ids"]["value"])}
                architecture      = "{platform.machine()}"
                python_version    = "{PYTHON_VERSION}"
                """))
        if test_role_arn:
            fp.write(f'role_arn = "{test_role_arn}"\n')

    stack = ModeOffUpgrade(TERRAFORM_MODULE_DIR)
    try:
        stack.apply_from_version()
        plan = stack.plan_checkout()

        changes = stack.changes(plan)
        assert not changes, (
            f"Upgrading {FROM_VERSION} pools with runnerd mode off must change nothing, but the plan would: "
            + "; ".join(changes)
        )
        for pool in POOLS:
            missing = stack.missing_moves(plan, pool)
            assert not missing, (
                f"In {pool}, these addresses gained count but the plan doesn't move them to index 0: "
                f"{missing}"
            )
    finally:
        if keep_after:
            LOG.info("--keep-after: the stack in %s is kept.", TERRAFORM_MODULE_DIR)
        else:
            try:
                stack.clean_up()
            except CalledProcessError:
                LOG.exception(
                    "The clean-up couldn't destroy the stack in %s.",
                    TERRAFORM_MODULE_DIR,
                )
                raise
