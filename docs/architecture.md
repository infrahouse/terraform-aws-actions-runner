# Architecture

This document explains how the InfraHouse GitHub Actions Runner module works.

## Overview

![Architecture](assets/architecture.png)

## Components

### Auto Scaling Group

The core of the module is an AWS Auto Scaling Group that manages EC2 instances:

- **Launch Template**: Defines instance configuration (AMI, instance type, security groups)
- **Scaling Policies**: Step scaling based on CloudWatch alarms
- **Lifecycle Hooks**: Ensure proper registration/deregistration with GitHub
- **Warm Pool**: Keeps hibernated instances ready for fast scaling

### Lambda Functions

Three Lambda functions manage the runner lifecycle:

#### 1. Registration Lambda (`runner_registration`)

Triggered by ASG lifecycle hook when an instance launches:

1. Gets a GitHub token: a classic token from Secrets Manager, or a GitHub App installation token, signed with the
   App's key through `kms:Sign` or with the key from Secrets Manager
2. If GitHub lists the instance's runner already (it came back from the warm pool), completes the lifecycle hook and
   stops there
3. Extends the hook's heartbeat, and asks the instance over SSM for a key: the instance makes one in a ramfs at
   `/run/gha-registration` and replies with its public key and its identity document signed by AWS. The request waits
   up to 180 seconds for the instance's SSM agent
4. Verifies the signature against AWS's certificate for the region, and that the document names the instance, the
   account and the region; extends the hook's heartbeat
5. Checks that the instance is still `Pending:Wait` or `Warmed:Pending:Wait` and that GitHub still doesn't list its
   runner
6. Generates a runner registration token, encrypts it to the instance's key (RSA-OAEP, SHA-256) and writes the
   ciphertext to the instance over SSM. The token is never in a secret, an SSM parameter or a log
7. Completes the lifecycle hook, with `ABANDON` if any step failed. Each call to Auto Scaling or GitHub gets at most
   10 seconds, and before step 6 the function checks that the delivery and completing the hook still fit before its
   own timeout and the hook's, and that the token lands within the instance's 600-second wait for it

#### 2. Deregistration Lambda (`runner_deregistration`)

Triggered by ASG lifecycle hook when an instance terminates:

1. Sends SSM command to gracefully stop the runner service
2. Deregisters the runner from GitHub
3. Deletes the instance's registration-token secret, if a module version before the SSM delivery left one
4. Completes the lifecycle hook

Also runs on a schedule to clean up orphaned runners.

#### 3. Record Metric Lambda (`record_metric`)

Runs on a schedule (default: every minute):

1. Queries GitHub API for current runner status
2. Counts idle runners
3. Publishes metric to CloudWatch
4. CloudWatch alarms trigger scaling based on this metric

### CloudWatch Alarms

Two alarms control scaling:

- **idle_runners_low**: Triggers scale-out when idle runners < target
- **idle_runners_high**: Triggers scale-in when idle runners > target

### Warm Pool

The warm pool keeps instances in a hibernated state:

- Instances are fully booted and configured
- When needed, they wake up in seconds (vs. minutes for cold start)
- Disabled automatically when using spot instances (AWS limitation)

## runnerd Mode

