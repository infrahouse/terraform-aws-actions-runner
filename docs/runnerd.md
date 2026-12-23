# runnerd mode

With `enable_runnerd = true`, the module launches [runnerd](https://github.com/infrahouse/runnerd) hosts instead of
one runner per instance. runnerd gives every job its own VM in one of the host's slots, restored from a snapshot
before each job, with Docker inside it. A job is root only in its VM, and can't reach the host, the host's role,
the VPC or another slot ([SEC-91](https://linear.app/infrahouse/issue/SEC-91)).

The mode is off by default. With it off, the module creates what it always has: see
[Upgrading to 8.0.0](upgrading.md#upgrading-to-800-hashicorpaws-633-or-later).

## Quick start

```hcl
module "actions_runner" {
  source  = "registry.infrahouse.com/infrahouse/actions-runner/aws"
  version = "8.0.1" # runnerd mode needs 8.0.0 or later

  environment     = "production"
  github_org_name = "your-org"
  subnet_ids      = ["subnet-0123456789abcdef0", "subnet-0fedcba9876543210"]
  alarm_emails    = ["oncall@example.com"]

  enable_runnerd   = true
  ami_id           = "ami-0123456789abcdef0" # the image with the slots built in
  instance_type    = "m7i-flex.xlarge"
  root_volume_size = 60
  runnerd = {
    hosts                = 1
    slots                = 3
    slot_vcpus           = 2
    slot_memory_gb       = 4
    extra_instance_types = ["m7i.xlarge", "c7i.2xlarge"]
  }

  # The host signs the GitHub App's JWT with this key; see "GitHub App key in KMS" in the README.
  github_app_kms_key_arn = "arn:aws:kms:us-west-2:123456789012:key/1234abcd-12ab-34cd-56ef-1234567890ab"
  github_app_id          = 123456
}
```

[examples/runnerd](https://github.com/infrahouse/terraform-aws-actions-runner/tree/main/examples/runnerd) is a
complete root module.

## What the module creates

| | Mode off | runnerd mode |
|---|---|---|
| Instances | One runner each | One runnerd host each, with `runnerd.slots` runners |
| Group size | `asg_min_size` to `asg_max_size`, scaled on idle runners | `runnerd.hosts`, fixed; max twice that, for replacements |
| Capacity | On-Demand and a warm pool, or Spot above `on_demand_base_capacity` | Spot only, through the mixed instances policy |
| Launch hooks | `registration`, for the registration Lambda, and `bootstrap` | `ready`, for the host: its runners listen |
| Termination hook | `deregistration`, for the deregistration Lambda | `drain`, for the host |
| Lambdas | Registration, deregistration, record_metric | record_metric, for the no-listening-runner alarm |
| Key pair | Generated, or `keypair_name` | None |
| Security group | SSH from the VPC, ICMP from anywhere, all outbound | All outbound, no inbound |
| Instance metadata | IMDSv2, the image's hop limit | IMDSv2, hop limit 1 |
| Puppet role | `gha_runner` | `runnerd_host` |

## Inputs

- **`enable_runnerd`**: the switch, `false` by default.
- **`runnerd`**: the hosts.
    - `hosts` (default 1): how many hosts the group keeps in service.
    - `slots` (default 3), `slot_vcpus` (default 2), `slot_memory_gb` (default 4): how many slots a host runs, and each
      slot's vCPUs and memory in GiB. The image must have that many slots built in.
    - `extra_instance_types` (default none): more instance types for the group's Spot requests.
- **`ami_id`**: required. The host boots the image by its ID, never one the module looks up. The image has Multipass,
  runnerd, its firewall rules and the built slots: [SEC-93](https://linear.app/infrahouse/issue/SEC-93) has its
  contract.
- **`instance_type`**: the first of the group's instance types.
- **`github_app_kms_key_arn`** and **`github_app_id`**: required, and no other GitHub credential. The host signs the
  App's JWT in KMS and gets an installation token with it; its role reads no secret.
- **`root_volume_size`**: at least the image's root volume. SEC-91's image was 60 GB.

The plan refuses, with the input's name, anything else that only a pool with the mode off reads, when it is set to
anything but its default: `asg_min_size`, `asg_max_size`, `on_demand_base_capacity`, `warm_pool_min_size`,
`warm_pool_max_size`, `idle_runners_target_count`, `autoscaling_step`, `autoscaling_scaleout_evaluation_period`,
`keypair_name`, `lambda_subnet_ids` and `allowed_drain_time`. It refuses `extra_policies` and
`extra_instance_profile_permissions` (see [The host's role](#the-hosts-role)), and an `extra_repos` entry with
`authFrom`, whose credentials cloud-init would read from a secret.

The inputs both modes read keep their meaning: `environment`, `subnet_ids`, `extra_labels`,
`max_instance_lifetime_days`, `root_volume_size`, the `puppet_*` inputs, `packages`, `extra_files`, `extra_repos`,
`post_runcmd`, `alarm_emails`, `alarm_topic_arns`, `tags`, and `python_version`, `architecture`,
`cloudwatch_log_group_retention` and `error_rate_threshold` for record_metric. `ubuntu_codename` goes to cloud-init
only: no image is looked up. `gzip_userdata` changes nothing: a host's user data is always compressed, because it
carries the script of [the launch hook](#the-launch-hook) and would be over EC2's 16 KB.

## Instance types

Every instance type, `instance_type` and each of `runnerd.extra_instance_types`, must:

- **have nested virtualization.** EC2 reports it per type, as `nested-virtualization` in
  `ProcessorInfo.SupportedFeatures` of `DescribeInstanceTypes`, which the AWS provider gives as
  `supported_cpu_features`. The plan refuses a type without it. On 2026-12-11, us-west-1 had it on the c7i, c7i-flex,
  c8i, c8i-flex, i7i, i7ie, m7i, m7i-flex, m8i, m8i-flex, r7i, r8i and r8i-flex families; t3a, which the pools ran on,
  doesn't have it. To list a region's:

    ```bash
    aws ec2 describe-instance-types --region us-west-2 \
      --query 'InstanceTypes[?contains(ProcessorInfo.SupportedFeatures || `[]`, `nested-virtualization`)].InstanceType' \
      --output text | tr '\t' '\n' | sort
    ```

- **fit the slots.** A slot's `slot_vcpus` must be no more than the type's vCPUs: slots may share vCPUs. The slots'
  memory, `slots × slot_memory_gb` GiB, plus 2 GiB for the host itself, must be no more than the type's: they can't
  share memory. SEC-91 ran 3 slots of 2 vCPUs and 4 GiB on an m7i-flex.xlarge (4 vCPUs, 16 GiB).

More types give Spot more pools to choose from. The group asks for them with the `price-capacity-optimized`
allocation strategy.

## The group

- **A fixed size.** `runnerd.hosts` hosts in service; nothing scales it.
- **Spot only.** The mixed instances policy has no On-Demand base and no On-Demand share, and the module never falls
  back to On-Demand. When Spot has no capacity, the group has fewer hosts than its size, and
  [the alarm](#alarms) says so. `terraform apply` doesn't wait for the hosts: a Spot shortage would fail it and taint
  the group.
- **Launch before terminating.** The instance maintenance policy (minimum 100 percent, maximum 200) and the instance
  refresh's preferences launch a replacement before the host it replaces ends, at the maximum lifetime and in a
  refresh for a new `ami_id`. The group's maximum is twice its size, which leaves room for that. A new host is in
  service only once its runners listen ([the launch hook](#the-launch-hook)), and the old one starts to drain only
  then. So the group has no default instance warmup: there is nothing left to wait for.
- **Spot interruptions don't wait.** AWS gives two minutes, and jobs running then end, as they do on a mode-off pool.

## The launch hook

`ready`, on `autoscaling:EC2_INSTANCE_LAUNCHING`, with a heartbeat timeout of 1800 seconds and the default result
`ABANDON`. It holds a new host in `Pending:Wait` until every slot's runner has listened for a job.

What a host does before it is in service:

1. cloud-init runs the bootstrap: `packages`, then Puppet with the role `runnerd_host`, which writes runnerd's config,
   starts runnerd and installs the AWS CLI.
2. runnerd restores each slot from its snapshot, registers a runner for it and starts it.
3. The bootstrap runs your `post_runcmd`, and then the module's own last command, `/usr/local/sbin/runnerd-ready`. It
   records a heartbeat, since the hook's time counts from the launch, and looks at runnerd's journal every 5 seconds
   until each slot has its runner's own line, `<time>: Listening for Jobs`. A line counts for the slot that runnerd
   names at its start and for no other, whatever a job puts into its runner's output.
4. It completes the hook with `CONTINUE`, and the host goes into service.

On 2026-12-22, an m8i.xlarge host with 3 slots of 2 vCPUs and 4 GiB was ready 313 seconds after its boot, and in
service 5 minutes 22 seconds after its launch. About half of that was the bootstrap, and half the wait for the slots'
first restore, which is slower than later ones. An m7i-flex.xlarge host took 5 minutes 28 seconds.

When something goes wrong, the host never takes the place of one that works:

- **A slot's runner doesn't listen in 1200 seconds.** The script logs what each slot did, completes the hook with
  `ABANDON`, and exits 1. The group ends the host and launches another.
- **The bootstrap fails earlier**, in a package, Puppet or your `post_runcmd`. The script never runs, the hook times
  out 1800 seconds after the launch, with `ABANDON`, and the group ends the host.

Until then the host answers over SSM. `/var/log/cloud-init-output.log` has the bootstrap's output, the script's lines
starting with `runnerd-ready:`, and `journalctl -u runnerd` has the slots'.

Both hooks are part of the group (`initial_lifecycle_hook`), so they hold its first host too, and a destroy ends them
only with the group. Terraform gives such hooks to a new group only: see
[Upgrading a runnerd pool from 8.0.x](upgrading.md#upgrading-a-runnerd-pool-from-80x).

## The termination hook

`drain`, on `autoscaling:EC2_INSTANCE_TERMINATING`, with a heartbeat timeout of 1800 seconds and the default result
`CONTINUE`.

- The host holds its end while its slots finish their jobs by recording heartbeats, at most every 1800 seconds, up to
  AWS's limit for one action: 100 heartbeat timeouts or 48 hours, whichever is shorter, so 48 hours.
- When the jobs are done, the host completes the action, and the group ends it.
- A host that dies without completing the action misses its next heartbeat, and the group ends it 1800 seconds after
  the last one. For a termination, either result ends the instance.
- The host learns of its end from the instance metadata (`autoscaling/target-lifecycle-state` turns `Terminated`), and
  completes the action with its group's name and the hook's from its facts. What the host does is its Puppet role's
  (`profile::runnerd_host::drain`): SIGTERM to runnerd, whose idle runners go and whose busy ones finish their job, a
  heartbeat at once and then every 5 minutes, and at the end completing the action.
- **A destroy waits for the jobs.** `terraform destroy` ends the last hosts the same way, and gives them 30 minutes.
  If a job runs longer, the destroy fails, and a second one, once the job is over, finishes it.

## The host's role

The role, `actions-runner-instance-<pool>` as in a mode-off pool, is the module's own, not the instance-profile
module's, which adds `ec2:DescribeTags` and Amazon Inspector's CIS session actions to every role it makes: a host gets
no Inspector CIS scans. It may:

- **sign the GitHub App's JWT:** `kms:Sign` on `github_app_kms_key_arn`, only with `kms:SigningAlgorithm`
  `RSASSA_PKCS1_V1_5_SHA_256` (RS256), the condition the Lambdas' roles have;
- **complete its own lifecycle actions**, its launch and its end: `autoscaling:CompleteLifecycleAction` and
  `autoscaling:RecordLifecycleActionHeartbeat` on its own group only;
- **use SSM:** AWS's managed policy `AmazonSSMManagedInstanceCore`, as in a mode-off pool.

Nothing else: it can't describe instances or groups, protect itself from scale-in, publish metrics or read a secret.
The explicit Deny of the pool's registration-token secrets stays. A job runs in a VM that can't reach the host's
instance metadata, so it can't use the role.

If the KMS key's policy limits `kms:Sign` to named roles, as
[GitHub App key in KMS](https://github.com/infrahouse/terraform-aws-actions-runner#github-app-key-in-kms) shows for the
Lambdas, add the pool's `runner_role_arn` to it, beside its `lambda_role_arn_pattern` for record_metric. Name that
one role, not `actions-runner-instance-*`: a mode-off pool's instance role is one any job on its runners can use.

**The mode takes no `extra_policies` or `extra_instance_profile_permissions`.** The role can sign as the GitHub App
that controls the organization's runners, on a host that runs every repository's jobs. Its grants are the module's,
checked by the module's test, and a grant the host needs goes into the module, scoped and tested, rather than into
each caller.

## Alarms

Both go to the pool's SNS topic, like the mode-off alarms (`alarm_emails`, `alarm_topic_arns`).

- **`RunnerdNoListeningRunner-<group>`**: no runner of the pool listened for a job for ten minutes: the host is
  broken, or every slot is busy. record_metric counts the pool's online runners on GitHub every minute, with an
  installation token of the App, and publishes the idle ones as `GitHubRunners/IdleRunners`. The pool's runners carry
  its label, `installation_id:<installation_id output>`. The host's role can't publish a metric, so the count comes
  from outside the host. No data counts as no runner.
- **`RunnerdHostsBelowSize-<group>`**: fewer hosts in service than the group's size for ten minutes: Spot had no
  capacity, or hosts fail their checks.

The mode-off pool's CPU, zero-in-service and stuck-launch alarms stay. The idle-runner scaling alarms, the
registration-gap, at-max, saturated and warm-pool alarms, and the alarms of the two Lambdas the mode doesn't create,
don't exist in runnerd mode.

## The host's Puppet role and facts

The module's user data runs Puppet with the role **`runnerd_host`**, through the
[cloud-init module](https://github.com/infrahouse/terraform-aws-cloud-init), as a mode-off pool runs `gha_runner`.
The role is [SEC-94](https://linear.app/infrahouse/issue/SEC-94)'s, in puppet-code. Its facts are in one structured
fact, `runnerd`, in `/etc/puppetlabs/facter/facts.d/custom.json`: `$facts['runnerd']['slots']` in Puppet.

| Fact | Type | Example | What it is |
|---|---|---|---|
| `runnerd.github_org_name` | string | `infrahouse` | The organization the runners register with: `github_org_name`. |
| `runnerd.github_app_id` | number | `5960297` | The GitHub App whose installation token registers the runners: `github_app_id`. |
| `runnerd.github_app_kms_key_arn` | string | `arn:aws:kms:us-west-1:…:key/…` | The KMS key that signs the App's JWT (RS256, `kms:Sign`): `github_app_kms_key_arn`. |
| `runnerd.labels` | list of strings | `["self-hosted", "Linux", "X64", "installation_id:6f1c…", "noble", "ci"]` | Every slot's runner labels: GitHub's three, which a just-in-time runner gets only if given them, the pool's own label, by which record_metric counts its runners, then `extra_labels`. |
| `runnerd.slots` | number | `3` | How many slots the host runs: `runnerd.slots`. |
| `runnerd.slot_vcpus` | number | `2` | Each slot's vCPUs: `runnerd.slot_vcpus`. |
| `runnerd.slot_memory_gb` | number | `4` | Each slot's memory, in GiB: `runnerd.slot_memory_gb`. |
| `runnerd.termination_hook_name` | string | `drain` | The termination hook whose action the host completes, after heartbeats while its slots finish their jobs. |
| `runnerd.asg_name` | string | `actions-runner-runnerd-AbC123` | The host's group, for its lifecycle actions. The role can't look it up. |
| `runnerd.aws_region` | string | `us-west-1` | The region of the group and of the KMS key's calls. |

Besides `runnerd`, the cloud-init module sets `puppet_role` (`runnerd_host`) and `puppet_environment`
(`environment`), and the module sets `instance_role_name`, which Puppet doesn't need: a new instance role changes the
user data, so the hosts roll.

What a mode-off pool's instances get and a host doesn't: the `registration_token_delivery`, `bootstrap_hookname` and
`deregistration_hookname` facts, the `aws_region:` and `aws_account:` labels, and the `gh`, `make` and
`python-is-python3` packages, which are for jobs, and jobs run in the slots. No fact names the `ready` hook: the user
data's own script completes it. A host has no Amazon Inspector exclusion tag, which its role couldn't remove.
