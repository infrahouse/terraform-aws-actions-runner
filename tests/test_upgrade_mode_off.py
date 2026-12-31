"""
With runnerd mode off, upgrading a 7.0.1 pool may change only the value of the group's ``module_version`` tag, and give
the alarms topic a KMS key of the module's own (issue #135): the key and its alias are created, and the topic gets the
key in place, so that its ARN and its confirmed subscriptions stay.

The test applies 7.0.1 from the registry, then points the same configuration at this checkout and plans. Every
resource and module call that gains ``count`` must move to index 0 through a ``moved`` block. The test never applies
the upgrade plan. Cleanup destroys the stack with the original 7.0.1 configuration.

One stack holds two pools, one for each of the module's two shapes of group: ``warm_pool``, the default, with a warm
pool, and ``spot``, on Spot with ``on_demand_base_capacity = 0``, as InfraHouse's own pools run. Terraform creates and
destroys them side by side, which keeps the test short. It runs by hand (see CLAUDE.md). The pools have no instances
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
POOL_GROUPS = {f"module.{pool}.aws_autoscaling_group.actions-runner" for pool in POOLS}
# Issue #135: what the upgrade creates for the alarms topic's key, under a pool's module call, and the topic itself.
ALARMS_KEY_CREATED = ("aws_kms_key.this", "aws_kms_alias.this")
ALARMS_TOPIC = "aws_sns_topic.alarms"
# The topic's key from 4.0.0 to 9.0.0, which CloudWatch can't use.
OLD_ALARMS_TOPIC_KEY = "alias/aws/sns"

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
    "aws_autoscaling_lifecycle_hook.terminating",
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

    def reset(self) -> None:
        """
        Remove what an earlier run left in the directory, so ``terraform init`` starts afresh.
        """
        for leftover in (".terraform", ".terraform.lock.hcl", "tfplan"):
            leftover_path = osp.join(self._dir, leftover)
            if osp.isdir(leftover_path):
                rmtree(leftover_path)
            elif osp.isfile(leftover_path):
                remove(leftover_path)

    @classmethod
    def changes(cls, plan: Dict) -> List[str]:
        """
        Allow address moves, data reads, updates to the groups' module_version tag values, and for each pool the
        alarms topic's new key, its alias, and the topic's update to it.

        :param plan: The plan, as ``terraform show -json`` gives it.
        :return: One line per unexpected resource change.
        """
        return [
            f"{resource['change']['actions']} {resource['address']}"
            for resource in plan.get("resource_changes", [])
            if resource["change"]["actions"] not in (["no-op"], ["read"])
            and not cls._only_module_version_changed(resource)
            and not cls._alarms_key_created(resource)
            and not cls._only_alarms_topic_key_changed(resource)
        ]

    @staticmethod
    def missing_alarms_key(plan: Dict, pool: str) -> List[str]:
        """
        List what the upgrade must do for a pool's alarms topic, and the plan doesn't.

        :param plan: The plan, as ``terraform show -json`` gives it.
        :param pool: The pool's module call, e.g. ``warm_pool``.
        :return: The addresses of the key, its alias and the topic, under the pool's module call, that the plan leaves
            as they are. ``changes`` says whether what it does to the others is right.
        """
        changed = {
            resource["address"]
            for resource in plan.get("resource_changes", [])
            if resource["change"]["actions"] not in (["no-op"], ["read"])
        }
        return [
            address
            for address in (*ALARMS_KEY_CREATED, ALARMS_TOPIC)
            if f"module.{pool}.{address}" not in changed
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

    @staticmethod
    def _alarms_key_created(resource: Dict) -> bool:
        """
        :param resource: One entry from the plan's ``resource_changes``.
        :return: Whether it creates a pool's one key for the alarms topic, or that key's alias.
        """
        return resource["change"]["actions"] == ["create"] and resource["address"] in {
            f"module.{pool}.{address}"
            for pool in POOLS
            for address in ALARMS_KEY_CREATED
        }

    @classmethod
    def _has_unknown(cls, value: object) -> bool:
        """
        :param value: A subtree of Terraform's ``after_unknown`` mask.
        :return: Whether any attribute is known only after apply.
        """
        if isinstance(value, dict):
            return any(cls._has_unknown(item) for item in value.values())
        if isinstance(value, list):
            return any(cls._has_unknown(item) for item in value)
        return value is True

    @classmethod
    def _only_alarms_topic_key_changed(cls, resource: Dict) -> bool:
        """
        :param resource: One entry from the plan's ``resource_changes``.
        :return: Whether the only change is a pool's alarms topic going, in place, from the AWS managed key for SNS to
            a key that the apply makes.
        """
        change = resource["change"]
        if resource["address"] not in {
            f"module.{pool}.{ALARMS_TOPIC}" for pool in POOLS
        } or change["actions"] != ["update"]:
            return False
        unknown = change["after_unknown"].copy()
        # Terraform leaves an attribute that it doesn't know yet out of after.
        if unknown.pop("kms_master_key_id", None) is not True or cls._has_unknown(
            unknown
        ):
            return False
        before = change["before"].copy()
        return (
            before.pop("kms_master_key_id", None) == OLD_ALARMS_TOPIC_KEY
            and before == change["after"]
        )

    @classmethod
    def _only_module_version_changed(cls, resource: Dict) -> bool:
        """
        :param resource: One entry from the plan's ``resource_changes``.
        :return: Whether the only change is a new value for a runner group's existing module_version tag.
        """
        change = resource["change"]
        if resource["address"] not in POOL_GROUPS or change["actions"] != ["update"]:
            return False
        if cls._has_unknown(change.get("after_unknown")):
            return False

        before = change["before"].copy()
        after = change["after"].copy()
        # Terraform serializes the tag set as a list. Ignore order but reject duplicate keys.
        for group in (before, after):
            tags = group.get("tag") or []
            by_key = {tag["key"]: tag.copy() for tag in tags}
            if len(by_key) != len(tags) or "module_version" not in by_key:
                return False
            group["tag"] = by_key

        old = before["tag"]["module_version"].pop("value", None)
        new = after["tag"]["module_version"].pop("value", None)
        return (
            isinstance(old, str)
            and isinstance(new, str)
            and old != new
            and before == after
        )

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


class TestModeOffPlan:
    """Check the upgrade rule against Terraform plan entries without creating AWS resources."""

    NAME = {"key": "Name", "value": "runner", "propagate_at_launch": True}
    OLD = {"key": "module_version", "value": FROM_VERSION, "propagate_at_launch": True}
    NEW = {**OLD, "value": "8.0.0"}
    # Terraform may return the tag set in a different order after the update.
    BEFORE = {"tag": [NAME, OLD], "min_size": 0}
    AFTER = {"tag": [NEW, NAME], "min_size": 0}
    UPDATE = {
        "actions": ["update"],
        "before": BEFORE,
        "after": AFTER,
        "after_unknown": {"tag": [{}, {}]},
    }

    def test_only_runner_groups_can_update_the_version(self) -> None:
        """Report the unrelated group even when both runner groups have valid version updates."""
        other = "module.spot.aws_autoscaling_group.other"
        resources = [
            {"address": address, "change": self.UPDATE}
            for address in (
                "module.spot.aws_autoscaling_group.actions-runner",
                "module.warm_pool.aws_autoscaling_group.actions-runner",
                other,
            )
        ]
        assert ModeOffUpgrade.changes({"resource_changes": resources}) == [
            f"['update'] {other}"
        ]

    @pytest.mark.parametrize(
        "change",
        [
            {"actions": ["delete", "create"]},
            {"after_unknown": {"launch_template": [{"version": True}]}},
            {"before": {**BEFORE, "tag": [NAME]}},
            {"after": {**AFTER, "tag": [NAME]}},
            {"after": {**AFTER, "tag": [NEW, NEW, NAME]}},
            {"after": {**AFTER, "tag": [{**NEW, "key": "release"}, NAME]}},
            {"after": {**AFTER, "tag": [{**NEW, "propagate_at_launch": False}, NAME]}},
            {"after": {**AFTER, "tag": [NEW, {**NAME, "value": "other"}]}},
            {"after": {**AFTER, "min_size": 1}},
        ],
        ids=[
            "replacement",
            "unknown",
            "added",
            "removed",
            "duplicate",
            "renamed",
            "propagation",
            "other-tag",
            "capacity",
        ],
    )
    def test_rejects_other_changes(self, change: Dict) -> None:
        """A release must not hide any other change to the group or its tags."""
        resource = {
            "address": "module.spot.aws_autoscaling_group.actions-runner",
            "change": {**self.UPDATE, **change},
        }
        assert ModeOffUpgrade.changes({"resource_changes": [resource]})

    class TestAlarmsTopicKey:
        """Check what the rule admits for the alarms topic's own key (issue #135), and that nothing like it passes."""

        KEY = "module.spot.aws_kms_key.this"
        ALIAS = "module.spot.aws_kms_alias.this"
        TOPIC = "module.spot.aws_sns_topic.alarms"
        CREATE = {
            "actions": ["create"],
            "before": None,
            "after": {},
            "after_unknown": {},
        }
        # The attributes that the plan knows, of which a real one has more.
        AFTER = {"name": "group-alarms", "tags": {"service": "actions-runner"}}
        BEFORE = {**AFTER, "kms_master_key_id": OLD_ALARMS_TOPIC_KEY}
        UNKNOWN = {"kms_master_key_id": True, "tags": {}}
        UPDATE = {
            "actions": ["update"],
            "before": BEFORE,
            "after": AFTER,
            "after_unknown": UNKNOWN,
        }

        @classmethod
        def upgrade(cls, *pools: str) -> List[Dict]:
            """
            :param pools: The module calls of some pools.
            :return: What the plan does for the alarms topics of these pools.
            """
            return [
                {
                    "address": address.replace("module.spot", f"module.{pool}"),
                    "change": change,
                }
                for pool in pools
                for address, change in (
                    (cls.KEY, cls.CREATE),
                    (cls.ALIAS, cls.CREATE),
                    (cls.TOPIC, cls.UPDATE),
                )
            ]

        def test_each_pool_may_get_its_key(self) -> None:
            """The key and its alias are created, and the topic gets the key in place, in both pools."""
            plan = {"resource_changes": self.upgrade(*POOLS)}
            assert not ModeOffUpgrade.changes(plan)
            assert not any(
                ModeOffUpgrade.missing_alarms_key(plan, pool) for pool in POOLS
            )

        @pytest.mark.parametrize(
            "address",
            [
                "module.spot.aws_kms_key.this[0]",
                "module.spot.aws_kms_key.this[1]",
                "module.spot.aws_kms_key.other",
                "module.spot.aws_kms_alias.other",
                "module.spot.aws_kms_grant.alarms",
                "module.spot.aws_sns_topic.alarms",
                "module.spot.module.record_metric.aws_kms_key.this",
                "module.other.aws_kms_key.this",
                "aws_kms_key.this",
            ],
        )
        def test_rejects_another_new_resource(self, address: str) -> None:
            """
            A second key, another kind of resource, or a key anywhere else isn't the topic's key.

            :param address: What the plan creates.
            """
            plan = {
                "resource_changes": self.upgrade(*POOLS)
                + [{"address": address, "change": self.CREATE}]
            }
            assert ModeOffUpgrade.changes(plan) == [f"['create'] {address}"]

        @pytest.mark.parametrize("address", [KEY, ALIAS])
        @pytest.mark.parametrize(
            "actions",
            [["update"], ["delete"], ["delete", "create"], ["create", "delete"]],
            ids="-".join,
        )
        def test_rejects_any_other_action_on_the_key(
            self, address: str, actions: List[str]
        ) -> None:
            """
            A 7.0.1 pool has no key, so the upgrade can only create it.

            :param address: The key, or its alias.
            :param actions: What the plan does to it.
            """
            resource = {
                "address": address,
                "change": {**self.CREATE, "actions": actions},
            }
            assert ModeOffUpgrade.changes({"resource_changes": [resource]})

        @pytest.mark.parametrize(
            "change",
            [
                {"actions": ["delete", "create"]},
                {"actions": ["create", "delete"]},
                {"actions": ["delete"]},
                {"after": {**AFTER, "name": "other-alarms"}},
                {"after": {**AFTER, "tags": {}}},
                {"after": {"name": "group-alarms"}},
                {"after": {**AFTER, "display_name": "Alarms"}},
                {"after_unknown": {**UNKNOWN, "arn": True}},
                {"after_unknown": {**UNKNOWN, "tags": {"service": True}}},
                # The topic without a key, and with a key that isn't made in this apply.
                {
                    "after": {**AFTER, "kms_master_key_id": None},
                    "after_unknown": {"tags": {}},
                },
                {
                    "after": {**AFTER, "kms_master_key_id": "alias/other"},
                    "after_unknown": {"tags": {}},
                },
                {"before": {**BEFORE, "kms_master_key_id": "alias/other"}},
                {"before": AFTER},
            ],
            ids=[
                "replaced",
                "replaced-create-first",
                "deleted",
                "name",
                "tag",
                "attribute-removed",
                "attribute-added",
                "unknown-arn",
                "unknown-tag",
                "no-key",
                "known-key",
                "from-another-key",
                "from-no-key",
            ],
        )
        def test_rejects_other_changes_of_the_topic(self, change: Dict) -> None:
            """
            A replaced topic loses its subscriptions, and no other attribute of it may change.

            :param change: What differs from the update that the rule admits.
            """
            resource = {"address": self.TOPIC, "change": {**self.UPDATE, **change}}
            assert ModeOffUpgrade.changes({"resource_changes": [resource]}) == [
                f"{resource['change']['actions']} {self.TOPIC}"
            ]

        @pytest.mark.parametrize(
            "address",
            [
                "module.spot.module.record_metric.module.lambda_monitored.aws_sns_topic.alarms",
                "module.other.aws_sns_topic.alarms",
            ],
            ids=["lambdas", "another-pool"],
        )
        def test_rejects_the_same_update_of_another_topic(self, address: str) -> None:
            """
            The Lambdas' topics stay as they are.

            :param address: The topic that the plan updates.
            """
            resource = {"address": address, "change": self.UPDATE}
            assert ModeOffUpgrade.changes({"resource_changes": [resource]})

        @pytest.mark.parametrize("missing", [KEY, ALIAS, TOPIC])
        def test_finds_what_the_plan_leaves_out(self, missing: str) -> None:
            """
            A plan that doesn't fix a pool's topic fails too, also when the other pool's is fixed.

            :param missing: What the plan leaves as it is.
            """
            plan = {
                "resource_changes": [
                    (
                        {
                            **resource,
                            "change": {**resource["change"], "actions": ["no-op"]},
                        }
                        if resource["address"] == missing
                        else resource
                    )
                    for resource in self.upgrade(*POOLS)
                ]
            }
            assert ModeOffUpgrade.missing_alarms_key(plan, "spot") == [
                missing.removeprefix("module.spot.")
            ]
            assert not ModeOffUpgrade.missing_alarms_key(plan, "warm_pool")


