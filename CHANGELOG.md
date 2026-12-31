# Changelog

All notable changes to this project will be documented in this file.

## [9.0.1] - 2026-12-31

### Bug Fixes

- The emails of the module's own alarms never arrived from 4.0.0 to 9.0.0, and arrive now

### Documentation

- What the alarms topic's own key means for an upgrade, and who can publish to the topic
- CLAUDE.md names what an upgrade from 7.0.1 may change now, and the alarms topic's checks
- How to be sure that the module's own alarm emails arrive
- The check of the alarm emails compares the topic's whole ARN

### Refactor

- The alarms topic's key and alias are called this

### Testing

- Read from an alarm's history whether its notification was published
- The alarms topic's check passes on its own notification only
- TestModeOffPlan has the cases of the alarms topic's key too
- A line of the tests' output is in CI's log at once
- A lost log doesn't stop the tests' destroy
- An alarm action of unknown shape doesn't end the topic's check

### Ci

- Make test prints no AWS account ID and no ARN

## [9.0.0] - 2026-12-30

### Bug Fixes

- A line counts as listening only for the slot runnerd names
- The alarm on hosts below the group's size waits for a first build
- The plan checks runnerd's inputs as they are written, and only in runnerd mode
- A new runnerd pool doesn't fire the alarm on hosts below its size
- Refuse a runner's disk that no EC2 volume can hold
- A runnerd host keeps its grants while its role's policy changes

### Documentation

- What a runnerd host does before it is in service
- The launch hook in the architecture's runnerd section
- Runnerd mode as the user sizes it, and the upgrade to 9.0.0
- The other pages, the README and the example follow the new inputs
- Nothing but the CHANGELOG names SEC-93
- The bucket's policy asks for a condition, it doesn't know a lock's holder
- CLAUDE.md follows the fixes, at 120 characters a line
- Say how many runners per host the times allow
- Describe the log group of a runnerd pool's hosts
- Say which events the log retention is about
- Say what a job can write to a runnerd pool's log group
- A runnerd host makes its slots on an ordinary Ubuntu image
- The times of a start, from a run that measured each part
- A host that waits for an image has time for about 13 runners, not 14
- The hosts ship their logs, and what a failed start looks like
- The times of a start, measured with the CloudWatch agent
- The runnerd example starts with the inputs that its README gives
- The way back from 9.0.0 to 8.0.x, for a pool whose new hosts don't start
- A destroy waits for a runnerd host that isn't in service, too
- The runnerd test's docstring lists proof 11r

### Features

- A runnerd host goes into service once its runners listen
- A runnerd pool's inputs size the runners, and the module sizes the hosts
- Ami_id is optional in runnerd mode
- What a job finds in its VM is the pool's to say
- A bucket through which a runnerd pool's hosts share their slot image
- Give a runnerd pool a log group that its hosts may write to

### Refactor

- One helper makes the policy simulations' IAM client
- The image tool's signal handler is a method of its class
- Name the only log group resource as the coding standard says

### Styling

- Keep the ready script and the Makefile within 120 characters
- Gzip_userdata's description within 120 characters

### Testing

- A tool makes the image the runnerd test boots
- A job runs on a runnerd host while the group replaces it
- Print what the runnerd test's helpers log
- The role checks outlast IAM's throttling
- The listening watch holds to 15 seconds, from before the apply
- A failed runnerd test says when Spot took a host back
- The plan works out the hosts, and refuses the old inputs and bad contents
- A live pool's size, role and bucket
- The bucket check aborts an upload that it doesn't complete
- Type hints and parameter descriptions for the runnerd tests
- The filter of a plan's errors is a method of RunnerdPool
- Check a runnerd pool's log group on CloudWatch Logs
- Malformed answers are no evidence for the log group's checks
- Check the log group's tags, grant and fact at plan
- The slot job checks its slot's contents and what it reaches
- Test_runnerd_mode's hosts boot Canonical's image and make their slots
- Log when a host's slot image step and command began and ended
- The pool's log group has the bootstrap output of its hosts
- A start that needed Puppet's second run says so, and why
- A slot's check fails by an exception, and believes no failed command
- Every page of the bucket's listing, and no bucket name in the log
- The live pool gets no ami_id, by its module's arguments
- A row that apt-cache prints before its error is reached, and refused
- The runnerd test's own judgement, where nothing had tried it

