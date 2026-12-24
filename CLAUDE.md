# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## First Steps

**Your first tool call in this repository MUST be reading .claude/CODING_STANDARD.md.
Do not read any other files, search, or take any actions until you have read it.**
This contains InfraHouse's comprehensive coding standards for Terraform, Python, and general formatting rules.

## Project Overview

This is an InfraHouse Terraform module (`terraform-aws-actions-runner`) that provisions GitHub Actions self-hosted runners on AWS using EC2 Auto Scaling Groups. It supports both GitHub token and GitHub App authentication, warm pools, spot instances, and automated runner lifecycle management via Lambda functions. In runnerd mode (`enable_runnerd = true`, SEC-95) it launches runnerd hosts instead: a fixed group of Spot instances with nested virtualization, each running a VM per job (see "runnerd mode" below and `docs/runnerd.md`).

## Common Commands

```bash
make bootstrap          # Install Python dependencies and git hooks
make format             # Format all code (terraform fmt + black)
make lint               # Check formatting (black --check + terraform fmt -check)
make docs               # Regenerate README.md via terraform-docs
make test-keep          # Run integration tests, keep infrastructure after
make test-clean         # Run integration tests, destroy infrastructure after
make test                # Run the full CI suite, including pool teardown and mode-off upgrade tests
make test-migration-keep   # Run migration tests, keep infrastructure
make test-migration-clean  # Run migration tests, destroy infrastructure
make clean              # Remove .terraform dirs, lockfiles, pytest cache
make release-patch      # Bump patch version, update CHANGELOG, tag
```

### Running a specific test

```bash
pytest -xvvs --aws-region=us-west-2 \
  --test-role-arn=arn:aws:iam::303467602807:role/actions-runner-tester \
  -k "test_name_pattern" \
  --github-token $GITHUB_TOKEN \
  tests/test_module.py
```

Tests require AWS credentials (via `--test-role-arn`) and a GitHub token (`--github-token`). They create real AWS infrastructure (EC2 instances, ASGs, Lambdas).

`test-keep` and `test-clean` run `tests/test_module.py` and `tests/test_upgrade_mode_off.py` filtered by `TEST_SELECTOR`, e.g. `TEST_SELECTOR=test_runnerd_mode` or `TEST_SELECTOR=test_upgrade_from_7_0_1`.

## Architecture

### Root Module

The root module creates:
- **Launch Template + ASG** (`main.tf`, `autoscaling.tf`) — EC2 instances with cloud-init provisioning via Puppet
- **Security Group** (`security_group.tf`) — network rules for runner instances
- **IAM Instance Profile** — via external `infrahouse/instance-profile/aws` module
- **CloudWatch Alarms** (`cloudwatch.tf`) — ASG health monitoring
- **Lifecycle Hooks** — three hooks: registration (on launch), bootstrap (on launch), deregistration (on terminate)

### Sub-modules (in `modules/`)

Each sub-module contains a Python Lambda function and EventBridge trigger:

- **`runner_registration/`** — Triggered by ASG launch lifecycle events. Delivers the new EC2 instance its GitHub Actions runner registration token over SSM, with infrahouse-core's `RegistrationTokenSender` (SEC-46): the instance makes a key in a ramfs, the Lambda verifies its AWS-signed identity document and lifecycle state, and writes the token encrypted to that key. No secret is created, and the instance role has no Secrets Manager access. Puppet registers the runner with the delivered token (fact `registration_token_delivery = "ssm"`).
- **`runner_deregistration/`** — Triggered by ASG terminate lifecycle events. Removes the runner from GitHub before the instance is terminated. Uses `terraform-aws-lambda-monitored` for built-in error alerting.
- **`record_metric/`** — Runs on a schedule via EventBridge. Publishes custom CloudWatch metrics (e.g., idle runner count) for autoscaling decisions.

### runnerd mode (SEC-95)