@pytest.mark.parametrize("aws_provider_version", ["~> 6.0"], ids=["aws-6"])
def test_upgrade_from_7_0_1_with_mode_off(
    service_network,
    test_role_arn,
    keep_after,
    github_token,
    aws_region,
    aws_provider_version,
):
    """
    Upgrading 7.0.1 pools with runnerd mode off preserves the pools and their configuration.

    1. Apply 7.0.1 from the registry: a pool with a warm pool and a Spot pool
    2. Plan the same configuration with this checkout as the source
    3. Reject every resource change except an in-place update to the group's module_version tag value, and the alarms
       topic's own key: the key and its alias created, and the topic updated in place
    4. Fail unless each pool's alarms topic gets its key
    5. Fail unless, in each pool, every address that gained count reached the plan as a move to index 0
    """
    assert github_token, "Set GitHub token value with --github-token CLI argument."
    stack = ModeOffUpgrade(TERRAFORM_MODULE_DIR)
    stack.reset()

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

    try:
        stack.apply_from_version()
        plan = stack.plan_checkout()

        changes = stack.changes(plan)
        assert not changes, (
            f"Upgrading {FROM_VERSION} pools with runnerd off may only update the module_version tag value and give "
            f"the alarms topic its own key. Found {', '.join(changes)}"
        )
        for pool in POOLS:
            unfixed = stack.missing_alarms_key(plan, pool)
            assert not unfixed, (
                f"In {pool}, the upgrade must give the alarms topic its own key, and the plan leaves these as they "
                f"are: {unfixed}"
            )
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