### Ci

- A job for the runnerd test to run in a slot
- The slot job holds its slot for 20 minutes
- Leave test_module out while modules/ is as on main
- Leave the 7.0.1 upgrade test to runs by hand
- Keep the offline tests of the upgrade rule
- Run the live kms pool on every PR

### Security

- Keep refused contents out of the plan's error

## [8.0.1] - 2026-12-22

### Bug Fixes

- Bound runner deregistration while jobs are active
- Use infrahouse-core 1.12 to refresh busy runners during teardown
- Retry runner removal on infrahouse-core 1.13 busy errors
- Allow only module_version tag value updates on mode-off upgrades

### Documentation

- The key-import runbook moves to infrahouse-core; the README links it (SEC-46 slice 4)
- The key policy section says create-key is the runbook's

### Miscellaneous Tasks

- Merge main to keep both upgrade and runner teardown tests in CI

### Refactor

- Separate runner polling from deletion retries

### Testing

- The fixture runs infrahouse-core's runbook scripts (SEC-46 slice 4)

### Build

- Make bootstrap upgrades the requirements to the newest each specifier allows

## [8.0.0] - 2026-12-12

### Bug Fixes

- A runnerd host's role is the module's own, with item 7's grants only (SEC-95)
- The registration hook's timeout one attribute a line, where test_lambdas reads it

### Documentation

- Runnerd mode, the facts its Puppet role reads, and examples/runnerd (SEC-95)
- Wrap the lines over 120 characters that this branch added

### Features

- Require hashicorp/aws 6.33 or later (SEC-95)
- Runnerd mode, a fixed group of Spot hosts with nested virtualization (SEC-95)

### Testing

- Prove a 7.0.1 pool upgraded with runnerd mode off changes nothing (SEC-95)
- Runnerd mode's refusals at plan and its integration test (SEC-95)
- Write the validation roots' module source with "/" on Windows too
- Each instance-type case fails on its own rule; boto3 that parses nested virtualization
- The mode-off proof applies both pools in one stack
- The runnerd tests' helpers are methods of classes
- Wait for the host's launch activity to succeed, past the warmup
- Runnerd mode's null Lambda outputs are absent from terraform output

### Ci

- Skip CKV_AWS_341 on the launch template, with the reason

## [7.0.1] - 2026-12-06

### Bug Fixes

- Package the Lambdas with lambda-monitored 2.2.2

### Documentation

- Name 7.0.1 in the upgrading note and drop stale lambda-monitored versions

### Testing

- Package the integration test's Lambdas for the default python3.12

## [7.0.0] - 2026-12-05

### Bug Fixes

- A failed phase-1 apply's runners are deregistered too
- Look up and sweep only the pool's runners, listed first
- The migration test reads the pool's id from the state, and one clean-up owns its destroy
- The migration clean-up takes the token secrets' prefix from the state too
- The migration clean-up deletes only <prefix>-* secrets
- Require infrahouse-core 1.5.1, whose SSM commands run under sh (SEC-46)
- The Lambda may describe ASG instances (SEC-46)
- Every failure abandons; a rejected CONTINUE too (SEC-46)
- The SSM delivery fits the hook's and the Lambda's deadlines (SEC-46)
- No SDK debug log carries the ciphertext (SEC-46)
- The registration Lambda's role loses ec2:CreateTags and DescribeTags (SEC-46)
- A token that isn't a non-empty string abandons (SEC-46)
- The delivery honours its deadlines, the instance's wait included (SEC-46)
- Lifecycle calls scoped to the event's token, on a bounded client (SEC-46)
- The instance's wait counts from the lifecycle event's time (SEC-46)
- CONTINUE when GitHub lists the runner after a failure (SEC-46)
- Keep time for the Lambda's own work in the budget (SEC-46)
- #123's registration checks look runners up among the pool's

### Documentation

