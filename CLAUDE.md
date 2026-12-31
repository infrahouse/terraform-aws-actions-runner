# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## First Steps

**Your first tool call in this repository MUST be reading .claude/CODING_STANDARD.md.
Do not read any other files, search, or take any actions until you have read it.**
This contains InfraHouse's comprehensive coding standards for Terraform, Python, and general formatting rules.

## Project Overview

This is an InfraHouse Terraform module (`terraform-aws-actions-runner`) that provisions GitHub Actions self-hosted
runners on AWS using EC2 Auto Scaling Groups. It supports both GitHub token and GitHub App authentication, warm pools,
spot instances, and automated runner lifecycle management via Lambda functions. In runnerd mode (SEC-95,
`enable_runnerd = true`) it launches runnerd hosts instead: a fixed group of Spot instances with nested virtualization,
each running a VM per job. The user sizes the runners, and the module sizes the hosts (see "runnerd mode" below and
`docs/runnerd.md`).

## Common Commands

```bash
make bootstrap          # Install Python dependencies and git hooks
make format             # Format all code (terraform fmt + black)
make lint               # Check formatting (black --check + terraform fmt -check)
make docs               # Regenerate README.md via terraform-docs
make test-keep          # Run integration tests, keep infrastructure after
make test-clean         # Run integration tests, destroy infrastructure after
make test                # Run CI's suite: all but the live token pool and the live upgrade from 7.0.1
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
- **Alarms topic** (`alarms.tf`) — the SNS topic of the module's own alarms, and its KMS key (see below)
- **Lifecycle Hooks** — three hooks: registration (on launch), bootstrap (on launch), deregistration (on terminate)

### Sub-modules (in `modules/`)

Each sub-module contains a Python Lambda function and EventBridge trigger:

- **`runner_registration/`** — Triggered by ASG launch lifecycle events. Delivers the new EC2 instance its GitHub Actions runner registration token over SSM, with infrahouse-core's `RegistrationTokenSender` (SEC-46): the instance makes a key in a ramfs, the Lambda verifies its AWS-signed identity document and lifecycle state, and writes the token encrypted to that key. No secret is created, and the instance role has no Secrets Manager access. Puppet registers the runner with the delivered token (fact `registration_token_delivery = "ssm"`).
- **`runner_deregistration/`** — Triggered by ASG terminate lifecycle events. Removes the runner from GitHub before the instance is terminated. Uses `terraform-aws-lambda-monitored` for built-in error alerting.
- **`record_metric/`** — Runs on a schedule via EventBridge. Publishes custom CloudWatch metrics (e.g., idle runner count) for autoscaling decisions.

### The alarms topic's key (issue #135)

In both modes the module makes one customer managed KMS key for its alarms topic, `aws_kms_key.this`, and the alias
`alias/actions-runner-alarms-<pool>`. CloudWatch publishes as itself, and can't use the AWS managed key for SNS, which
the topic had from 4.0.0 to 9.0.0: every publish failed, and only the alarms' history said so. The key's policy is two
statements, which `test_alarms_topic_key_at_plan` compares exactly: the account administers the key through IAM, and
`cloudwatch.amazonaws.com` gets `kms:GenerateDataKey*` and `kms:Decrypt` for alarms of this account and region
(`aws:SourceAccount`, `aws:SourceArn`). It isn't infrahouse/key/aws, which lets only IAM principals use a key. The
Lambdas' topics are lambda-monitored's own, and have no such key.

### runnerd mode (SEC-95)

`enable_runnerd = true` (off by default) launches runnerd hosts. The user says in the `runnerd` object what a runner is
and how many there are (`runners`, `runner_vcpus`, `runner_memory_gb`, `runner_disk_gb`, the VM's contents
`runner_packages`, `runner_apt_repositories`, `runner_prepull_images`, and `extra_instance_types`), and picks
`instance_type`. The module works out the hosts; there is no input for them, for the runners of a host, or for a host's
disk. Its resources are in `runnerd.tf`, `runnerd_bucket.tf` and `runnerd_logs.tf`:
- The arithmetic, in `runnerd.tf`'s locals, from what `data.aws_ec2_instance_type.runnerd` reports: runners that fit on
  a host = min((memory − 2 GiB) / `runner_memory_gb`, 2 × vCPUs / `runner_vcpus`), rounded down, the smallest over all
  types; hosts = `runners` / that, rounded up; runners per host = `runners` / hosts, rounded up; root volume = 20 +
  runners per host × (`runner_disk_gb` + 5) GB, never less than the image's. The `runnerd_pool` output has the result
  (null with the mode off). `docs/runnerd.md` has the ticket's table, which `test_runnerd_pool_worked_out_at_plan`
  checks row by row.
- `terraform_data.runnerd` preconditions refuse: 8.0.x's names in `runnerd` (`hosts`, `slots`, `slot_vcpus`,
  `slot_memory_gb`, which the object type names only so that they can be refused: Terraform drops an unnamed attribute
  silently); a number of `runnerd` that isn't whole or is under 1; contents that runnerd would refuse (the forms in
  `local.runnerd_content_forms` are runnerd's `CONTENTS_*`: change both together); any credential but
  `github_app_kms_key_arn` with `github_app_id`; a mode-off-only input set to non-default, `root_volume_size` among
  them; `extra_policies`/`extra_instance_profile_permissions`; an `extra_repos` entry with `authFrom`.
- No rule of the mode is a variable `validation`: a pool with the mode off ignores `runnerd`, whatever is in it.
  Terraform works out the mode's locals for such a pool too, so none may fail on a value that the mode refuses:
  `local.runnerd_numbers` has 1 for a number under 1.
- An error of the contents says where the value is (`runnerd.runner_apt_repositories[0].url`) and the form it must have,
  never the value: it can hold a password, and plans go to CI logs and pull request comments. The refusal tests put
  `RUNNERD_SECRET` into every kind of value and look for it in the output.
- The `runnerd_pool` output's precondition refuses a root volume over gp3's 65536 GB, with `runner_disk_gb` in the
  message. It isn't with the others in `terraform_data.runnerd`, because it needs what EC2 reports, and they must fail
  before Terraform has read that. Terraform checks it whether or not the caller reads the output. A `runner_disk_gb`
  too small for what goes into the slot image is documented only: the plan can't tell how much that is.
- The contents' type is `any`, so that the plan can refuse what runnerd would: `list(string)` turns a number into a
  string, and `list(object)` drops an unknown key. The locals carry each value as its JSON, because one expression over
  values of different types turns them into one type. A variable that passes the contents on (the example's, the test
  fixture's) is `any` too.
- `data.aws_ec2_instance_type.runnerd` postconditions refuse a type without `nested-virtualization` in
  `supported_cpu_features`, without the memory for one runner beside the host's 2 GiB, or with fewer vCPUs than one
  runner. The module checks the types and never chooses them.
- `ami_id` is optional: without it, `data.aws_ami.ubuntu`, the lookup both modes share. It has no `count`: an `ami_id`
  known only after apply must still plan. A host makes its slots itself (`ih-github runnerd-host` of
  infrahouse-toolkit, which puppet-code's role runs), so no image needs anything built in.
- The slot image bucket (`runnerd_bucket.tf`), `module.runnerd_bucket` (infrahouse/s3-bucket/aws), in runnerd mode only:
  no versioning, no replica, SSE-S3, `force_destroy`. Hosts share the image of their slots under `images/` and hold its
  lock under `locks/`. Its policy is three Deny statements for every principal: `PutObject` on `images/*` without
  `If-None-Match`, `PutObject` on `locks/*` without `If-None-Match` and `If-Match`, both only for
  `s3:ObjectCreationOperation` (so a multipart upload's parts pass), and `DeleteObject` on `locks/*` without `If-Match`.
  It asks for a condition and can't tell a lock's holder: that is the hosts' lock protocol. Lifecycle: images 7 days,
  locks 1, unfinished uploads 1. `time_sleep.runnerd_bucket_policy_gone` sits between the policy and the bucket (the
  policy's document reads the bucket's ARN from it), so a destroy deletes the policy, waits 60 s, then empties the
  bucket: the policy refuses the plain delete of a lock that `force_destroy` sends.
- The hosts' log group (`runnerd_logs.tf`), `/runnerd/<asg name>`, in runnerd mode only:
  `cloudwatch_log_group_retention`, CloudWatch's own encryption, and a destroy deletes it with its events. The role's
  policy and the user data read the resource, so it is there before the first host and goes after the last. The module
  gives the group, the grant and the fact `cloudwatch_log_group`; the role's CloudWatch agent ships five files, in
  streams that begin with the instance ID (puppet-code's `runnerd_host::cloudwatch_agent`). The agent is up before the
  slots are made: a host where it can't be installed or kept up fails its Puppet run, and never gets ready.
- The host's role (`aws_iam_role.runnerd`, its policy `data.aws_iam_policy_document.runnerd`,
  `aws_iam_instance_profile.runnerd`): `kms:Sign` with RS256 on the App's key,
  `CompleteLifecycleAction`/`RecordLifecycleActionHeartbeat` on its own group, `s3:ListBucket` on the pool's bucket,
  `GetObject`/`PutObject`/`AbortMultipartUpload` on `images/*`, `GetObject`/`PutObject`/`DeleteObject` on `locks/*`,
  `logs:CreateLogStream`/`logs:PutLogEvents` on the streams of its pool's log group, SSM's managed policy, the
  registration-token-secrets Deny. Nothing else. Not `module.instance-profile`, which adds `ec2:DescribeTags` and
  Inspector CIS actions to every role it makes; that module has `count` (mode off only). `test_runnerd_mode` compares
  the role's policy document with these statements exactly.
  The policy's description stays as it is when a grant changes: another text replaces the policy, where another
  document updates it. `create_before_destroy` on the policy and its attachment keeps the hosts' grants if it is
  replaced all the same, as it is from 8.0.x.
- `module.runnerd_userdata`: Puppet role `runnerd_host` with one structured fact, `runnerd` (the contract with SEC-94,
  tabled in `docs/runnerd.md`), and the ready script, always gzipped (plain, it is over EC2's 16 KB). The fact's
  `slots`, `slot_vcpus`, `slot_memory_gb` keep their names and carry the worked-out runners per host and the runner's
  size; `slot_disk_gb`, `slot_image_bucket`, `packages`, `apt_repositories` and `prepull_images` go to the command
  that makes the slots, and `cloudwatch_log_group` to the host's CloudWatch agent.
- The ready script, `files/runnerd-ready.sh.tftpl` (a Terraform template, shellcheck-clean): the bootstrap's last
  command. It waits until every slot has a `Listening for Jobs` line in runnerd's journal, then completes the launch
  hook with `CONTINUE`, or with `ABANDON` when its wait runs out. `tests/test_runnerd_ready.py` runs it with stand-ins
  for `aws` and `journalctl`. Its times are in `locals.tf`, and together must stay under the hook's 1800 seconds; "The
  times of a start" in `docs/runnerd.md` adds up the longest start that must fit, for 3 runners per host, and "How many
  runners the times allow" estimates how far that holds. The plan takes any number.
- Alarms `RunnerdNoListeningRunner-<asg>` (record_metric's `IdleRunners`, 10 minutes) and `RunnerdHostsBelowSize-<asg>`
  (20 minutes: a first host that builds the slot image is in service after about 10, with 3 runners). The second treats
  missing data as not breaching: as breaching, a new group's minutes before its first datapoint fired it.

In `main.tf`, the launch template gets `cpu_options.nested_virtualization`, hop limit 1, gp3 and the worked-out root
volume; the group is all Spot through the mixed instances policy, the worked-out hosts in size with max twice that, an
instance maintenance policy and refresh preferences of 100 to 200 percent (launch before terminate), and two
`initial_lifecycle_hook`s: `ready` (launch, `ABANDON`) and `drain` (termination, `CONTINUE`). They are the group's own,
not `aws_autoscaling_lifecycle_hook`, so that they hold the first host, and so that a destroy still drains the last
ones; the group depends on the egress rule for the same reason. No `default_instance_warmup`: a host in service already
listens. Not created in runnerd mode (count 0): the registration and deregistration Lambdas, their hooks, the warm pool,
the idle-runner alarms and scaling policies, the key pair, the SSH and ICMP ingress rules, the `gha_runner` user data.
`moved.tf` keeps their addresses for mode-off pools.

**With runnerd mode off**, upgrading from 7.0.1 may change only this:

- the value of the Auto Scaling group's `module_version` tag, in place;
- the alarms topic's key (issue #135): `aws_kms_key.this` and `aws_kms_alias.this` are created, one of each per
  pool, and `aws_sns_topic.alarms` goes in place from `alias/aws/sns` to that key, with no other attribute changed. The
  topic must never be replaced: that would lose its confirmed subscriptions.

`test_upgrade_from_7_0_1_with_mode_off`, which runs by hand, applies 7.0.1 and plans this checkout for both pools. It
rejects every other update, creation, replacement or deletion, by the rule in `ModeOffUpgrade`, and a plan that leaves
the topic without its key. CI runs the rule's offline tests, `TestModeOffPlan`, in the same
`tests/test_upgrade_mode_off.py`. A new `count` on an existing resource needs a `moved` block and an entry in that
file's `MOVED_TO_INDEX_ZERO`.

### Authentication Flow

The module supports two auth methods (configured via mutually exclusive variables):
1. **GitHub Token** (`github_token_secret_arn`) — classic PAT stored in Secrets Manager
2. **GitHub App** (`github_app_pem_secret_arn` + `github_app_id`) — generates temporary tokens from a PEM key

### External Dependencies

- `registry.infrahouse.com/infrahouse/instance-profile/aws` — IAM instance profile
- `registry.infrahouse.com/infrahouse/cloud-init/aws` — cloud-init/user data generation
- `registry.infrahouse.com/infrahouse/s3-bucket/aws` — a runnerd pool's slot image bucket (runnerd mode only). It needs
  Terraform 1.9, as lambda-monitored, which every pool uses, already does
- Provider requirements: Terraform ~> 1.5, AWS >= 6.33 < 7.0 (6.33 added `cpu_options.nested_virtualization`),
  `hashicorp/time` for the wait at a runnerd bucket's destroy (lambda-monitored requires it too)

## Conventions

- **Commit messages**: Conventional Commits format enforced by `hooks/commit-msg`. Types: `feat`, `fix`, `docs`, `style`, `refactor`, `perf`, `test`, `build`, `ci`, `chore`, `revert`, `security`.
- **Pre-commit hook**: Runs `terraform fmt -check` and updates terraform-docs. Installed via `make bootstrap`.
- **Formatting**: Terraform via `terraform fmt`, Python via `black`. Max line length 120 chars.
- **Releases**: Use `make release-patch|minor|major` (requires `git-cliff` and `bumpversion`). Must be on `main` branch.
- **Version tracking**: `.bumpversion.cfg` updates version in `README.md` and `locals.tf`.
- **Module registry**: CD pipeline publishes to `registry.infrahouse.com` on git tag push.

## Testing

Tests use `pytest` with the `pytest-infrahouse` plugin. Test infrastructure lives in `test_data/actions-runner/` (mode off), `test_data/runnerd/` (runnerd mode) and `test_data/mode-off-upgrade/` (the 7.0.1 upgrade proof). Tests run with AWS provider `~> 6.0` and are parametrized by authentication method. The default test selector is `kms-noble-aws-6` (set via `TEST_SELECTOR` in the Makefile). `make test` (CI) runs in pytest-infrahouse's default region, us-east-1; the Makefile's local targets in us-west-2.

- `make test`, which CI runs on every PR, leaves out two live tests of the pools with the mode off (Aleks, 2026-12-26),
  for their hour and a half. It still runs two live pools: `test_module[kms-noble-aws-6]`, a pool with the mode off at
  work (a real runner registers, comes back from the warm pool, and leaves GitHub), and `test_runnerd_mode`. By hand,
  each with `make test-clean`:
  - `TEST_SELECTOR=token-noble-aws-6`: the same pool as the kms case, authenticating with a GitHub token.
  - `TEST_SELECTOR=test_upgrade_from_7_0_1`: a pool with the mode off doesn't change, but for what "With runnerd mode
    off" above names. CI does run the offline tests of its rule, `TestModeOffPlan`, but a change that replaces or
    updates such a pool's resources can get past CI.
- CI's log is public. `make test` runs pytest through `tests/redacted_output.py`, which takes AWS account IDs and ARNs
  out of all it prints, Terraform's output and errors among it, and keeps its exit status. If nobody reads the log any
  more, it still lets pytest and Terraform finish, destroys included, and then fails. `make` doesn't echo that command,
  which has the role's ARN. The local targets print everything.
- Both live pools check that an alarm of the module publishes (`tests/alarms_topic.py`, issue #135): they set
  `ASGLaunchStuck-<asg>` to `ALARM` for a reason with an ID of its own, and read that alarm's history until it has the
  successful action whose message has that reason, on the module's topic. Any failed action in the history fails the
  test, an old one too. CloudWatch documents no schema for an action's data, so `AlarmAction` takes any: what it can't
  read is no success, doesn't end the check, and is named in the error at the deadline. The alarm is in both modes, has
  no action but the notification, and no other check reads it: another check must not rely on its state.
  `tests/test_alarms_topic.py` tests the reader offline.
- `test_runnerd_mode` applies a runnerd pool of 3 runners of 2 vCPUs and 4 GiB, which the module puts on one host, runs
  a job on it, and has the group replace the host while the job runs, for other user data: a marker file's, through
  `extra_files`, which leaves the slots' contents, and so their image, as they are. It checks what AWS made
  (`tests/runnerd_checks.py`): the group's size and the `runnerd_pool` output, Spot from the group's mixed instances
  policy (it fails, never falls back to On-Demand, when Spot has no capacity or takes a host back during the test, and
  the failure says which), nested virtualization, IMDS, the root volume and its size, no inbound rule, no mode-off
  resources, the hooks, the alarms, that the one on hosts below size never fired (its history), the facts, the host's
  role by its policy document and by IAM policy simulation; the slot image bucket on S3 itself
  (`tests/runnerd_bucket.py`): its lifecycle, no public access, and its policy, tried as the test's own administrator
  role; the log group (`tests/runnerd_logs.py`): its settings, writes that the host tries with its own role, and the
  first host's bootstrap output, which must still be there after the host's end; the host over SSM
  (`tests/runnerd_host.py`), its slots' number and sizes among it; and GitHub (`tests/runnerd_job.py`): a runner
  listens the whole time. It leaves an image and a lock in the bucket, and a line in the log group, which the destroy
  must take. Its log marks each proof `11a:` to `11s:`. Instance types come from `NestedVirtualizationTypes`
  (conftest), which asks EC2 in the test's region.
- Its hosts boot Canonical's image, and nothing is made by hand for them. The first host builds the slot image and
  uploads it, and its replacement downloads that one. `tests/runnerd_start.py` reads both, and how long each start took,
  from the hosts' bootstrap logs, by the lines of `ih-github runnerd-host` and `runner-slot-image`: a changed wording
  there fails the test.
- The job itself checks its slot, with `tests/runnerd_slot_checks.py`, which has the standard library only: that the
  contents of `test_data/runnerd/runner_contents.json` are there, and what the slot reaches (DNS, the internet, AWS's
  API) and doesn't (a metadata token, the host, the VPC's resolver, another slot). The test runs the same requests on
  the host as a control: each must answer there. The job's log is public, so the checks print names and results, and
  never an address.
- Its job is `.github/workflows/runnerd-slot-job.yml`, started by a branch the test pushes on the checkout's commit: push your commit before you run the test. The token needs the classic scope `public_repo` or `repo`.
- The plan-time tests need no AWS, except `test_runnerd_instance_type_checked_at_plan`,
  `test_runnerd_volume_over_the_largest_refused_at_plan`, `test_runnerd_refused_numbers_break_no_arithmetic`,
  `test_runnerd_pool_worked_out_at_plan` and `test_runnerd_root_volume_is_no_smaller_than_the_images`, which read
  instance types and images with the test role and create nothing. The last two plan with `-target` on the data sources
  that the `runnerd_pool` output reads, so they need no subnet. `test_runnerd_log_group_at_plan` and
  `test_no_runnerd_log_group_with_the_mode_off` need the test role too: they plan with `-target` on the log group.
  So does `test_alarms_topic_key_at_plan`, on the alarms topic's key and its alias.