With `enable_runnerd = true` ([SEC-95](https://linear.app/infrahouse/issue/SEC-95)), each instance is a runnerd host:
[runnerd](https://github.com/infrahouse/runnerd) runs a VM for each of the host's runners, one job per VM, each
restored from its snapshot after the job, and registers each VM's just-in-time runner itself. You say in `runnerd`
what a runner is and how many there are, and the module works out the hosts from what EC2 reports of the instance
types. The module then creates:

- **A launch template** with `cpu_options.nested_virtualization = "enabled"`, `ami_id` or Canonical's newest Ubuntu
  image, IMDSv2 with hop limit 1, an encrypted gp3 root volume sized for the host's runners, and user data for
  Puppet's `runnerd_host` role.
- **A group of the hosts it worked out, all Spot**, through the mixed instances policy, from `instance_type` and
  `runnerd.extra_instance_types`, each with nested virtualization and room for a runner. A replacement launches
  before the host it replaces ends.
- **The slot image bucket**, through which the pool's hosts share the image their VMs are made from: one host builds
  it, the others download it. Its policy lets nobody replace an image that is there.
- **A log group for the hosts' logs**, which each host may write to. Puppet ships the logs in a later part of
  [SEC-94](https://linear.app/infrahouse/issue/SEC-94).
- **The launch hook `ready`**, with the default result `ABANDON`. It holds a new host in `Pending:Wait` until the
  host completes it, which it does once every slot's runner has listened for a job. A host whose runners don't listen
  in time is ended and replaced, and never takes the place of one that works.
- **The termination hook `drain`**, which a host holds by heartbeats while its slots finish their jobs, up to 48 hours.
- **The host's role**: `kms:Sign` on the GitHub App's key with RS256's algorithm, the lifecycle actions on its own
  group, the slot images and locks of its pool's bucket, writing to its pool's log group, SSM. Nothing else. A job
  can't reach it: the host's rules drop a slot's packets to the instance metadata, and its hop limit is 1.
- **record_metric**, which counts the pool's listening runners on GitHub for the no-listening-runner alarm, and the
  alarm on hosts in service.

It doesn't create the registration and deregistration Lambdas or a mode-off pool's three hooks, the warm pool, the
scaling on idle runners, a key pair or an inbound rule. [runnerd mode](runnerd.md) has the details, and the facts the
host's Puppet role reads.

```
1. The group launches a host on Spot from the launch template
         │
         ▼
2. cloud-init runs Puppet's runnerd_host role with the runnerd facts
         │
         ▼
3. runnerd restores the slots and registers a runner in each, with an
   installation token of the GitHub App, whose JWT the host signs in KMS
         │
         ▼
4. The bootstrap's last command waits until every slot's runner listens,
   then completes the ready hook: only now is the host in service. If
   they don't listen in time, it abandons the hook and the group
   replaces the host
         │
         ▼
5. A job runs in a slot's VM; after it, runnerd restores the slot and
   registers a new runner
         │
         ▼
6. At the maximum lifetime or in a refresh, a new host launches first
   and goes through steps 1 to 4; then the old one gets the drain hook,
   stops its idle runners, records heartbeats while busy slots finish,
   and completes the action
```

## Instance Lifecycle

### Launch Sequence

```
1. ASG decides to launch instance
         │
         ▼
2. Instance starts from launch template
         │
         ▼
3. registration lifecycle hook fires
         │
         ▼
4. Registration Lambda, over SSM:
   - Has the instance make a key in a ramfs, and verifies
     its identity document signed by AWS
   - Creates a runner registration token, encrypted to that key
   - Completes hook
         │
         ▼
5. Instance cloud-init runs:
   - Installs packages
   - Runs Puppet (if configured)
   - Decrypts the registration token in memory
   - Registers runner with GitHub, then deletes the key
     and the ciphertext and leaves a marker
   - Starts runner service
         │
         ▼
6. bootstrap lifecycle hook fires
         │
         ▼
7. Bootstrap wrapper signals the hook:
   - CONTINUE if every runcmd step (puppet, post_runcmd, ...) succeeded
   - ABANDON via ERR trap on the first failure — the ASG then terminates the
     instance instead of letting a broken runner join the fleet
         │
         ▼
8. Instance enters InService state
         │
         ▼
9. Runner picks up jobs from GitHub
```

### Termination Sequence

```
1. ASG decides to terminate instance
   (scale-in, max lifetime, health check)
         │
         ▼
2. deregistration lifecycle hook fires
         │
         ▼
3. Deregistration Lambda:
   - Sends SSM command: stop runner service
   - Waits for running job to complete
   - Deregisters runner from GitHub
   - Deletes a leftover registration-token secret, if any
   - Completes hook
         │
         ▼
4. Instance terminates
```

### Instance Refresh

A change to the launch template (a new AMI, new user data, a new instance role, a bigger root volume) gives it a new
version. `terraform apply` points the ASG at the new version and starts a rolling instance refresh
(`min_healthy_percentage = 100`), which replaces every runner through the launch and termination sequences above.
Terraform starts the refresh and returns; it doesn't wait for the refresh to finish.

A runner protects itself from scale-in for the length of every job: `gha_prerun.sh` turns the protection on when a
job starts, and `gha_postrun.sh` turns it off when the job ends. The refresh sets
`scale_in_protected_instances = "Wait"` for those runners:

- **`Wait`** (since 6.0.0): the refresh waits for the job to end and replaces the runner once the protection is lifted.
  This matters most when the change is applied by a CD job on the pool's own runner: that runner is protected when
  the refresh starts. While it waits, the refresh replaces runners that aren't protected but doesn't get to the warm
  pool. AWS waits up to one hour; if a runner is still protected after that, the refresh fails, and that runner and
  the warm pool stay on the old version until a refresh is started by hand (see
  [When the refresh fails](upgrading.md#when-the-refresh-fails)).
- **`Ignore`**, the AWS provider's default and what the module used up to 5.0.0, leaves protected runners out and
  replaces them only if their protection is lifted before the refresh ends. When the change is applied by a job on
  the pool's own runner and the refresh ends before the job, the refresh ends `Successful` with that runner still on
  the old version ([#112](https://github.com/infrahouse/terraform-aws-actions-runner/issues/112)).
- **`Refresh`** replaces protected runners right away, so it would terminate runners in the middle of long-running
  jobs.

## Scaling Behavior

### Scale Out (Add Runners)

1. `record_metric` Lambda publishes idle runner count
2. `idle_runners_low` alarm enters ALARM state
3. ASG scaling policy adds instances
4. If warm pool has instances: wake from hibernation (fast)
5. If warm pool empty: launch new instance (slower)

### Scale In (Remove Runners)

1. `record_metric` Lambda publishes idle runner count  
2. `idle_runners_high` alarm enters ALARM state
3. ASG scaling policy removes instances
4. Lifecycle hook ensures graceful deregistration
5. Instance terminates. It doesn't return to the warm pool: the module sets `reuse_on_scale_in = false`

## Security Model

### Instance Permissions

Runners have minimal IAM permissions:

- SSM for command execution
- Scale-in protection, health and lifecycle actions on the pool's own ASG
- No Secrets Manager access: any job on a runner can use the instance role, so the registration token reaches the
  instance over SSM, encrypted to a key only that instance holds, and never through the role. An explicit Deny on the
  pool's registration-token secrets holds even if `extra_instance_profile_permissions` or `extra_policies` grant them

### Lambda Permissions

Each Lambda has scoped permissions:

- Registration: SSM commands on the pool's instances, lifecycle actions, GitHub API, and Secrets Manager delete of
  leftover registration-token secrets
- Deregistration: SSM commands, Secrets Manager delete of leftover registration-token secrets, GitHub API
- Record Metric: GitHub API read, CloudWatch put metric

Each reads the GitHub credential from its secret, or, with `github_app_kms_key_arn`, may only call `kms:Sign` on the
key, with `RSASSA_PKCS1_V1_5_SHA_256`. As a GitHub App, each asks GitHub for an installation token with the
organization's self-hosted runners permission only: write for registration and deregistration, read for record_metric.

### IAM Role Naming

The module's roles have distinct, predictable name prefixes, so a policy can select one kind by name pattern
(for example `ArnLike` on `aws:PrincipalArn`) without the other:

| Role | Name |
|------|------|
| Instance role | `actions-runner-instance-<pool>` |
| Registration Lambda | `actions-runner-lambda-<pool>-reg-<suffix>` |
| Deregistration Lambda | `actions-runner-lambda-<pool>-dereg-<suffix>` |
| Record-metric Lambda | `actions-runner-lambda-<pool>-metric-<suffix>` |

- `<pool>` is the random 6-character suffix of the ASG name, the same in all four names, so a pool's roles read as
  a set, for example `actions-runner-instance-lam2UA` and `actions-runner-lambda-lam2UA-reg-…`. It stays the same
  for the life of the pool, including when the launch template is replaced, and differs between pools, so two pools
  in one account never collide and the module needs no role name from the caller.
- `<suffix>` is the 26-character suffix Terraform appends to a `name_prefix`.
- `actions-runner-lambda-*` matches every pool's Lambda roles and no instance role; the
  `lambda_role_arn_pattern` output matches this pool's Lambda roles only. The instance role carries `<pool>` too,
  so don't select the Lambdas by `<pool>` alone.

The instance profile keeps its own name, `actions-runner-<random suffix>`. The instance role name is passed to the
instances as the `instance_role_name` Puppet fact, so when an upgrade replaces the instance role, the runners roll
too: a running instance can keep the credentials of a role swapped out of its instance profile for up to an hour.

### Network

- Runners in private subnets with NAT gateway
- Lambdas in VPC with access to AWS services
- Security group allows only outbound traffic