`enable_runnerd = true` (off by default) launches runnerd hosts; the host's settings are the `runnerd` object (`hosts`, `slots`, `slot_vcpus`, `slot_memory_gb`, `extra_instance_types`). Its resources are in `runnerd.tf`:
- `terraform_data.runnerd` preconditions refuse: no `ami_id`; any credential but `github_app_kms_key_arn` with `github_app_id`; a mode-off-only input set to non-default; `extra_policies`/`extra_instance_profile_permissions`; an `extra_repos` entry with `authFrom`.
- `data.aws_ec2_instance_type.runnerd` postconditions refuse a type without `nested-virtualization` in `supported_cpu_features`, or too small for the slots (vCPUs per slot, memory of all slots + 2 GiB).
- The host's role (`aws_iam_role.runnerd`, its policy `data.aws_iam_policy_document.runnerd`, `aws_iam_instance_profile.runnerd`): `kms:Sign` with RS256 on the App's key, `CompleteLifecycleAction`/`RecordLifecycleActionHeartbeat` on its own group, SSM's managed policy, the registration-token-secrets Deny. Nothing else. Not `module.instance-profile`, which adds `ec2:DescribeTags` and Inspector CIS actions to every role it makes; that module has `count` (mode off only). `test_runnerd_mode` compares the role's policy document with these statements exactly.
- `module.runnerd_userdata`: Puppet role `runnerd_host` with one structured fact, `runnerd` (the contract with SEC-94, tabled in `docs/runnerd.md`), and the ready script, always gzipped (plain, it is over EC2's 16 KB).
- The ready script, `files/runnerd-ready.sh.tftpl` (a Terraform template, shellcheck-clean): the bootstrap's last command. It waits until every slot has a `Listening for Jobs` line in runnerd's journal, then completes the launch hook with `CONTINUE`, or with `ABANDON` when its wait runs out. `tests/test_runnerd_ready.py` runs it with stand-ins for `aws` and `journalctl`. Its times are in `locals.tf`, and together must stay under the hook's 1800 seconds.
- Alarms `RunnerdNoListeningRunner-<asg>` (record_metric's `IdleRunners`) and `RunnerdHostsBelowSize-<asg>`.

In `main.tf`, the launch template gets `cpu_options.nested_virtualization`, hop limit 1 and gp3; the group is all Spot through the mixed instances policy, `runnerd.hosts` in size with max twice that, an instance maintenance policy and refresh preferences of 100 to 200 percent (launch before terminate), and two `initial_lifecycle_hook`s: `ready` (launch, `ABANDON`) and `drain` (termination, `CONTINUE`). They are the group's own, not `aws_autoscaling_lifecycle_hook`, so that they hold the first host, and so that a destroy still drains the last ones; the group depends on the egress rule for the same reason. No `default_instance_warmup`: a host in service already listens. Not created in runnerd mode (count 0): the registration and deregistration Lambdas, their hooks, the warm pool, the idle-runner alarms and scaling policies, the key pair, the SSH and ICMP ingress rules, the `gha_runner` user data. `moved.tf` keeps their addresses for mode-off pools.

**With runnerd mode off**, upgrading from 7.0.1 may change only the value of the Auto Scaling group's
`module_version` tag. `tests/test_upgrade_mode_off.py` applies 7.0.1 and plans this checkout for both pools.
It rejects every other update, creation, replacement or deletion. A new `count` on an existing resource needs a
`moved` block and an entry in that test's `MOVED_TO_INDEX_ZERO`.

### Authentication Flow

The module supports two auth methods (configured via mutually exclusive variables):
1. **GitHub Token** (`github_token_secret_arn`) — classic PAT stored in Secrets Manager
2. **GitHub App** (`github_app_pem_secret_arn` + `github_app_id`) — generates temporary tokens from a PEM key

### External Dependencies

- `registry.infrahouse.com/infrahouse/instance-profile/aws` — IAM instance profile
- `registry.infrahouse.com/infrahouse/cloud-init/aws` — cloud-init/user data generation
- Provider requirements: Terraform ~> 1.5, AWS >= 6.33 < 7.0 (6.33 added `cpu_options.nested_virtualization`)

## Conventions

- **Commit messages**: Conventional Commits format enforced by `hooks/commit-msg`. Types: `feat`, `fix`, `docs`, `style`, `refactor`, `perf`, `test`, `build`, `ci`, `chore`, `revert`, `security`.
- **Pre-commit hook**: Runs `terraform fmt -check` and updates terraform-docs. Installed via `make bootstrap`.
- **Formatting**: Terraform via `terraform fmt`, Python via `black`. Max line length 120 chars.
- **Releases**: Use `make release-patch|minor|major` (requires `git-cliff` and `bumpversion`). Must be on `main` branch.
- **Version tracking**: `.bumpversion.cfg` updates version in `README.md` and `locals.tf`.
- **Module registry**: CD pipeline publishes to `registry.infrahouse.com` on git tag push.

## Testing

Tests use `pytest` with the `pytest-infrahouse` plugin. Test infrastructure lives in `test_data/actions-runner/` (mode off), `test_data/runnerd/` (runnerd mode) and `test_data/mode-off-upgrade/` (the 7.0.1 upgrade proof). Tests run with AWS provider `~> 6.0` and are parametrized by authentication method. The default test selector is `token-noble-aws-6` (set via `TEST_SELECTOR` in the Makefile). `make test` (CI) runs in pytest-infrahouse's default region, us-east-1; the Makefile's local targets in us-west-2.

- `test_runnerd_mode` applies a runnerd pool of one host with 3 slots, runs a job on it, and has the group replace the host for a new image ID while the job runs. It checks what AWS made (`tests/runnerd_checks.py`): Spot from the group's mixed instances policy (it fails, never falls back to On-Demand, when Spot has no capacity or takes a host back during the test, and the failure says which), nested virtualization, IMDS, the root volume, no inbound rule, no mode-off resources, the hooks, the alarms, the facts, the host's role by IAM policy simulation; the host over SSM (`tests/runnerd_host.py`); and GitHub (`tests/runnerd_job.py`): a runner listens the whole time. Its log marks each proof `11a:` to `11j:`. Instance types come from `NestedVirtualizationTypes` (conftest), which asks EC2 in the test's region.
- Its hosts boot an image made by hand with `make runnerd-test-image REGION=<region>` (`tests/runnerd_image/`), one per region, until SEC-93 publishes the host's. Without one the test fails. Make it again when the runnerd commit in `tests/runnerd_image/__init__.py` moves, or runnerd's `base.yaml` gets a new runner version.
- Its job is `.github/workflows/runnerd-slot-job.yml`, started by a branch the test pushes on the checkout's commit: push your commit before you run the test. The token needs the classic scope `public_repo` or `repo`.
- The plan-time tests need no AWS, except `test_runnerd_instance_type_checked_at_plan`, which reads instance types with the test role and creates nothing.