- Isolate the integration tests' runners by pool
- The review of d6fb3df and its decisions
- SEC-46 slice 3, PR 4: the registration token over SSM
- The registration token goes over SSM; Upgrading note (SEC-46)
- Infrahouse-core 1.5.1 after the first integration run (SEC-46)
- The registration Lambda's DescribeAutoScalingInstances (SEC-46)
- The review of a082d95 and its decisions (SEC-46)
- The review of e5190c8 and the enforced time budget (SEC-46)
- Pools on InfraHouse's Puppet code need puppet-code 0.1.0-1build339 (SEC-46)
- Puppet-code#309 is the 600 s wait, released as 0.1.0-1build339 (SEC-46)
- The review of 03556d9 and round 4 (SEC-46)
- The review of da47186 and round 5 (SEC-46)
- The review of 22b8ddd and round 6 (SEC-46)

### Features

- Installation_id, the pool's runner label
- Deliver the registration token over SSM (SEC-46)

### Styling

- RegistrationHook's pylint exemptions

### Testing

- Touch only the pool's own runners; destroy a migration stack that fails early
- The migration test's failure path deregisters the old pool's runners
- Unit tests for the token delivery over SSM (SEC-46)
- Integration checks of the SSM delivery (SEC-46)

### Build

- Infrahouse-core >= 1.5.1 in all three Lambdas (SEC-46)
- Require infrahouse-core 1.10 (SEC-46)

### Security

- The instance role loses the registration-token secrets (SEC-46)
- No caller grant gives the instance role the token secrets (SEC-46)

## [6.1.1] - 2026-11-29

### Miscellaneous Tasks

- Update terraform registry.infrahouse.com/infrahouse/lambda-monitored/aws to v2.2.1

### Testing

- Run the module's tests as the test-only App infrahouse-actions-runner-test (SEC-46)

## [6.1.0] - 2026-11-27

### Bug Fixes

