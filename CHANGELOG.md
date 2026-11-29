# Changelog

All notable changes to this project will be documented in this file.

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
