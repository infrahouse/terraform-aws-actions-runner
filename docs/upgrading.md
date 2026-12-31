# Upgrading

What each release that needs your attention changes, and what to do about it, newest first. The
[Changelog](changelog.md) lists every change from 3.1.0 on; [Earlier releases](#earlier-releases) covers the notes from
before it.

## Upgrading past 9.0.0 (alarm emails)

From 4.0.0 to 9.0.0, the emails of the pool's own alarms never arrived
([#135](https://github.com/infrahouse/terraform-aws-actions-runner/issues/135)). The module encrypted its alarms topic
with the AWS managed key for SNS, `alias/aws/sns`, which CloudWatch can't use, and nobody can change that key's policy.
So every publish failed, and nothing but the alarm's own history said so: the subscription could be confirmed, and the
alarm changed its state in the console. The next release gives the topic a KMS key of the module's own, which CloudWatch
may use, and the emails arrive.

- **Alarms it concerns:** all that go to the `alarm_topic_arn` topic, in both modes: the
  [EC2 and ASG alarms](monitoring.md#ec2-and-asg-alarms) and the
  [runnerd mode alarms](monitoring.md#runnerd-mode-alarms).
- **Not the Lambdas' alarms.** Each Lambda has a topic of its own, without this key.
- **An alarm that is in `ALARM` already** when you upgrade sends nothing for it: CloudWatch notifies when the state
  changes. Look at the alarms' states after the upgrade.

### What happens on `terraform apply`

| Resource | Change |
|----------|--------|
| `aws_kms_key.this` | Created: the topic's key, with yearly rotation |
| `aws_kms_alias.this` | Created: `alias/actions-runner-alarms-<pool>` |
| `aws_sns_topic.alarms` | Updated in place: `kms_master_key_id` |

The topic keeps its ARN, and its confirmed subscriptions stay: nobody has to confirm again. `<pool>` is the 6-character
suffix of the Auto Scaling group's name. From 9.0.0, and with runnerd mode off from 7.0.1 on, the plan has nothing else
but the group's `module_version` tag, which every release updates in place: it replaces and destroys nothing.
`tests/test_upgrade_mode_off.py` checks it from 7.0.1.

### What you need to change

Nothing in the module call. But check these before you apply:

- **The role that runs Terraform** needs these KMS permissions, on top of the ones it has for the topic:
  `kms:CreateKey`, `kms:PutKeyPolicy`, `kms:TagResource`, `kms:EnableKeyRotation`, `kms:DescribeKey`,
  `kms:GetKeyPolicy`, `kms:GetKeyRotationStatus`, `kms:ListResourceTags`, `kms:CreateAlias` and `kms:ListAliases`. To
  destroy the pool, or to go back to 9.0.0, it needs `kms:DeleteAlias` and `kms:ScheduleKeyDeletion` too.
- **A role of yours that publishes to the module's topic** needs `kms:GenerateDataKey*` and `kms:Decrypt` on the new
  key. With the old key, `sns:Publish` was enough. Without the two, its publishes fail after the upgrade with
  `KMSAccessDenied`. The key's ARN is the new output `alarm_topic_kms_key_arn`:
  [Who can publish to the topic](monitoring.md#who-can-publish-to-the-topic) has the policy.
- **A topic that you passed in `alarm_topic_arns` to get around this bug** keeps getting every alarm, as before. If its
  subscribers are in `alarm_emails` too, they now get each email twice. Keep it until the
  [check below](#check-that-the-emails-arrive) shows a new success for the module's own `alarm_topic_arn`: an email
  alone doesn't prove it, because your topic sends the same one. Then remove your topic from `alarm_topic_arns`, apply,
  and delete the topic if nothing else uses it. One that takes the alarms somewhere else, such as PagerDuty or Slack,
  stays.

### What it costs

Each pool has one key more, which costs [$1 a month](https://aws.amazon.com/kms/pricing/). The key rotates once a year,
and AWS adds $1 a month for each of the first two rotations, so from the third year on it is $3 a month. The requests
that the topic makes are far below KMS's free tier. A destroy schedules the key for deletion, 7 days later, and AWS
doesn't bill it for these.

### Check that the emails arrive

Nobody has had an alarm from this topic yet, so an address that never confirmed its subscription may have gone
unnoticed. It has `PendingConfirmation` in place of an ARN, or isn't in the list:

```bash
aws sns list-subscriptions-by-topic --topic-arn <alarm_topic_arn> \
  --query 'Subscriptions[].[Endpoint, SubscriptionArn]' --output text
```

Then set an alarm to `ALARM` by hand. **This fires every action of the alarm**, not the module's email alone: the
topics in `alarm_topic_arns` get it too, and can page somebody. CloudWatch acts only when the state changes, so set the
alarm to `OK` first, which notifies nobody:

```bash
aws cloudwatch set-alarm-state --alarm-name ASGLaunchStuck-<asg-name> --state-value OK \
  --state-reason "Before a test of the alarm emails"
aws cloudwatch set-alarm-state --alarm-name ASGLaunchStuck-<asg-name> --state-value ALARM \
  --state-reason "Test of the alarm emails"
```

CloudWatch takes the alarm back to its real state at the next evaluation. Now ask the alarm's history what became of
the notification to the module's topic, by the topic's whole ARN:

```bash
aws cloudwatch describe-alarm-history --alarm-name ASGLaunchStuck-<asg-name> --history-item-type Action \
  --query "AlarmHistoryItems[?contains(HistorySummary, '<alarm_topic_arn>')].[Timestamp, HistorySummary]" \
  --output text
```

Ask again until there is an entry from **after** you set the alarm to `ALARM`. That takes a second or two. An older
entry says nothing about the topic as it is now, and those from before the upgrade say `Failed to execute action`:
these are the emails that were lost.

- `Successfully executed action`: the topic took the notification, and sends it to every confirmed subscription.
- `Failed to execute action`: the email is lost. The reason is in the entry's data:

    ```bash
    aws cloudwatch describe-alarm-history --alarm-name ASGLaunchStuck-<asg-name> --history-item-type Action \
      --query "AlarmHistoryItems[?contains(HistorySummary, '<alarm_topic_arn>')] | [0].HistoryData" --output text
    ```

    Its `error` says where to look:

    - `CloudWatch Alarms does not have authorization to access the SNS topic encryption key`: the topic has another key
      than the output `alarm_topic_kms_key_arn` (`KmsMasterKeyId` in `aws sns get-topic-attributes`), or somebody
      changed that key's policy. `terraform plan` shows either, and an apply puts it right.
    - `<key ARN> is disabled`: somebody disabled the key. `aws kms enable-key --key-id <key ARN>` enables it, and so
      does an apply.
    - `<key ARN> is pending deletion`: somebody scheduled the key for deletion.
      `aws kms cancel-key-deletion --key-id <key ARN>` keeps it, but leaves it disabled: enable it too.

The topic goes on for up to five minutes after its key is disabled or scheduled for deletion, because SNS uses a data
key again for that long. So a success within five minutes of a change to the key proves nothing.

## Upgrading to 9.0.0 (runnerd pools)

9.0.0 changes runnerd mode ([SEC-95](https://linear.app/infrahouse/issue/SEC-95)): you say what a runner is and how
many there are, and the module works out the hosts. A host boots an ordinary Ubuntu image and makes its slots itself,
and the pool gets an S3 bucket through which its hosts share the image of their slots, and a CloudWatch log group for
its hosts' logs.

**It concerns pools with `enable_runnerd = true` only.** With the mode off, upgrading changes only the value of the
Auto Scaling group's `module_version` tag, from 7.0.1 as from 8.0.x. `tests/test_upgrade_mode_off.py` checks it. From
7.0.1, the AWS provider must be 6.33 or later first, whatever the mode: see
[Upgrading to 8.0.0](#upgrading-to-800-hashicorpaws-633-or-later).

### What you need to change

The `runnerd` input has new names, and the plan refuses the old ones, each with what to write instead. Terraform
would otherwise drop them without a word, and the pool would get the defaults.

| 8.0.x | 9.0.0 |
|---|---|
| `runnerd.hosts` | Remove it: the module works out the hosts |
| `runnerd.slots` | `runnerd.runners`, the pool's runners in all: 8.0.x's `hosts` × `slots` |
| `runnerd.slot_vcpus` | `runnerd.runner_vcpus` |
| `runnerd.slot_memory_gb` | `runnerd.runner_memory_gb` |
| | `runnerd.runner_disk_gb`, new: each runner's disk, 30 GB by default |
| `root_volume_size` | Remove it: the module works out a host's volume |
| `ami_id`, required | Remove it, unless you want an Ubuntu image of your own: see below |

```hcl
# 8.0.x
ami_id           = "ami-0123456789abcdef0" # with Multipass, runnerd and 3 slots built in
instance_type    = "m7i-flex.xlarge"
root_volume_size = 60
runnerd = {
  hosts                = 1
  slots                = 3
  slot_vcpus           = 2
  slot_memory_gb       = 4
  extra_instance_types = ["m7i.xlarge", "c7i.2xlarge"]
}

# 9.0.0
instance_type = "m7i-flex.xlarge"
runnerd = {
  runners              = 3
  runner_vcpus         = 2
  runner_memory_gb     = 4
  runner_disk_gb       = 30
  extra_instance_types = ["m7i.xlarge", "c7i.2xlarge"]
}
```

- **Check what the module works out** before you apply: the `runnerd_pool` output in the plan has the hosts, the
  runners of each and a host's root volume. For the pool above: 1 host, 3 runners, 125 GB.
  [The hosts the module works out](runnerd.md#the-hosts-the-module-works-out) has the arithmetic. A type that fits
  more runners than 8.0.x's `slots` gives fewer hosts than before, and one that fits fewer gives more.
- **Keep the old image, and the old values** of `ami_id`, `root_volume_size` and `runnerd`, until the new group's hosts
  are in service. [The way back](#the-way-back-to-80x) needs them.
- **Remove `ami_id`** from the module's inputs. In 8.0.x it named an image with Multipass, runnerd and the slots built
  in, which somebody had to make. Now a host boots Canonical's newest image for `ubuntu_codename` and makes its slots
  itself: there is no image to make. If `ami_id` still names the old image, its slots are used as they are, with their
  old size and contents, whatever `runner_disk_gb` and `runner_packages` say, and a host whose image has fewer of them
  than the pool's `runners_per_host` never gets ready.
- **Add an S3 gateway endpoint** to the hosts' VPC, if it has none: see
  [The slot image bucket](runnerd.md#the-slot-image-bucket).
- **If something names the alarm's ten minutes**, such as a runbook: `RunnerdHostsBelowSize` now waits twenty.

New inputs, all optional: `runnerd.runner_packages`, `runnerd.runner_apt_repositories` and
`runnerd.runner_prepull_images`, for [what a job finds in its VM](runnerd.md#what-a-job-finds-in-its-vm).

### What happens on `terraform apply`

- **A runnerd pool made with 8.0.x gets a new group.** A new host now goes into service once its runners listen,
  through a launch hook, `ready` ([the launch hook](runnerd.md#the-launch-hook)). In 8.0.x it counted as healthy 300
  seconds after it was in service, whatever it was doing. The hook, and `drain` with it, are the group's own
  `initial_lifecycle_hook`s, which hold its first host too, and AWS takes those only when it creates a group. So the
  plan shows that the Auto Scaling group must be replaced. Its name stays, so Terraform destroys the group first: its
  hosts end, and until the new group's first host is ready, the pool has no runner. That host builds the image of the
  slots first: [about 10 minutes](runnerd.md#the-times-of-a-start) with 3 runners per host. In 8.0.x, Terraform also
  deletes the hook `drain` before the group, so jobs that still run on those hosts are lost. Let them finish before you
  apply.
- **The bucket is created**, and its policy attached, before the launch template names it. Its lifecycle rules are
  created in the same apply, in no fixed order with the launch template.
- **The log group is created**, `/runnerd/<group>`, before the launch template names it. The new group's hosts ship
  their logs to it: see [The hosts' logs](runnerd.md#the-hosts-logs) for what is in them, and who can read them.
- **The host's role gets its grants on the bucket and on the log group.** Its policy is replaced: the new one is
  created and attached before the old one is detached and deleted, so the role always has one of them.
- **The root volume becomes what the module works out**, and the hosts' facts gain the slots' disk, the bucket, the
  contents and the log group. Both are in the launch template, which the new group's hosts boot.
- **`RunnerdHostsBelowSize` is updated in place**: twenty minutes, and only minutes with data count, so it no longer
  fires when a pool is created, up to
  [about 15 runners per host](runnerd.md#how-many-runners-the-times-allow).

### The way back to 8.0.x

The apply ends the old hosts before the first new one starts, and it doesn't wait for that one: it succeeds also when no
host gets ready. So look at the group, until it has its hosts in service:

```bash
aws autoscaling describe-auto-scaling-groups --auto-scaling-group-names <group> \
  --query 'AutoScalingGroups[].Instances[].[InstanceId, LifecycleState]' --output text
```

A first host is `InService` after [about 10 minutes](runnerd.md#the-times-of-a-start). If it isn't,
[When a host doesn't get ready](runnerd.md#when-a-host-doesnt-get-ready) says how to find the reason. Often it is an
input that you can correct. If you can't wait for that, go back:

1. **Save the new hosts' logs.** The way back deletes the log group with everything in it, also the reason why the start
   failed:

    ```bash
    aws logs filter-log-events --log-group-name /runnerd/<group> \
      --query 'events[].[logStreamName, message]' --output text > runnerd-logs.txt
    ```

    If it has nothing of a host, that host's log is [only on the host](runnerd.md#when-a-host-doesnt-get-ready).

2. **Put the module's old arguments back:** the old `version`, `ami_id`, `root_volume_size`, and `runnerd` with its old
   names. Remove what 8.0.x doesn't have: the outputs `runnerd_pool` and `runnerd_log_group`, where you use them. Then
   run `terraform init` and `terraform apply`.
3. **Give a host up that isn't in service.** Terraform replaces the group again, and a host in `Pending:Wait` holds the
   old one until the launch hook times out, 1800 seconds after the host's launch. Terraform waits 30 minutes for the
   group to go, and then fails. While it says `Still destroying...`, run:

    ```bash
    aws autoscaling complete-lifecycle-action --auto-scaling-group-name <group> --instance-id <instance> \
      --lifecycle-hook-name ready --lifecycle-action-result ABANDON
    ```

    The host then goes through its termination hook, `drain`. If its bootstrap failed before Puppet had set up the
    drain, nothing on it completes that hook, and it stays in `Terminating:Wait` for up to 1800 seconds more. Then run
    the command once more, with `--lifecycle-hook-name drain --lifecycle-action-result CONTINUE`.

What it costs:

- **No runner until a host of 8.0.x has booted.** When this was tried, with a pool of one host whose slot image couldn't
  be built, 3 runners listened again 8 minutes after the apply began. The failed host was given up by hand. If a host is
  in service, its jobs finish first, as [in a destroy](runnerd.md#the-termination-hook).
- **The slot image's bucket is deleted**, with the images in it, and the log group with the logs. The next upgrade
  creates both again.

Without the old image there is no way back: 8.0.x requires `ami_id`, and boots slots that are built into that image.

### New outputs

| Output | Value |
|--------|-------|
| `runnerd_pool` | `hosts`, `runners_per_host`, `runners` and `root_volume_size`. `null` with the mode off |
| `runnerd_log_group` | The log group for the hosts' logs, `/runnerd/<group>`. `null` with the mode off |

## Upgrading to 8.0.0 (hashicorp/aws 6.33 or later)

8.0.0 adds runnerd mode ([SEC-95](https://linear.app/infrahouse/issue/SEC-95)): `enable_runnerd = true` launches
runnerd hosts instead of one runner per instance. Its launch template sets `cpu_options.nested_virtualization`, which
the AWS provider has from 6.33.0, so the module now requires **`hashicorp/aws >= 6.33, < 7.0`** (7.0.1 allowed
`>= 5.31, < 7.0`). That is the breaking change, whether or not you use the mode.

### What you need to change

- **The AWS provider.** If your configuration pins `hashicorp/aws` below 6.33, raise the constraint, for example to
  `~> 6.33`, and run `terraform init -upgrade`. An AWS provider 5.x configuration can't use 8.0.0: upgrade the
  provider to 6.x first, following HashiCorp's
  [version 6 upgrade guide](https://registry.terraform.io/providers/hashicorp/aws/latest/docs/guides/version-6-upgrade).
- **With runnerd mode off** (the default), upgrading from 7.0.1 requires no other configuration changes.
  Terraform moves resources that gained `count` to index `[0]` and updates only the value of the Auto Scaling
  group's `module_version` tag in place. `tests/test_upgrade_mode_off.py` checks this for both warm and Spot pools.
- **To use runnerd mode,** see [runnerd mode](runnerd.md). It is new: no pool switches to it on upgrade.

## Upgrading past 7.0.0 (the host that applies needs the Lambdas' Python)

7.0.0 packaged the three Lambdas with terraform-aws-lambda-monitored 2.2.1, which installed their dependencies
with whatever `python3` ran `terraform apply`. When that was a newer Python than the Lambdas' runtime
(`python_version`, default `python3.12`), dependencies that only older Pythons need were left out. With Python 3.13,
`typing-extensions`, which PyGithub requires below 3.13, was missing, and all three Lambdas failed at import:
`No module named 'typing_extensions'` (terraform-aws-lambda-monitored#43). New runners then can't register.

7.0.1 uses lambda-monitored 2.2.2, which installs the dependencies with a Python of the Lambdas' version, or fails
the apply before it changes a Lambda.

- **The host that runs `terraform apply` needs a standard CPython of `python_version`, with pip,** as `python3` or
  `python3.12` (for the default) on `PATH`: `python3.12 -m pip --version` must work. A CI job that sets up a newer
  Python, for example `actions/setup-python` with 3.13, still works if `python3.12` is also on `PATH`; on Ubuntu 24.04
  that's the system Python with `python3-pip`. Other ways: `uv python install 3.12`, or `brew install python@3.12`.
- Without it, the apply fails at `null_resource.lambda_package`, with a message naming the `python3` and `python3.12`
  it found. The Lambdas aren't changed; resources that don't depend on them may already be, as in any failed apply.
- Every Lambda is repackaged on the next apply. If 7.0.0 was applied from a newer Python, this apply fixes the
  broken Lambdas.

## Upgrading past 6.1.1 (registration token over SSM)

Up to 6.1.1, the registration Lambda put each new runner's registration token in a Secrets Manager secret,
`<registration_token_secret_prefix>-<instance id>`, and the instance role could read and delete every secret with that
prefix. Any job on a runner can use the instance role, and a pending token registers a runner in the organization for
an hour, so any job could register a rogue runner. The next release delivers the token over SSM instead, and the
instance role loses both grants
([SEC-46](https://linear.app/infrahouse/issue/SEC-46/runner-pools-sign-the-github-app-jwt-in-kms-and-keep-jobs-off-the)).

**If your pool runs its own Puppet code** (`puppet_root_directory`, `puppet_module_path` or `puppet_manifest`),
that code must implement the delivery below **before you upgrade**. Otherwise new runners stop registering: they get
no secret, and their role can't read one. There is no input that keeps the old way.

### What changes

- The registration Lambda creates no secret. For a new instance it runs two `AWS-RunShellScript` commands, as root:
  1. **The key request.** Under the lock `/run/gha-registration.lock`, it mounts a `ramfs` at
     `/run/gha-registration` (ramfs pages are never swapped), makes an RSA key there, `key.pem`, mode 0600, and
     prints the public key with the instance identity document and AWS's signature of it, from IMDSv2.
  2. **The delivery.** The Lambda checks the signature against AWS's certificate for the region, that the document
     names the instance, the account and the region, that the instance is still `Pending:Wait` or
     `Warmed:Pending:Wait`, and that GitHub doesn't list its runner yet. Only then does it mint the token, encrypt it
     to that key with RSA-OAEP (SHA-256, MGF1 SHA-256) and write the ciphertext to `/run/gha-registration/token.enc`,
     under the same lock.

  Both commands refuse to run when the marker `/run/gha-registration/registered` exists, or when the directory isn't
  a ramfs. Command history and the SSM agent's files hold only the public key and the ciphertext.
- The instances get the Puppet fact `registration_token_delivery = "ssm"`, and no longer get
  `registration_token_secret_prefix`.
- The instance role loses `secretsmanager:GetSecretValue` and `secretsmanager:DeleteSecret`, and gets an explicit
  Deny of every Secrets Manager action on `<registration_token_secret_prefix>-*`: a grant in
  `extra_instance_profile_permissions` or `extra_policies` can't give them back.
- The registration Lambda's role loses `secretsmanager:CreateSecret` and `PutSecretValue`, and the unused
  `ec2:CreateTags` and `ec2:DescribeTags`. It gains `autoscaling:DescribeAutoScalingInstances`, to read the instance's
  lifecycle state again before the delivery.
- An instance that comes back from the warm pool is registered already: it gets nothing, as before.
- No input or output is removed. The `registration_token_secret_prefix` output is deprecated: the Lambdas still delete
  secrets with that prefix that an earlier version left, and it goes in a major release.
- `allowed_drain_time` is the registration Lambda's timeout. The Lambda keeps 255 seconds for the delivery and waits
  the rest, up to 180 seconds, for a new instance's SSM agent, so keep it at 430 or more, a wait of 175 seconds (the
  default is 900). Each call the Lambda makes to Auto Scaling or GitHub gets at most 10 seconds. Past that, or when the
  delivery and completing the lifecycle hook can no longer finish in time, it abandons the instance.

### What the instance does

On `registration_token_delivery = "ssm"`, InfraHouse's `puppet-code` runs
`ih-github runner register --registration-token-delivery ssm --runner-user github-runner …` as root, from its
`profile::github_runner::register`. Your Puppet code must do the same, in this order:

1. Wait for `/run/gha-registration/token.enc` for at least 600 seconds, without the lock, which the Lambda's commands
   need. Puppet may start waiting before the Lambda has asked the instance for its key, and the Lambda delivers
   within 600 seconds of the launch hook firing (the time on its lifecycle event), or abandons the instance. Then
   take the lock `/run/gha-registration.lock` and hold it for the rest.
2. Check that `/run/gha-registration` is a ramfs, and decrypt the token in memory with `key.pem`: RSA-OAEP,
   SHA-256, MGF1 SHA-256.
3. Run `config.sh` as the runner's user with the token in the environment variable `ACTIONS_RUNNER_INPUT_TOKEN`, never
   in argv, and never log it.
4. Delete `key.pem` and `token.enc` whatever happens, a timeout included, and create the marker `registered` only
   after a successful registration.

All of it has to fit in the bootstrap lifecycle hook's 1200 seconds. The simplest way is to call the same command:

- `ih-github runner register --registration-token-delivery ssm` from
  [infrahouse-toolkit](https://github.com/infrahouse/infrahouse-toolkit) 2.70.0 or later, as root, with
  `--runner-user <user>` and `--registration-token-wait 600`;
- or, in Python, `RegistrationTokenReceiver` from
  [infrahouse-core](https://github.com/infrahouse/infrahouse-core)'s `infrahouse_core.registration_token_delivery`
  (1.5.0 or later), with `wait_seconds=600` and the registration inside its `registration_token()` context manager;
- InfraHouse's [puppet-code](https://github.com/infrahouse/puppet-code), `profile::github_runner::register`, shows
  both paths, chosen by the fact.

Keep the secret path while you run pools on 6.1.1 or earlier: those set only `registration_token_secret_prefix`.

### What happens on `terraform apply`

- The instance role's and the registration Lambda's policies are updated in place, and the Lambdas are redeployed.
- The facts change, so the launch template gets a new version and the ASG starts an instance refresh: new runners
  take the SSM path, then the old ones are terminated. The warm pool is replaced too.
- A runner that launches from the old launch template while the apply runs looks for a secret that is no longer
  created, and its role can't read one: it is abandoned and replaced. That happens once.
- The deregistration Lambda deletes the leftover secret of each runner the refresh terminates.

### What you need to change

Nothing in the module call. Pools on InfraHouse's Puppet code need `puppet-code` 0.1.0-1build339 or later and
infrahouse-toolkit 2.70.0 or later, which the instances install from InfraHouse's APT repository at boot.
`puppet-code` 0.1.0-1build338 takes the SSM path too, but waits only 300 seconds for the token.

After the refresh, check that no registration-token secret is left, with `<prefix>` the module's
`registration_token_secret_prefix` output:

```bash
aws secretsmanager list-secrets --filters Key=name,Values=<prefix> --query 'SecretList[].Name'
```

## Upgrading past 6.0.0 (Lambda error alarms)

The registration and deregistration Lambdas' error alarms could never fire: they needed two breaching one-minute
datapoints in a row, and neither function runs every minute
([#91](https://github.com/infrahouse/terraform-aws-actions-runner/issues/91)). The next release fixes both. See
[Monitoring → Error alarms](monitoring.md#error-alarms) for how each alarm works now.

### What happens on `terraform apply`

| Alarm | Change |
|-------|--------|
| `<asg-name>_deregistration-errors-threshold` | Updated in place: 30-minute periods, 2 of 2 |
| `<asg-name>_registration-errors-threshold` | Destroyed |
| `<asg-name>_registration-errors-immediate` | Created: fires on any failed registration |

Nothing else changes.

### What you need to change

Nothing in the module call. `error_rate_threshold` stays, and the deregistration and record_metric alarms use it as
before; the registration alarm no longer does.

If anything refers to the registration alarm by name, such as a dashboard, a composite alarm or a runbook, point it at
`<asg-name>_registration-errors-immediate`.

## Upgrading to 6.0.0 (instance role named from the pool)

6.0.0 names the instance role from the pool, the way the Lambda roles are named, and removes the `role_name` input
([#111](https://github.com/infrahouse/terraform-aws-actions-runner/issues/111)). Its instance refresh also waits for
runners that are protected from scale-in instead of skipping them
([#112](https://github.com/infrahouse/terraform-aws-actions-runner/issues/112)).

### What changes

| Role | 5.0.0 name | 6.0.0 name |
|------|------------|------------|
| Instance role | `actions-runner-instance-<role_name>` | `actions-runner-instance-<pool>` |
| Lambda roles | `actions-runner-lambda-<pool>-<function>-<suffix>` | No change |

- `<pool>` is the 6-character random suffix at the end of the ASG name (the `autoscaling_group_name` output), the
  value the Lambda role names have carried since 5.0.0. An existing pool keeps its `<pool>`, so after the upgrade its
  roles read as a set: `actions-runner-instance-lam2UA`, `actions-runner-lambda-lam2UA-reg-…`,
  `actions-runner-lambda-lam2UA-dereg-…` and `actions-runner-lambda-lam2UA-metric-…`.
- The name is unique per pool and stays the same for the life of the pool, so pools in one account no longer need
  different `role_name` values, and a name such as `actions-runner-instance-actions-runner-noble` goes away.
- The instance profile keeps its name and ARN.

### What happens on `terraform apply`

- **The instance role is replaced, and the instance profile's role changes.** Terraform removes the old role from the
  profile and deletes it, then creates `actions-runner-instance-<pool>` and adds it to the profile.
- **The runners roll, as in 5.0.0.** The instance role name is passed to the instances as a Puppet fact, so the launch
  template gets a new version and the ASG starts an instance refresh: new runners launch with the new role, then the
  old ones are terminated.
- **The instance refresh waits for protected runners.** The ASG's `instance_refresh` preferences are updated in
  place, `scale_in_protected_instances` from `Ignore` to `Wait`, and the refresh this apply starts already runs with
  `Wait`: see [The instance refresh waits for protected runners](#the-instance-refresh-waits-for-protected-runners).
- From 5.0.0, nothing else is replaced: the Lambda roles, functions and packages don't change.

Runners launched before the upgrade keep credentials of the deleted role until they are replaced. On those runners,
AWS calls fail: jobs that use the instance role during the upgrade can fail, and an old runner can stay in
`Terminating:Wait` for up to the termination hook's 30-minute heartbeat timeout, because it can't complete its own
lifecycle hook. Upgrade when the pool is idle, or be ready to re-run jobs that were running at the time. If a job on
the pool's own runner applies the upgrade, that runner stays protected from scale-in after the job, and the refresh
fails after an hour: see
[When the pool's own runner applies the upgrade](#when-the-pools-own-runner-applies-the-upgrade).

### The instance refresh waits for protected runners

A runner protects itself from scale-in for the length of every job: `gha_prerun.sh` turns the protection on when a
job starts, and `gha_postrun.sh` turns it off when the job ends. Up to 5.0.0 the instance refresh ran with
`ScaleInProtectedInstances` set to `Ignore`, the AWS provider's default. With `Ignore` the refresh leaves a protected
runner out, and replaces it only if the protection is lifted before the refresh ends. When the job that applies an
upgrade runs on the pool's own runner, as it does in a pool that runs its own infrastructure's CD, that runner is
protected from the moment the refresh starts until the job ends. If the refresh ended first (one with nothing else to
replace ends in the second it starts), it ended `Successful` with the runner still on the old launch template version.
Upgrades that were meant to roll the runners, 5.0.0 included, didn't. Before you upgrade a pool that was upgraded to
5.0.0 this way, see [If the pool's own runner applied the upgrade](#if-the-pools-own-runner-applied-the-upgrade).

From 6.0.0 the refresh runs with `ScaleInProtectedInstances` set to `Wait`:

- A runner that is running a job is replaced after the job ends, once `gha_postrun.sh` lifts the protection. The CD
  job that applied the change can finish on it.
- AWS waits up to one hour for the protection to be lifted. If a runner is still protected after that, the refresh
  fails, and the runners it hasn't replaced stay on the old launch template version.
- A runner stays protected for more than an hour when its job runs longer than an hour, and after an upgrade that
  replaces the instance role, as 6.0.0 does: see
  [When the pool's own runner applies the upgrade](#when-the-pools-own-runner-applies-the-upgrade).
- A `terraform apply` that starts a new refresh while one is still waiting cancels the waiting refresh and starts the
  new one.

`Refresh`, which replaces protected runners right away, isn't used: it would terminate runners in the middle of
long-running jobs.

#### When the refresh fails

`terraform apply` starts the refresh and returns, so it doesn't report a refresh that fails later: it ends with
`Apply complete!` and exit code 0. A `terraform plan` after the refresh failed shows `No changes`, because the ASG
already points at the new launch template version. None of the module's CloudWatch alarms watches the refresh, and
the pool keeps working on the old runners. The failure shows only in the refresh itself
(`aws autoscaling describe-instance-refreshes --auto-scaling-group-name <asg>`):

- While the refresh waits, its `Status` is `InProgress`, and its `StatusReason` names the protected runner:

  > Waiting for remaining instances to be available. For example: i-0348eed3561f5338d is protected. Remove instance
  > scale-in protection to continue.

- In the meantime it replaces runners in service that aren't protected, but it doesn't get to the warm pool. In a
  test for #112, where the pool's one runner was protected, it replaced nothing for the whole hour, and no scaling
  activity was recorded.
- About an hour after it started (63 minutes in a test for #112), its `Status` becomes `Failed`:

  > Refresh could not be completed because one or more replacements were not successful. For example:
  > i-0348eed3561f5338d is protected.

The protected runner and the warm pool then stay on the old launch template version. Once no job is running, lift the
protection and start the refresh by hand, as described in
[If the pool's own runner applied the upgrade](#if-the-pools-own-runner-applied-the-upgrade). A later
`terraform apply` that changes the launch template also starts a new refresh.

#### When the pool's own runner applies the upgrade

6.0.0 replaces the instance role. When the apply runs as a job on one of the pool's runners, that runner's
credentials stop working during the apply, `gha_postrun.sh` can't lift the protection (`InvalidClientTokenId`), and
the runner stays protected after its job ends. The refresh waits for it for an hour and then fails, and the runner
stays on the old launch template version. Replace it by hand once no job is running, as described in
[If the pool's own runner applied the upgrade](#if-the-pools-own-runner-applied-the-upgrade): lift the protection,
then start the refresh. The same holds for any later upgrade that replaces the instance role. To avoid it, apply such
an upgrade from a runner outside the pool.

### What you need to change

#### Delete `role_name`

Delete `role_name` from your module block. 6.0.0 has no such input, so a module block that still sets it fails at
plan:

```text
Error: Unsupported argument

An argument named "role_name" is not expected here.
```

Nothing replaces it: the module names the role. To refer to the instance role elsewhere, use the `runner_role_name`
and `runner_role_arn` outputs, which now describe `actions-runner-instance-<pool>`.

#### Policies that name the instance role

- A policy that names the instance role by ARN or by name must be updated. A policy that names a role ARN as a
  `Principal` is bound to that role's unique ID, so reference the `runner_role_arn` output and Terraform updates the
  policy after the new role exists.
- `arn:aws:iam::<account>:role/actions-runner-instance-*` still matches every pool's instance role.
- If the identity that runs Terraform may only create roles with certain names, `actions-runner-instance-*` covers the
  new name; a narrower pattern built from your `role_name` doesn't.
- The instance role now carries `<pool>` too, so a pattern built from `<pool>` alone also matches it. In resource
  policies that grant something to the runner's Lambdas by name pattern, match `actions-runner-lambda-*` (or the
  pool's `lambda_role_arn_pattern` output), which no instance role can match.

### Upgrading from 4.x

A pool on 4.x can upgrade straight to 6.0.0, in one `terraform apply`. Everything in
[Upgrading to 5.0.0](#upgrading-to-500-iam-role-name-prefixes) applies: the Lambda roles are replaced, the Lambda
packages are rebuilt, policies that match the old role names must be updated, and `python_version` must be
`python3.12` or `python3.13`. The exception is its `role_name` part: delete `role_name` instead. The instance role
becomes `actions-runner-instance-<pool>`, and the runners roll once, with a refresh that waits for protected runners.

## Upgrading to 5.0.0 (IAM role name prefixes)

5.0.0 gives the module's IAM roles distinct, predictable name prefixes
([#109](https://github.com/infrahouse/terraform-aws-actions-runner/issues/109)), so a policy can select the
Lambda roles by name pattern without also selecting the runner instances. It also moves the Lambda functions to
terraform-aws-lambda-monitored 2.2.0.

### What changes

| Role | 5.0.0 name |
|------|------------|
| Instance role | `actions-runner-instance-<role_name>`, by default `actions-runner-instance-actions-runner` |
| Registration Lambda role | `actions-runner-lambda-<pool>-reg-<suffix>` |
| Deregistration Lambda role | `actions-runner-lambda-<pool>-dereg-<suffix>` |
| Record-metric Lambda role | `actions-runner-lambda-<pool>-metric-<suffix>` |

- In 4.x the instance role was named `<role_name>` (default `actions-runner`), and each Lambda role was named from
  the first 37 characters of the function name, which starts with the ASG name. The ASG name embeds the launch
  template's timestamped name, so the three Lambda roles of a pool looked alike, started with `actions-runner-` like
  the instance role, and changed whenever the launch template was replaced.
- `<pool>` is the 6-character random suffix at the end of the ASG name (the `autoscaling_group_name` output). It
  stays the same for the life of the pool, including when the launch template is replaced, and differs between pools.
- `<suffix>` is the 26-character suffix Terraform appends to a `name_prefix`.
- No instance role can match `actions-runner-lambda-*`, and no Lambda role can match `actions-runner-instance-*`.

### What happens on `terraform apply`

- **The three Lambda execution roles are replaced.** Each Lambda function is updated in place to use its new role.
  Function names, log groups and alarms don't change.
- **The Lambda packages are rebuilt and re-uploaded.** terraform-aws-lambda-monitored puts its own version into each
  package's hash, so moving from 1.1.1 to 2.2.0 rebuilds the three deployment packages (resolving their dependencies
  again) and uploads them under new S3 keys. The same in-place update that gives each function its new role also
  deploys this new code.
- **The instance role is replaced, and the instance profile's role changes.** The instance profile keeps its name
  and ARN. Terraform removes the old role from the profile and deletes it, then creates the new role and adds it to
  the profile.
- **The runners roll.** The instance role name is passed to the instances as a Puppet fact, so the launch template
  gets a new version and the ASG starts an instance refresh: new runners launch with the new role, then the old ones
  are terminated.

The old instance role is deleted before the new one is in the profile, and runners launched before the upgrade keep
credentials of the deleted role until they are replaced (AWS can take up to an hour to hand a running instance the
credentials of a role swapped into its profile). On those runners, AWS calls fail: jobs that use the instance
role during the upgrade can fail, and an old runner can't complete its own termination lifecycle hook, so it can stay
in `Terminating:Wait` until the hook's heartbeat timeout (30 minutes) before it is terminated. Upgrade when the pool
is idle, or be ready to re-run jobs that were running at the time.

### If the pool's own runner applied the upgrade

5.0.0's instance refresh leaves out a runner that is protected from scale-in until the refresh ends, and a runner is
protected for the length of every job ([#112](https://github.com/infrahouse/terraform-aws-actions-runner/issues/112),
fixed in 6.0.0). If the upgrade to 5.0.0 was applied by a job on the pool's own runner and the refresh ended before
the job, the refresh skipped that runner and still ended `Successful`, so the runner can still be on the old launch
template version. Its `gha_postrun.sh` ran with the deleted role's credentials and couldn't lift the protection, so
the runner can also still be protected, with no job running on it. The upgrade to 6.0.0 rolls the runners again, but
its refresh waits for a runner that is still protected and fails after an hour, so lift such a protection (step 2
below) before you upgrade.

To check, compare each instance's launch template version with the ASG's. `<asg>` is the module's
`autoscaling_group_name` output:

```bash
aws autoscaling describe-auto-scaling-groups --auto-scaling-group-names <asg> \
  --query 'AutoScalingGroups[0].{LaunchTemplateVersion: LaunchTemplate.Version
      || MixedInstancesPolicy.LaunchTemplate.LaunchTemplateSpecification.Version,
    Instances: Instances[].[InstanceId, LaunchTemplate.Version, LifecycleState, ProtectedFromScaleIn]}'
```

An instance whose version is lower than `LaunchTemplateVersion` wasn't replaced. For a pool that sets
`on_demand_base_capacity`, `LaunchTemplateVersion` comes from the ASG's mixed instances policy. Then look at the most
recent refresh:

```bash
aws autoscaling describe-instance-refreshes --auto-scaling-group-name <asg> --max-records 1 \
  --query 'InstanceRefreshes[0].{Status: Status, StatusReason: StatusReason, StartTime: StartTime,
    EndTime: EndTime, ScaleInProtectedInstances: Preferences.ScaleInProtectedInstances}'
```

A refresh that skipped a protected runner shows `Status` `Successful` and `ScaleInProtectedInstances` `Ignore`, and,
when it had nothing else to replace, the same `StartTime` and `EndTime`. A refresh that waited an hour for a
protected runner and gave up shows `Status` `Failed` and `ScaleInProtectedInstances` `Wait`.

To replace such runners by hand:

1. Wait until no job is running on the pool. Each runner has an `instance_id:<instance id>` label, and `busy` is
   `true` while it runs a job:

    ```bash
    gh api --paginate orgs/<org>/actions/runners \
      --jq '.runners[] | {name, status, busy, instance: ([.labels[].name | select(startswith("instance_id:"))][0])}'
    ```

2. A runner that is still protected while it runs no job holds a protection that `gha_postrun.sh` failed to lift.
   Lift it:

    ```bash
    aws autoscaling set-instance-protection --auto-scaling-group-name <asg> \
      --instance-ids <instance id> --no-protected-from-scale-in
    ```

3. Start the refresh with the module's preferences:

    ```bash
    aws autoscaling start-instance-refresh --auto-scaling-group-name <asg> --strategy Rolling \
      --preferences '{"MinHealthyPercentage": 100, "MaxHealthyPercentage": 100, "InstanceWarmup": 0,
        "SkipMatching": false, "AutoRollback": false, "ScaleInProtectedInstances": "Wait",
        "StandbyInstances": "Ignore"}'
    ```

    These are the preferences the module's own refresh runs with from 6.0.0. With `ScaleInProtectedInstances` set to
    `Wait`, a runner that starts a job before the refresh reaches it is replaced after the job instead of being
    skipped. `SkipMatching` set to `false` replaces every runner, including those already on the ASG's version.

4. Follow the refresh with `describe-instance-refreshes` until its `Status` is `Successful`, then check the versions
   again.

### What you need to change

#### Policies that match the old role names

Any policy that names the old roles, by ARN or by pattern, must be updated: resource-based policies (S3 buckets,
KMS keys, Secrets Manager secrets, ECR repositories, SQS queues), role trust policies, permission boundaries, SCPs,
and conditions on `aws:PrincipalArn`. Point them at the new roles:

- One pool's runner instances: use the `runner_role_arn` output, which now ends in
  `role/actions-runner-instance-<role_name>`.
- Every pool's runner instances, by pattern: `arn:aws:iam::<account>:role/actions-runner-instance-*`.
- One pool's Lambda functions: use the `lambda_role_arn_pattern` output,
  `arn:aws:iam::<account>:role/actions-runner-lambda-<pool>-*`. The 4.x Lambda role names changed with every launch
  template replacement, so a policy could only name them by a pattern that also matched the instance role.
- Every pool's Lambda functions: `arn:aws:iam::<account>:role/actions-runner-lambda-*`.

Also:

- A pattern such as `actions-runner*` still matches both kinds of role. Narrow it to `actions-runner-instance-*` or
  `actions-runner-lambda-*`, whichever you meant.
- A policy that names a role ARN as a `Principal` is bound to that role's unique ID. A role deleted and recreated
  under the same name would not match it either, so update such policies after the upgrade and re-apply them.
  Reference the module's outputs and Terraform does this in the right order.
- If the identity that runs Terraform may only create roles with certain names, allow `actions-runner-instance-*`
  and `actions-runner-lambda-*`.

For example, to let only this pool's Lambda functions read a secret:

```hcl
data "aws_caller_identity" "current" {}

data "aws_iam_policy_document" "runner_lambdas_only" {
  statement {
    actions   = ["secretsmanager:GetSecretValue"]
    resources = ["*"]
    principals {
      type        = "AWS"
      identifiers = ["arn:aws:iam::${data.aws_caller_identity.current.account_id}:root"]
    }
    condition {
      test     = "ArnLike"
      variable = "aws:PrincipalArn"
      values   = [module.actions-runner.lambda_role_arn_pattern]
    }
  }
}
```

#### `role_name`

6.0.0 removes `role_name`. If you upgrade from 4.x straight to 6.0.0, skip this part and delete the argument instead
(see [Upgrading to 6.0.0](#upgrading-to-600-instance-role-named-from-the-pool)).

- The module now adds `actions-runner-instance-` in front of `role_name`. Keep the value you had; don't add the
  prefix yourself.
- `role_name` must be 1 to 40 characters from letters, digits and `+=,.@_-`, so that the full name fits IAM's
  64-character limit. Longer values, other characters and `null` now fail at plan. `null` used to give a role named
  after the instance profile; set a string instead.
- Role names are unique per account. If you run several pools in one account, give each its own `role_name`.

#### `python_version`

terraform-aws-lambda-monitored 2.x packages manylinux_2_28 wheels, which only the Amazon Linux 2023 runtimes can load.
`python_version` must be `python3.12` (the default) or `python3.13`. If you set `python3.9`, `python3.10` or
`python3.11`, change it; the functions are updated in place to the new runtime.

### New outputs

| Output | Value |
|--------|-------|
| `runner_role_name` | `actions-runner-instance-<role_name>`; `runner_role_arn` is still the instance role's ARN |
| `lambda_role_name_prefix` | `actions-runner-lambda-<pool>-` |
| `lambda_role_arn_pattern` | `arn:<partition>:iam::<account>:role/actions-runner-lambda-<pool>-*` |

## Upgrading to 4.0.0 (unified alarm topic)

4.0.0 unifies the alarm notification channel
([#93](https://github.com/infrahouse/terraform-aws-actions-runner/issues/93)). It renames `sns_topic_alarm_arn`
(singular, optional) to `alarm_topic_arns` (list, optional). The module also starts creating its own SNS topic
unconditionally and subscribing `alarm_emails` to it.

### What changes

- The module now **always** creates its own SNS topic for alarms and subscribes every address in `alarm_emails`.
  Previously, EC2 CPU alarms were silently disabled when callers set only `alarm_emails` and not the (optional,
  defaulted-null) `sns_topic_alarm_arn`, resulting in EC2 instances reported as unmonitored.
- **Breaking:** `sns_topic_alarm_arn` (singular, optional) is replaced by `alarm_topic_arns` (list, default `[]`).
  Callers upgrading who previously set `sns_topic_alarm_arn = "<arn>"` should rename to
  `alarm_topic_arns = ["<arn>"]`. After the rename, the module creates its own topic **and** fans out to the provided
  ARNs — strictly more coverage.
- Every alarm in the module (CPU and all future alarms) now fires to the module-owned topic plus any ARNs in
  `alarm_topic_arns`.
- New output `alarm_topic_arn` exposes the module-owned topic for additional subscriptions.

### Who needs to change anything

Only callers who previously set `sns_topic_alarm_arn`. If you only set `alarm_emails`, no caller-side change is
needed — the upgrade is purely additive (you stop being silently unmonitored).

### Rename

```hcl
# Before
module "actions-runner" {
  # ...
  sns_topic_alarm_arn = "arn:aws:sns:us-east-1:123456789012:shared-alarms"
}

# After
module "actions-runner" {
  # ...
  alarm_topic_arns = ["arn:aws:sns:us-east-1:123456789012:shared-alarms"]
}
```

After the rename, alarms fire to **both** the module-owned topic (driven by `alarm_emails`) and every ARN in
`alarm_topic_arns`.

## Upgrading to 3.1.1 (runner_deregistration migration)

The 3.1.1 release migrates the `runner_deregistration` lambda to use `terraform-aws-lambda-monitored` (v1.0.4) for
improved monitoring. It is the first published release with this change: 3.1.0 wasn't published. **This is a
seamless upgrade with no breaking changes and no data loss.**

### What changed

- Internal implementation now uses `terraform-aws-lambda-monitored` module
- Automated dependency packaging for Lambda functions (no more custom package.sh scripts)
- Built-in error monitoring: new SNS alerts for Lambda errors (using existing `alarm_emails` variable)
- Standardized CloudWatch integration with configurable error rate thresholds
- Scheduled sweep interval optimized from 5 minutes to 30 minutes, for improved efficiency
- Existing log groups and data are preserved via `moved` blocks
- **No configuration changes required** - all variables remain the same

### Migration steps

Simply update your module version and apply:

```hcl
module "actions-runner" {
  source  = "registry.infrahouse.com/infrahouse/actions-runner/aws"
  version = "3.1.1" # Update from 3.0.x

  # All existing configuration remains unchanged
}
```

Then run:

```bash
terraform plan  # Shows resource moves via "moved" blocks
terraform apply # Applies seamlessly
```

**What to expect:**

- Terraform shows resources moving to new paths (not destroy/create)
- CloudWatch logs and data are fully preserved
- Zero downtime - runners continue operating normally
- New monitoring capabilities added automatically

**Verification:** After upgrade, check CloudWatch Logs - your deregistration logs will still be there with full
history intact.

## Upgrading to 3.0.0 (record_metric migration)

3.0.0 migrates the `record_metric` lambda to the `terraform-aws-lambda-monitored` module (v1.0.0):

- Automated dependency packaging for Lambda functions (no more custom package.sh scripts)
- Built-in error monitoring and alerting via SNS for Lambda functions
- Standardized CloudWatch integration with configurable error rate thresholds
- **Breaking:** Removed `lambda_bucket_name` variable - the module now creates its own S3 bucket for Lambda packages
- **New Required:** `alarm_emails` variable - list of email addresses for Lambda error notifications (required for
  Lambda error monitoring)
- **New Optional:** `error_rate_threshold` variable - error rate percentage threshold for alerting (default: 10.0)

## Earlier releases

Notes on earlier releases, which the [Changelog](changelog.md) doesn't cover:

- **AWS Provider 5 and 6 Support:** The module now supports both AWS provider version 5 and 6, ensuring
  compatibility across major versions.
- **Enhanced Input Validation:** Added validation blocks for `architecture`, `max_instance_lifetime_days`, and other
  critical variables to catch configuration errors early.
- **Improved Type Safety:** All variables now have explicit type declarations for better consistency and error
  prevention.
- **Spot Instances Support:** The module supports spot instances by enabling you to specify the minimum on-demand
  capacity via the `on_demand_base_capacity` variable.
- **Warm Pool Support:** The module now supports a warm pool, allowing you to pre-initialize instances.
- **Bugfixes:**
    - Improved instance lifecycle management.
    - Prevent action runner jobs from being scheduled on instances going back to the warm pool.
    - Orphaned runners are now automatically deregistered.