- Let the runner_deregistration error alarm fire: 30-minute periods, 2 of 2 ([#91](https://github.com/infrahouse/terraform-aws-actions-runner/issues/91))
- Alarm on any runner_registration error; its alarm is renamed from -errors-threshold to -errors-immediate ([#91](https://github.com/infrahouse/terraform-aws-actions-runner/issues/91))
- Plan when the credential is created in the same apply (SEC-46)
- Abandon the registration hook without a token, and read the PEM per token (SEC-46)

### Documentation

- Publish CHANGELOG.md on the docs site as the Changelog page ([#79](https://github.com/infrahouse/terraform-aws-actions-runner/issues/79))
- Move the README's 4.0.0, 3.1.0 and earlier upgrade notes to docs/upgrading.md ([#79](https://github.com/infrahouse/terraform-aws-actions-runner/issues/79))
- Add GitHub token and GitHub App examples ([#79](https://github.com/infrahouse/terraform-aws-actions-runner/issues/79))
- Give docs/index.md the README's features and quick start ([#79](https://github.com/infrahouse/terraform-aws-actions-runner/issues/79))
- Restructure the README to the module requirements ([#79](https://github.com/infrahouse/terraform-aws-actions-runner/issues/79))
- Pin the runner_deregistration migration guide to 3.1.1, the first published release with it ([#79](https://github.com/infrahouse/terraform-aws-actions-runner/issues/79))
- Explain each Lambda's error alarm and the registration alarm rename ([#91](https://github.com/infrahouse/terraform-aws-actions-runner/issues/91))
- Say which Lambda error alarms error_rate_threshold drives ([#91](https://github.com/infrahouse/terraform-aws-actions-runner/issues/91))
- Pin the module snippets in the Pages docs to 6.0.0 ([#79](https://github.com/infrahouse/terraform-aws-actions-runner/issues/79))
- Say scaled-in runners are terminated, not returned to the warm pool ([#79](https://github.com/infrahouse/terraform-aws-actions-runner/issues/79))
- Document the GitHub App key in KMS, with the import runbook and an example (SEC-46)

### Features

- Add the github_app_kms_key_arn input and check the GitHub credential inputs at plan (SEC-46)
- Sign the GitHub App JWT in KMS and ask for down-scoped tokens in the Lambdas (SEC-46)

### Styling

- Keep the runner_deregistration EventBridge rule under 120-character lines ([#91](https://github.com/infrahouse/terraform-aws-actions-runner/issues/91))

### Testing

- Validate every example against this checkout, with no AWS account ([#79](https://github.com/infrahouse/terraform-aws-actions-runner/issues/79))
- Add type hints to the examples tests ([#79](https://github.com/infrahouse/terraform-aws-actions-runner/issues/79))
- Check each Lambda's error alarm configuration after apply ([#91](https://github.com/infrahouse/terraform-aws-actions-runner/issues/91))
- Type-hint the alarm helpers' CloudWatch client and report the values a failed check got ([#91](https://github.com/infrahouse/terraform-aws-actions-runner/issues/91))
- Add the kms case, with a fresh KMS key imported by the README's commands (SEC-46)
- Delete a runner with the deregistration Lambda's down-scoped token in the kms case (SEC-46)
- Wait for record_metric's first runs before checking its metrics (SEC-46)

## [6.0.0] - 2026-11-22

### Bug Fixes

- Make the instance refresh wait for runners protected from scale-in ([#112](https://github.com/infrahouse/terraform-aws-actions-runner/issues/112)) ([#114](https://github.com/infrahouse/terraform-aws-actions-runner/issues/114))

### Documentation

- Add the 6.0.0 upgrade guide: delete role_name, the instance role is replaced ([#111](https://github.com/infrahouse/terraform-aws-actions-runner/issues/111))
- Describe the instance role as actions-runner-instance-<pool> ([#111](https://github.com/infrahouse/terraform-aws-actions-runner/issues/111))

### Features

- Remove role_name and replace the instance role with actions-runner-instance-<pool> ([#111](https://github.com/infrahouse/terraform-aws-actions-runner/issues/111))

### Testing

- Expect the instance role named from the pool and no role_name ([#111](https://github.com/infrahouse/terraform-aws-actions-runner/issues/111))

## [5.0.0] - 2026-11-20

### Documentation

- Describe the role name prefixes and how to upgrade to 5.0.0 ([#109](https://github.com/infrahouse/terraform-aws-actions-runner/issues/109))
- Say the upgrade rebuilds and re-uploads the Lambda packages ([#109](https://github.com/infrahouse/terraform-aws-actions-runner/issues/109))

### Features

- Python_version accepts only python3.12 and python3.13 (lambda-monitored 2.2.0)
- Replace the Lambda roles with ones named actions-runner-lambda-<pool>-<function>- ([#109](https://github.com/infrahouse/terraform-aws-actions-runner/issues/109))
- Replace the instance role with one named actions-runner-instance-<role_name> ([#109](https://github.com/infrahouse/terraform-aws-actions-runner/issues/109))
- Output the instance role name and the Lambda role prefix and ARN pattern ([#109](https://github.com/infrahouse/terraform-aws-actions-runner/issues/109))
- Roll the runners when the instance role is replaced ([#109](https://github.com/infrahouse/terraform-aws-actions-runner/issues/109))

### Testing

- Assert distinct Lambda and instance role name prefixes ([#109](https://github.com/infrahouse/terraform-aws-actions-runner/issues/109))
- Expect role_name = null to fail at plan ([#109](https://github.com/infrahouse/terraform-aws-actions-runner/issues/109))
- Cover the upgrade from 4.4.1 and check the runners roll ([#109](https://github.com/infrahouse/terraform-aws-actions-runner/issues/109))
- Skip the migration from 3.0.3, which can no longer bootstrap a runner ([#109](https://github.com/infrahouse/terraform-aws-actions-runner/issues/109))
- Run the migration test on AWS provider 6, which the module requires ([#109](https://github.com/infrahouse/terraform-aws-actions-runner/issues/109))
- Tie the Lambda roles' <pool> to the ASG name's random suffix ([#109](https://github.com/infrahouse/terraform-aws-actions-runner/issues/109))
- Check that this module, not lambda-monitored, rejects a bad python_version ([#109](https://github.com/infrahouse/terraform-aws-actions-runner/issues/109))

## [4.4.1] - 2026-09-08

### Bug Fixes

- Bump infrahouse/cloud-init/aws to 2.4.1

### Documentation

- Add plan for transparent git credentials on self-hosted runners

## [4.4.0] - 2026-08-13

### Miscellaneous Tasks

- Update terraform registry.infrahouse.com/infrahouse/instance-profile/aws to v2

## [4.3.0] - 2026-07-30

### Features

- Exclude runners from Inspector scans until they finish patching

## [4.2.0] - 2026-07-12

### Bug Fixes

- Complete deregistration hook on SSM cold-start race ([#96](https://github.com/infrahouse/terraform-aws-actions-runner/issues/96))

### Features

- Lower max_instance_lifetime_days floor from 7 to 1

## [4.1.1] - 2026-07-09

### Bug Fixes

- Pin cryptography floor in lambda deps (GHSA-537c-gmf6-5ccf)

## [4.1.0] - 2026-07-03

## [4.0.1] - 2026-06-03

### Features

- Bump lambda-monitored to 1.1.1 for vanta CRR exemption on zip buckets

## [4.0.0] - 2026-04-21

### Bug Fixes

- Encrypt alarm SNS topic with AWS-managed KMS key
- Tune alarm thresholds and gate at-max alarms for fixed-size pools

### Documentation

- Fix mkdocs sidebar and add examples page
- Pin example module versions exactly and wire into bumpversion

### Features

- Adopt lambda-monitored SNS pattern; always create alarm topic ([#93](https://github.com/infrahouse/terraform-aws-actions-runner/issues/93))
- Expand alarm coverage and add CloudWatch dashboard ([#93](https://github.com/infrahouse/terraform-aws-actions-runner/issues/93))

## [3.5.0] - 2026-04-19

### Bug Fixes

- Survive scale-in race in gha_prerun without failing jobs
- Address PR #92 review findings

### Documentation

- Add design plan for #81 fix to .claude/plans/

## [3.4.3] - 2026-04-13

### Bug Fixes

- Raise Lambda memory to 512 MB and hoist boto3 clients to module scope

## [3.4.2] - 2026-04-12

### Bug Fixes

- Bump infrahouse-core to ~= 1.0 to reduce Lambda memory pressure

## [3.4.1] - 2026-04-12

### Bug Fixes

- Warm_pool_max null when asg_max_size is unset

## [3.4.0] - 2026-04-12

### Bug Fixes

- Fail-closed bootstrap lifecycle hook via cloud-init wrapper
- Surface lambda name outputs in test fixture, drop aws-5 tests
- Black formatting and remove stale gitignore entry

### Documentation

- Record plan for lambda memory and fail-closed bootstrap work

### Features

- Monitor lambda memory utilization and raise memory to 256 MB

## [3.3.0] - 2026-03-19

### Bug Fixes

- Clamp warm pool min_size to not exceed max_group_prepared_capacity
- Add precondition to validate root volume size for warm pool hibernation
- Address review findings for warm pool and gzip_userdata changes
- Use keyword argument for ASGInstance(instance_id=...) calls

### Documentation

- Add comprehensive MkDocs documentation with GitHub Pages deployment
- Add comprehensive MkDocs documentation with GitHub Pages deployment
- Add comprehensive MkDocs documentation with GitHub Pages deployment
- Fix original docs index
- Update architecture using diagrams
- Improve architecture diagram readability
- Improve architecture diagram readability

### Features

- Add gzip_userdata variable to support compressed user data

### Miscellaneous Tasks

- Bump black to 26.3.1 and fix its findings

### Ci

- Add .checkov.yml configuration for Checkov security scanning

### Security

- Scope IAM policies for SSM SendCommand and ASG lifecycle actions

## [3.2.0] - 2026-01-10

### Bug Fixes

- Add event invoke config and improve variable definitions
- Remove duplicate event invoke config resources

### Documentation

- Improve module documentation and remove ISO 27001 references

### Features

- Migrate runner_registration to lambda-monitored module

## [3.1.1] - 2025-12-05

### Documentation

- Add migration plan for runner_deregistration to lambda-monitored
- Add migration guide and update plan for runner_deregistration

### Miscellaneous Tasks

- Add initial CHANGELOG.md
- Update CHANGELOG for 3.1.0
- Bump version to 3.1.0

### Refactor

- Migrate runner_deregistration to lambda-monitored module

### Build

- Add release automation tooling

## [3.1.0] - 2025-12-05

### Miscellaneous Tasks

- Add initial CHANGELOG.md

<!-- generated by git-cliff -->
