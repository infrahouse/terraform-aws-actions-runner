# runnerd mode

With `enable_runnerd = true`, the module launches [runnerd](https://github.com/infrahouse/runnerd) hosts instead of
one runner per instance. runnerd gives every job its own VM in one of the host's slots, restored from a snapshot
before each job, with Docker inside it. A job is root only in its VM, and can't reach the host, the host's role,
the VPC or another slot ([SEC-91](https://linear.app/infrahouse/issue/SEC-91)).

You say what a runner is and how many there are, and you pick the instance type. The module works out the hosts: how
many, how many runners each has, and how large its disk is.

The mode is off by default. With it off, the module creates what it always has: see
[Upgrading to 8.0.0](upgrading.md#upgrading-to-800-hashicorpaws-633-or-later).

A host boots Canonical's Ubuntu image and makes its slots itself, so there is no image to make or to keep up to date.
The pool's first host builds an image of a slot and shares it with the others through the pool's S3 bucket.

## Quick start

```hcl
module "actions_runner" {
  source  = "registry.infrahouse.com/infrahouse/actions-runner/aws"
  version = "9.0.0" # these inputs need 9.0.0 or later

  environment     = "production"
  github_org_name = "your-org"
  subnet_ids      = ["subnet-0123456789abcdef0", "subnet-0fedcba9876543210"]
  alarm_emails    = ["oncall@example.com"]

  enable_runnerd = true
  instance_type  = "m7i-flex.xlarge"
  runnerd = {
    runners              = 6 # how many jobs can run at once
    runner_vcpus         = 2
    runner_memory_gb     = 4
    runner_disk_gb       = 30
    extra_instance_types = ["m7i.xlarge", "c7i.2xlarge"]
  }

  # The host signs the GitHub App's JWT with this key; see "GitHub App key in KMS" in the README.
  github_app_kms_key_arn = "arn:aws:kms:us-west-2:123456789012:key/1234abcd-12ab-34cd-56ef-1234567890ab"
  github_app_id          = 123456
}
```

For these six runners the module works out two hosts with three runners each, and a root volume of 125 GB. The
`runnerd_pool` output says so.

[examples/runnerd](https://github.com/infrahouse/terraform-aws-actions-runner/tree/main/examples/runnerd) is a
complete root module.

## What the module creates

| | Mode off | runnerd mode |
|---|---|---|
| Instances | One runner each | One runnerd host each, with as many runners as fit on it |
| Group size | `asg_min_size` to `asg_max_size`, scaled on idle runners | Worked out, and fixed. Max twice that |
| Capacity | On-Demand and a warm pool, or Spot above `on_demand_base_capacity` | Spot only, through the mixed instances policy |
| Root volume | `root_volume_size` | Worked out from a host's runners and `runnerd.runner_disk_gb` |
| Launch hooks | `registration`, for the registration Lambda, and `bootstrap` | `ready`, for the host: its runners listen |
| Termination hook | `deregistration`, for the deregistration Lambda | `drain`, for the host |
| Lambdas | Registration, deregistration, record_metric | record_metric, for the no-listening-runner alarm |
| S3 bucket | None of the pool's own | One, through which the hosts share the image of their slots |
| Log group for the instances | None | One, for [the hosts' logs](#the-hosts-logs) |
| Key pair | Generated, or `keypair_name` | None |
| Security group | SSH from the VPC, ICMP from anywhere, all outbound | All outbound, no inbound |
| Instance metadata | IMDSv2, the image's hop limit | IMDSv2, hop limit 1 |
| Puppet role | `gha_runner` | `runnerd_host` |

## Inputs

- **`enable_runnerd`**: the switch, `false` by default.
- **`runnerd`**: the runners.
    - `runners` (default 3): how many jobs can run at once. Every host gets the same number of runners, so the pool
      can have a few more than this, never fewer.
    - `runner_vcpus` (default 2), `runner_memory_gb` (default 4), `runner_disk_gb` (default 30): the VM a job runs in:
      its vCPUs, its memory in GiB and its disk in GB. Whole numbers, 1 or more. The disk has two more limits:
        - **Large enough for what is in the VM**: the system takes about 5 GB, then come `runner_packages`,
          `runner_prepull_images` and what a job writes. The plan can't tell how much that is. On a disk that is too
          small, the slot image can't be built, and no host gets ready.
        - **Not so large that a host's root volume is over 65536 GB**, EC2's largest gp3 volume. The plan refuses that.
    - `runner_packages`, `runner_apt_repositories`, `runner_prepull_images` (default none):
      [what a job finds in its VM](#what-a-job-finds-in-its-vm).
    - `extra_instance_types` (default none): more instance types for the group's Spot requests.
- **`instance_type`**: the first of the group's instance types. You choose it: see
  [Instance types](#instance-types).
- **`ami_id`**: optional. Without it, a host boots Canonical's newest image for `ubuntu_codename`, by the lookup a
  mode-off pool uses. The role makes slots on Ubuntu 24.04, `noble`, which is the default. An image of your own must
  be an Ubuntu 24.04 too, and needs nothing built in.
- **`github_app_kms_key_arn`** and **`github_app_id`**: required, and no other GitHub credential. The host signs the
  App's JWT in KMS and gets an installation token with it; its role reads no secret.

There is no input for the hosts, for the runners of a host, or for a host's disk: the module
[works them out](#the-hosts-the-module-works-out).

The plan refuses, with the input's name, what only a pool with the mode off reads, when it is set to anything but its
default: `asg_min_size`, `asg_max_size`, `on_demand_base_capacity`, `warm_pool_min_size`, `warm_pool_max_size`,
`idle_runners_target_count`, `autoscaling_step`, `autoscaling_scaleout_evaluation_period`, `keypair_name`,
`lambda_subnet_ids`, `allowed_drain_time` and `root_volume_size`. It refuses `extra_policies` and
`extra_instance_profile_permissions` (see [The host's role](#the-hosts-role)), and an `extra_repos` entry with
`authFrom`, whose credentials cloud-init would read from a secret. It refuses `hosts`, `slots`, `slot_vcpus` and
`slot_memory_gb` in `runnerd`, which 8.0.x took: see [Upgrading to 9.0.0](upgrading.md#upgrading-to-900-runnerd-pools).

The inputs both modes read keep their meaning: `environment`, `subnet_ids`, `extra_labels`,
`max_instance_lifetime_days`, the `puppet_*` inputs, `packages`, `extra_files`, `extra_repos`, `post_runcmd`,
`alarm_emails`, `alarm_topic_arns`, `tags`, and `python_version`, `architecture`, `cloudwatch_log_group_retention` and
`error_rate_threshold` for record_metric. `ubuntu_codename` goes to cloud-init, and picks the image when `ami_id` is
left out. `gzip_userdata` changes nothing: a host's user data is always compressed, because it carries the script of
[the launch hook](#the-launch-hook) and would be over EC2's 16 KB.

### What a job finds in its VM

A job's VM has what runnerd's `base.yaml` sets up: Ubuntu, Docker and the runner. The pool adds to that:

```hcl
runnerd = {
  # golang is in Ubuntu's archive, packer and skeema are in the repository below.
  runner_packages = ["golang", "packer", "skeema"]
  runner_apt_repositories = [
    {
      name            = "example"
      url             = "https://apt.example.com/ubuntu/"
      suite           = "noble"
      components      = ["main"]
      key_url         = "https://apt.example.com/key.gpg"
      key_fingerprint = "0123456789ABCDEF0123456789ABCDEF01234567"
    },
  ]
  runner_prepull_images = ["postgres:18"]
}
```

- **`runner_packages`**: Debian package names, from Ubuntu's archive or one of `runner_apt_repositories`.
- **`runner_apt_repositories`**: each with all six keys. `key_fingerprint` is the full fingerprint of the key that
  signs the repository, 40 hex digits or 64, without spaces. In the VM, that key is trusted for that repository only.
- **`runner_prepull_images`**: images as `docker pull` takes them, pulled ahead of the jobs.

They have the form and the rules of runnerd's own config keys `packages`, `apt_repositories` and `prepull_images`:
see [Slot contents](https://github.com/infrahouse/runnerd#slot-contents) in its README. The plan refuses what runnerd
would refuse: also a repository's missing key, a key that runnerd doesn't know, such as a misspelled one, and a number
where a string belongs. On a host it would only show as a host that never gets ready.

The error says where the value is, such as `runnerd.runner_apt_repositories[0].url`, and what belongs there. It never
shows the value, which can hold a password: a plan's output goes to CI logs and pull request comments. A URL with a
password or a token in it is refused, so a repository that needs one can't be used here.

If your own module passes these three on through variables, give those the type `any`. With `list(string)` or a
`list(object({…}))`, Terraform turns a number into a string, and drops a key that the object type doesn't name, before
this module sees them.

The contents go into the image of the slots. A change of them is a new image, which the first host that needs it
builds: see [The slot image bucket](#the-slot-image-bucket).

`packages` and `extra_repos` stay the host's own: cloud-init installs them on the host, where no job runs.

## The hosts the module works out

From what EC2 reports of the instance types, at plan:

1. **The runners that fit on a host**: the smaller of (the type's memory − 2 GiB) / `runner_memory_gb` and
   2 × the type's vCPUs / `runner_vcpus`, each rounded down. The memory isn't shared, and the host keeps 2 GiB for
   itself. The vCPUs are shared: two runner vCPUs for each of the type's. With `extra_instance_types`, the smallest
   result counts, because every host of the group gets the same configuration.
2. **The hosts**: `runners` divided by that, rounded up.
3. **The runners of a host**: `runners` divided by the hosts, rounded up. They are spread evenly, so the pool can
   have a few more runners than you asked for.
4. **A host's root volume**, in GB: 20 + the runners of a host × (`runner_disk_gb` + 5), and never less than the
   image's own volume. The plan refuses one over 65536 GB, which EC2 doesn't make.

| `instance_type` | `runners` | Each: vCPUs, GiB, disk GB | Hosts | Per host | In all | Volume, GB |
|---|---|---|---|---|---|---|
| m7i-flex.xlarge | 3 | 2, 4, 30 | 1 | 3 | 3 | 125 |
| m7i-flex.xlarge | 4 | 2, 4, 30 | 2 | 2 | 4 | 90 |
| m7i-flex.xlarge | 5 | 2, 4, 30 | 2 | 3 | 6 | 125 |
| m7i-flex.xlarge | 6 | 2, 4, 30 | 2 | 3 | 6 | 125 |
| m7i-flex.xlarge | 2 | 4, 4, 30 | 1 | 2 | 2 | 90 |
| m7i-flex.xlarge | 2 | 2, 8, 30 | 2 | 1 | 2 | 55 |
| m7i-flex.large | 6 | 2, 4, 30 | 6 | 1 | 6 | 55 |
| m7i-flex.2xlarge | 7 | 2, 4, 50 | 1 | 7 | 7 | 405 |

An m7i-flex.large has 2 vCPUs and 8 GiB, an xlarge 4 and 16, a 2xlarge 8 and 32.

The `runnerd_pool` output has the result: `hosts`, `runners_per_host`, `runners` (in all) and `root_volume_size`. Read
it in a plan before you apply a change of `runners`, of a runner's size or of the instance types.

## Instance types

The module checks the types and doesn't choose them. Every instance type, `instance_type` and each of
`runnerd.extra_instance_types`, must:

- **have nested virtualization.** EC2 reports it per type, as `nested-virtualization` in
  `ProcessorInfo.SupportedFeatures` of `DescribeInstanceTypes`, which the AWS provider gives as
  `supported_cpu_features`. On 2026-12-11, us-west-1 had it on the c7i, c7i-flex, c8i, c8i-flex, i7i, i7ie, m7i,
  m7i-flex, m8i, m8i-flex, r7i, r8i and r8i-flex families; t3a, which the pools ran on, doesn't have it. To list a
  region's:

    ```bash
    aws ec2 describe-instance-types --region us-west-2 \
      --query 'InstanceTypes[?contains(ProcessorInfo.SupportedFeatures || `[]`, `nested-virtualization`)].InstanceType' \
      --output text | tr '\t' '\n' | sort
    ```

- **have memory for one runner beside the host's 2 GiB**: `runner_memory_gb` + 2 GiB or more.
- **have as many vCPUs as one runner**: `runner_vcpus` or more.

The plan refuses a type that lacks one of the three, and names the type and what it lacks.

How to pick:

- **Start from the runner.** With runners of 2 vCPUs and 4 GiB, a large (2 vCPUs, 8 GiB) fits 1, an xlarge (4, 16)
  fits 3, a 2xlarge (8, 32) fits 7. On the general purpose families the memory decides, and the vCPUs are shared: 3
  runners of 2 vCPUs on 4 is what has run.
- **Fewer, larger hosts or more, smaller ones.** Every host keeps 2 GiB and 20 GB for itself, so larger hosts carry
  more runners for the money. A Spot interruption takes all of a host's runners at once, and a pool of one host has no
  runner until its replacement listens. `runners = 6` on an xlarge is two hosts of 3, and on a 2xlarge one host of 6.
- **Not more than about 9 runners on a host.** The module's times are for 3, and don't grow with the number. By an
  estimate, above 9 [the alarm](#alarms) can fire for a host that is still starting, and above 12 a host that waited
  long for another one's image can run out of time: see
  [How many runners the times allow](#how-many-runners-the-times-allow).
  The plan doesn't refuse it. `runners_per_host` in the `runnerd_pool` output is the number.
- **Give `extra_instance_types` the same memory.** The type that fits the fewest runners decides for all of them: an
  xlarge beside a 2xlarge makes every host carry an xlarge's runners, and the 2xlarge's other half is paid for and
  idle. A compute family's type of the same memory, such as a c7i.2xlarge (8 vCPUs, 16 GiB) beside an m7i.xlarge,
  carries the same runners, with twice the vCPUs for them to share.
- **Read the plan.** `runnerd_pool` shows the hosts before anything is created.

More types give Spot more pools to choose from. The group asks for them with the `price-capacity-optimized`
allocation strategy.

## The slot image bucket

A host makes its slots from one image of a built slot, in place of building each of them. The image has 1.3 GB, and more
with the pool's contents: 1.9 GB with the test's two packages and a Postgres image. One host of
the pool builds that image and puts it in the pool's bucket, and the others download it. A lock, an object in the same
bucket, picks the host that builds ([SEC-91](https://linear.app/infrahouse/issue/SEC-91)'s design of 2026-12-24). The
module creates the bucket, in runnerd mode only, with
[infrahouse/s3-bucket/aws](https://github.com/infrahouse/terraform-aws-s3-bucket): no versioning, no replica, S3's own
encryption, all public access blocked.

- **`images/`** has the slot images. An image's name is a hash of what goes into it: the contents, the runner's disk,
  and runnerd's own recipe. So new contents or another `runner_disk_gb` are a new image, and another number of
  runners, or other vCPUs or memory, isn't.
- **`locks/`** has the locks.

**Its policy binds everybody**, an administrator and Terraform's own role included. Beside the s3-bucket module's own
statements, which refuse requests without TLS and uploads encrypted with a KMS key:

- **An image is written once.** `s3:PutObject` on `images/*` is denied without `If-None-Match`, with which S3 writes
  an object only where there is none. So nobody replaces an image that is there, from which the pool's other hosts
  make the VMs their jobs run in. The parts of a multipart upload carry no such header, and they pass. Its completion
  is what makes the object, and it is checked.
- **A lock is written only on a condition.** `s3:PutObject` on `locks/*` is denied when both `If-None-Match` and
  `If-Match` are missing: a host takes a free lock with the first, and renews its own or takes over a dead holder's
  with the second.
- **A lock is deleted only on a condition.** `s3:DeleteObject` on `locks/*` is denied without `If-Match`, with which S3
  deletes the lock only if the condition holds, such as that its ETag is still the one the host has read.

The policy asks for a condition on a lock, and no more. It doesn't know who holds the lock: a request whose condition
holds passes, whoever sends it. That a host renews and releases only its own lock is up to the hosts' lock protocol.

**Its lifecycle rules** delete an image after 7 days, a lock after 1 day, and the parts of an unfinished multipart
upload after 1 day. An image's name covers what was asked for, not the versions the packages had on the day of the
build: after a week the next host that needs the image builds it again, which is how newer packages get in.

**The hosts write the bucket themselves.** No host can change an image that is there. A job can't reach the bucket: it
runs in a VM that can't reach the host's role.

**`terraform destroy` removes the bucket with whatever is in it**, after the hosts are gone. It deletes the policy
first, which would refuse a plain delete of a lock, and waits a minute before it empties the bucket: S3 may go on
enforcing a deleted policy for a moment.

**Add an S3 gateway endpoint to the hosts' VPC.** Without one, the hosts reach S3 through the NAT gateway, and every
download of the image, 1.3 GB or more for each new host, is billed as NAT gateway data. A gateway endpoint for S3 costs
nothing: associate it with the route tables of `subnet_ids`. It doesn't take the NAT gateway's place: the hosts need the
internet for GitHub, for the packages of Ubuntu and InfraHouse, and for the Snap Store.

## The group

- **A fixed size.** As many hosts in service as [the module works out](#the-hosts-the-module-works-out), and nothing
  scales it. A change of `runners`, of a runner's size or of the instance types can change it.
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

1. cloud-init runs the bootstrap: `packages`, then Puppet with the role `runnerd_host`, which configures the host and
   installs the AWS CLI. The role installs the CloudWatch agent, which ships [the host's logs](#the-hosts-logs), and
   goes on only once the agent is up. It runs `ih-github runnerd-host`, which installs Multipass and runnerd, gets the
   slot image from the pool's bucket or builds it, makes the slots, and starts runnerd.
2. runnerd restores each slot from its snapshot, registers a runner for it and starts it.
3. The bootstrap runs your `post_runcmd`, and then the module's own last command, `/usr/local/sbin/runnerd-ready`. It
   records a heartbeat, since the hook's time counts from the launch, and looks at runnerd's journal every 5 seconds
   until each slot has its runner's own line, `<time>: Listening for Jobs`. A line counts for the slot that runnerd
   names at its start and for no other, whatever a job puts into its runner's output.
4. It completes the hook with `CONTINUE`, and the host goes into service.

On 2026-12-30, the first m7i-flex.xlarge host of a pool with 3 runners of 2 vCPUs and 4 GiB was in service 9 minutes 9
seconds after its launch, and its replacement 6 minutes 44 seconds after its own.

### The times of a start

The module's test measured these on 2026-12-30 in us-west-2, on m7i-flex.xlarge hosts that booted Canonical's image,
with 3 slots, and two packages, an apt repository and one image as
[their contents](#what-a-job-finds-in-its-vm). In seconds:

| Step | The first host, which builds the image | Its replacement, which downloads it | The longest start that must succeed (estimate) |
|---|---|---|---|
| From the launch to the slot image: the boot, `packages`, Puppet, the CloudWatch agent, Multipass and its bridges' names | 249 | 258 | 352 |
| Wait for other hosts' builds that never end | | | 900 |
| Build the image and upload it, or download it | 183 | 17 | 192 |
| Make 3 slots from it, and start runnerd | 78 | 83 | 85 |
| The rest of Puppet's two runs | 11 | 7 | 11 |
| **The ready script begins**, after the launch | **521** | **365** | **1540** |
| The runners listen, and the hook is completed | 28 | 39 | 40 |
| **In service**, after the launch | **549**, 9 min 9 s | **404**, 6 min 44 s | **1580**, 26 min 20 s |

An earlier run of the test had 582 seconds to in service for the first host. Its replacement needed 459, because
[a slot couldn't be made](#when-a-slot-cant-be-made) at first. Six hosts of one pool, launched together, were all in
service after 11 minutes: one built the image, and the others waited for it. The hosts that replaced them found the
image in the bucket, and took 386 to 428 seconds.

The last column isn't measured. It adds up the slowest of each step that any of these hosts had, or an earlier one, and
the 900 seconds that the Puppet role lets a host wait for another host's image. A host waits that long only if one
builder after another dies. When one dies at the end of its build, the next takes over once the lock's lease of 60
seconds is over, and is in service about 930 seconds after its launch, 15 and a half minutes.

- **The hook's 1800 seconds** count from the launch to the ready script's heartbeat: 1540 at the longest, which leaves
  260. The heartbeat starts them again.
- **The ready script's 1200 seconds** are for the runners alone: 40 at the slowest. The rest is for a slot whose first
  restore fails and is tried again. With every try to complete the hook, the script stays under the hook's 1800.
- **[The alarm](#alarms) on hosts below the group's size** waits 20 minutes, so with 3 runners per host it doesn't
  fire for a new pool's first host, nor for a host that takes over from one that died. It does for a host that waits
  the whole 900 seconds: by then the pool has been short of a host for 20 minutes.

Another instance type, more contents and more slots change the times. An image with nothing but runnerd's own setup took
151 seconds to build, the test's about 180.

### When a host doesn't get ready

Such a host never takes the place of one that works: the launch hook gives it up, and the group launches another. While
the cause stays, that one fails too, and each is billed for the time it was there. [The alarm](#alarms)
`RunnerdHostsBelowSize-<group>` fires after 20 minutes if the pool is short of a host.

**The group's activity** says how the launch ended:

```bash
aws autoscaling describe-scaling-activities --auto-scaling-group-name <group> \
  --query 'Activities[].[StartTime, StatusCode, Description, StatusMessage]' --output text
```

| The launch is `Cancelled`, and the message ends with | What happened |
|---|---|
| `was abandoned: Heartbeat Timeout` | The ready script never ran, and the hook timed out 1800 seconds after the launch. The bootstrap failed, in Puppet, in something that it needs or in your `post_runcmd`, or the host died |
| `was abandoned: Lifecycle Action Completed with ABANDON Result` | The ready script gave up: the bootstrap was done, and a slot's runner didn't listen in 1200 seconds. Or somebody gave the launch up by hand |

**The bootstrap's log** says why. [The pool's log group](#the-hosts-logs) has it, also once the host is gone:

```bash
aws logs filter-log-events --log-group-name /runnerd/<group> --log-stream-names <instance>/bootstrap/output \
  --filter-pattern '?ERROR ?"Error:"' --query 'events[].[message]' --output text
```

`The specified log stream does not exist` says that the host's CloudWatch agent never ran: the bootstrap failed before
it, for example in Puppet, or [the agent itself did](#when-the-agent-fails). Then the log is only on the host, which
stays until the hook times out. It answers over SSM, also in `Pending:Wait`:

```bash
aws ssm start-session --target <instance>
sudo grep -aE 'ERROR|Error: ' /var/log/cloud-init-output.log
```

A failed step of `ih-github runnerd-host` is a line `<step>: failed after <seconds> s, …`. The lines before it that have
a `|` after the command's name are the step's own output, with the reason. The bootstrap runs Puppet twice, and the
second run goes on from the step that failed. So a failure can be there twice, or once on a host that got ready all the
same, later by the first try. The lines that start with `runnerd-ready:` are the ready script's. The slots' are
runnerd's, in the stream `<instance>/system/syslog`, and in `journalctl -u runnerd` on the host.

A name in `packages` that apt doesn't know doesn't stop the bootstrap: the host gets ready without that package. Its log
has the warning `Failure when attempting to install packages: […]` with all of them, and `/var/log/cloud-init.log` on
the host says which one it was.

**Puppet writes the command's lines only when the command ends.** While a host builds or waits, the log ends with
Puppet's lines before it, on the host and in the log group. What the host does then is in the bucket and in the process
list: a lock under `locks/` says that some host builds, and `ps -ef | grep runner-slot-image` on a host that it is at
this step.

| What the step `get the slot image` failed with | What to do |
|---|---|
| `runnerd's slot-image for /etc/runnerd/image.json failed: it exited 1` | The image couldn't be built. The line `[runnerd-slot-image] build failed: …` before it has the reason, such as `package <name>: apt knows no package of that exact name`. Correct `runner_packages`, `runner_apt_repositories`, `runner_prepull_images` or `runner_disk_gb`, and apply |
| `<image> has no SHA-256 in its metadata to compare a download with`, or `What was downloaded from <image> isn't the image` | The object in the bucket is no good, and no host can replace it. Delete it: `aws s3 rm s3://<bucket>/images/<ID>.qcow2`. The next host builds the image again. If only one host says the second, look at that host's disk first |
| `Couldn't look for <image>`, `Couldn't ask for the lock <lock>` or `Couldn't download <image>`, with S3's status and error code | S3 refused, or didn't answer three times in a row. The host doesn't build then. Look at the way to S3, the bucket's policy and the host's role |
| `No other host published <image> in the 900 seconds that this one waits` | Other hosts had the lock all that time, and none finished. Look at those hosts |

#### When a slot can't be made

The step `make the slots` can fail with nothing wrong in your configuration:

```
[runnerd-3] build failed
MultipassError: multipass launch file:///…/slot-cache/slot.qcow2 --name runnerd-3 … launch failed: …
qemu-img: Could not open '…/vault/instances/runnerd-3/slot.qcow2': Permission denied
```

runnerd launches a host's slots at the same time, and Multipass runs `qemu-img` for each under an AppArmor profile of
one name. By the host's log, one launch can replace the profile of another before that one's `qemu-img` has opened its
file. 2 of some 35 hosts of the module's tests had it, and more runners on a host make it likelier. There is nothing to
correct in the pool:

- Puppet's second run makes the slots again, and the host is in service about 75 seconds later than another.
- If that run fails too, the host never gets ready. The launch hook ends it 1800 seconds after its launch, and the
  group launches another. To have that at once, [give the launch up by hand](#when-a-host-dies).

#### When the agent fails

A host whose CloudWatch agent can't be installed, or doesn't stay up, gets no slots: its Puppet run fails before
`ih-github runnerd-host`, and the bootstrap ends there. A host without its logs would be one whose failure nobody can
look into. The log group has nothing of it, the launch ends with `Heartbeat Timeout`, and the log on the host has
`Exec[runnerd-host]: Skipping because of failed dependencies` after one of these:

| The log on the host | What to do |
|---|---|
| `Package[amazon-cloudwatch-agent]/ensure: change from 'purged' to 'present' failed` | apt couldn't install the agent. Its reason is in the lines before: look at the package's repository, and at the way to it |
| `Exec[cloudwatch-agent-up]/returns:` with `The agent doesn't stay up, or not with /etc/aws/amazon-cloudwatch-agent.json`, `The agent didn't take /etc/aws/amazon-cloudwatch-agent.json`, `The agent didn't restart` or `systemd didn't read its units again` | The agent is installed, and doesn't run as it should. The end of its unit's journal follows, with the reason. `/opt/aws/amazon-cloudwatch-agent/logs/amazon-cloudwatch-agent.log` has more |

An agent that runs and can't send, because it can't reach CloudWatch Logs, is no failure: it tries again, and the host
gets ready. Its log on the host says so.

#### When a host dies

A host can die by a Spot interruption or otherwise. The log group has what its agent sent until then. Of a host that
dies while it builds the image, that is everything up to `ih-github runnerd-host`, and `<instance>/system/syslog` with
Multipass's lines of the build. Nothing needs repair: S3 has no image until an upload is complete. What follows depends
on when it dies:

- **While the first host builds the slot image**, or in any other part of its start: the group doesn't see it. It checks
  a host's health only once the hook is completed, so the dead one stays `Pending:Wait` until the hook times out, 1800
  seconds after its launch. The group then launches another, which builds the image. In a pool of one host, that is no
  runner for some 40 minutes, and `RunnerdHostsBelowSize-<group>` fires. In a larger pool, another host that waits for
  the image takes the lock after its lease, 60 seconds at most, and builds.
- **In service**: the group sees it within a minute or two, and launches another at once. The activity says `taken out
  of service in response to an EC2 health check indicating it has been terminated or stopped`.

To see whether a host in `Pending:Wait` is dead, look at its state in EC2. To have it replaced at once, give its launch
up by hand. The group launched the next host about a minute later when this was tried:

```bash
aws autoscaling complete-lifecycle-action --auto-scaling-group-name <group> --instance-id <instance> \
  --lifecycle-hook-name ready --lifecycle-action-result ABANDON
```

Both hooks are part of the group (`initial_lifecycle_hook`), so they hold its first host too, and a destroy ends them
only with the group. Terraform gives such hooks to a new group only: see
[Upgrading to 9.0.0](upgrading.md#upgrading-to-900-runnerd-pools).

### How many runners the times allow

[The times of a start](#the-times-of-a-start) are for 3 runners per host. The hook's 1800 seconds and the alarm's 20
minutes are the same for any number, and the plan takes any number. Three slots took up to 85 seconds to make, about 28
each, and their runners up to 40 to listen, 13 each. With that for every runner more, and the slowest seen of every
other step:

| Above this many runners per host | |
|---|---|
| About 9 | A host that takes over from one that died at the end of its build isn't in service for over 20 minutes: the alarm fires, and the host goes into service after it |
| About 12 | A host that waits the whole 900 seconds for others, and then builds, needs over 1800 seconds to its heartbeat: the group ends it and launches another, which finds the image if any host has uploaded it |
| About 15 | An ordinary first build takes over 20 minutes too: the alarm fires for a new pool's first host |
| About 35 | The host that takes over from one that died needs over 1800 seconds to its heartbeat |
| About 40 | An ordinary first build does too. The next host finds the image that the first one uploaded |
| About 50 | A host that finds the image does too: the group launches one host after another, and each is billed |

This is an estimate, not a measurement: no host has made more than 3 slots yet. runnerd makes them at the same time, so
a larger type may make them faster. For more runners in all, take a smaller type, and so more hosts.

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
- **It waits for a host that isn't in service, too.** The launch hook holds such a host until it times out, 1800 seconds
  after the launch: one destroy took 27 minutes for its group. To have it at once, give the launch up while Terraform
  destroys the group, with [the command for a dead host](#when-a-host-dies). If the host then stays in
  `Terminating:Wait`, its bootstrap failed before Puppet had set up the drain. Complete that hook too, by the same
  command with `--lifecycle-hook-name drain --lifecycle-action-result CONTINUE`.

## The host's role

The role, `actions-runner-instance-<pool>` as in a mode-off pool, is the module's own, not the instance-profile
module's, which adds `ec2:DescribeTags` and Amazon Inspector's CIS session actions to every role it makes: a host gets
no Inspector CIS scans. It may:

- **sign the GitHub App's JWT:** `kms:Sign` on `github_app_kms_key_arn`, only with `kms:SigningAlgorithm`
  `RSASSA_PKCS1_V1_5_SHA_256` (RS256), the condition the Lambdas' roles have;
- **complete its own lifecycle actions**, its launch and its end: `autoscaling:CompleteLifecycleAction` and
  `autoscaling:RecordLifecycleActionHeartbeat` on its own group only;
- **share the slot image through the pool's bucket:** `s3:ListBucket` on [the bucket](#the-slot-image-bucket);
  `s3:GetObject`, `s3:PutObject` and `s3:AbortMultipartUpload` on `images/*`; `s3:GetObject`, `s3:PutObject` and
  `s3:DeleteObject` on `locks/*`. It can't delete an image, and the bucket's policy lets it write one only once;
- **write its logs to the pool's log group:** `logs:CreateLogStream` and `logs:PutLogEvents` on the streams of
  [the hosts' log group](#the-hosts-logs), and on no other group's;
- **use SSM:** AWS's managed policy `AmazonSSMManagedInstanceCore`, as in a mode-off pool.

Nothing else: it can't describe instances or groups, protect itself from scale-in, publish metrics, read a secret,
reach another bucket, or do anything else in CloudWatch: it can't read, delete or expire what is in its log group.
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

## The hosts' logs

A host has its logs on its own disk: the bootstrap's output, and the journal with runnerd's lines. It is a Spot
instance, and when the group ends it, the disk goes. That is worst for a host that never gets ready, and whose logs are
the only ones that say why.

So the pool has a CloudWatch log group for its hosts, `/runnerd/<group>`, with the Auto Scaling group's name. The
`runnerd_log_group` output has the log group's name. The Puppet role installs the CloudWatch agent on each host before
it makes the slots, and the agent ships five files, each into a stream that begins with the host's instance ID:

| Stream | File | What it has |
|---|---|---|
| `<instance>/bootstrap/output` | `/var/log/cloud-init-output.log` | The bootstrap's output from its first line on: the packages, Puppet, what `ih-github runnerd-host` said of each step, your `post_runcmd`, and the ready script |
| `<instance>/system/syslog` | `/var/log/syslog` | The journal's lines: runnerd's with the runners' own output, Multipass's, the drain's and the kernel's |
| `<instance>/auth/ssh` | `/var/log/auth.log` | What ran with `sudo`, and changes of users. A host takes no SSH |
| `<instance>/system/packages` | `/var/log/dpkg.log` | Each package's version, and when it came |
| `<instance>/cloudwatch/agent` | The agent's own log | What the agent couldn't read or send |

A host that fails before the agent runs has nothing in the group. An agent that runs and can't reach CloudWatch Logs
doesn't hold the host up: it tries again.

- **Retention:** `cloudwatch_log_group_retention`, 365 days by default, as for the Lambdas' log groups.
- **Encryption:** CloudWatch Logs' own, as for the Lambdas' log groups. There is no input for a KMS key.
- **It is there before the first host launches**, and `terraform destroy` deletes it after the last one ended, **with
  the logs in it**. To keep them, export them first.

**The contract with Puppet:**

- **The fact** `runnerd.cloudwatch_log_group` has the group's name, and `runnerd.aws_region` its region.
- **The grants** are `logs:CreateLogStream` and `logs:PutLogEvents`, on that group's streams only. The host can't create
  a log group or change its retention, so the CloudWatch agent's config must set no `retention_in_days`. The role can't
  publish a metric or read EC2's tags either, so the config must have no `metrics` section.
- **The streams' names are Puppet's.** The module makes none. Its test reads `<instance>/bootstrap/output`.
- **The version:** puppet-code 0.1.0-1build367, of 2026-12-30, is the first that ships the logs.

**Who can read them.** The logs name the jobs of every repository that runs on the pool, and have whatever your
`post_runcmd` prints. Whoever may read logs in the AWS account can read them, also someone who can't see those
repositories on GitHub. If that is too many people, allow reading logs on `/runnerd/*` only to the roles that need it.
Don't deny single actions to the others: CloudWatch Logs has several that return events, `logs:StartLiveTail` among
them, and a list of them is easily incomplete.

**A line isn't proof of what a host or a runner did:**

- **A job can put any text, in any amount, into its slot's lines.** It can't call CloudWatch Logs with the host's role,
  which its VM can't reach. But runnerd copies the runner's output from a file in the VM, which the job can write to,
  into the host's journal, and the agent ships that. Such a line starts with `[<slot>]` like the runner's own.
- **Every host of the pool can write into every stream of the group**, another host's too: IAM can't hold a host to a
  stream of its own. So a stream's name says which host should have written it, and doesn't prove it.

No host can delete a stream or an event.

## Alarms

Both go to the pool's SNS topic, like the mode-off alarms (`alarm_emails`, `alarm_topic_arns`).

- **`RunnerdNoListeningRunner-<group>`**: no runner of the pool listened for a job for ten minutes: the host is
  broken, or every slot is busy. record_metric counts the pool's online runners on GitHub every minute, with an
  installation token of the App, and publishes the idle ones as `GitHubRunners/IdleRunners`. The pool's runners carry
  its label, `installation_id:<installation_id output>`. The host's role can't publish a metric, so the count comes
  from outside the host. No data counts as no runner.
- **`RunnerdHostsBelowSize-<group>`**: fewer hosts in service than the group's size for twenty minutes: Spot had no
  capacity, or hosts fail their checks. Twenty, because a new pool's first host builds the slot image before it is in
  service, about 10 minutes after its launch with 3 runners per host ([The times of a start](#the-times-of-a-start)).
  With more than about 9, it [can fire](#how-many-runners-the-times-allow) for a host that is still starting. Only
  minutes with data count: a new group has none for the time before it was there, which must not fire the alarm. When
  a pool's runners are gone, `RunnerdNoListeningRunner` fires, with or without data.

A new pool has no listening runner until its first host is in service, so `RunnerdNoListeningRunner` fires once when
the pool is created, and again when a pool of one host loses that host after its image expired.

The mode-off pool's CPU, zero-in-service and stuck-launch alarms stay. The idle-runner scaling alarms, the
registration-gap, at-max, saturated and warm-pool alarms, and the alarms of the two Lambdas the mode doesn't create,
don't exist in runnerd mode.

## The host's Puppet role and facts

The module's user data runs Puppet with the role **`runnerd_host`**, through the
[cloud-init module](https://github.com/infrahouse/terraform-aws-cloud-init), as a mode-off pool runs `gha_runner`.
The role is [SEC-94](https://linear.app/infrahouse/issue/SEC-94)'s, in puppet-code. Its facts are in one structured
fact, `runnerd`, in `/etc/puppetlabs/facter/facts.d/custom.json`: `$facts['runnerd']['slots']` in Puppet. A slot is
a runner's VM.

| Fact | Type | Example | What it is |
|---|---|---|---|
| `runnerd.github_org_name` | string | `infrahouse` | The organization the runners register with: `github_org_name`. |
| `runnerd.github_app_id` | number | `5960297` | The GitHub App whose installation token registers the runners: `github_app_id`. |
| `runnerd.github_app_kms_key_arn` | string | `arn:aws:kms:us-west-1:…:key/…` | The KMS key that signs the App's JWT (RS256, `kms:Sign`): `github_app_kms_key_arn`. |
| `runnerd.labels` | list of strings | `["self-hosted", "Linux", "X64", "installation_id:6f1c…", "noble", "ci"]` | Every slot's runner labels: GitHub's three, which a just-in-time runner gets only if given them, the pool's own label, by which record_metric counts its runners, then `extra_labels`. |
| `runnerd.slots` | number | `3` | How many slots the host runs: the runners of a host that the module worked out, `runnerd_pool.runners_per_host`. |
| `runnerd.slot_vcpus` | number | `2` | Each slot's vCPUs: `runnerd.runner_vcpus`. |
| `runnerd.slot_memory_gb` | number | `4` | Each slot's memory, in GiB: `runnerd.runner_memory_gb`. |
| `runnerd.slot_disk_gb` | number | `30` | Each slot's disk, in GB: `runnerd.runner_disk_gb`. |
| `runnerd.slot_image_bucket` | string | `runnerd-slot-images-2026…` | The pool's bucket for the slot image, under `images/`, and its lock, under `locks/`. |
| `runnerd.packages` | list of strings | `["golang"]` | Debian packages for the slots: `runnerd.runner_packages`, as runnerd's `packages`. |
| `runnerd.apt_repositories` | list of objects | `[{"name": "example", …}]` | apt repositories for the slots: `runnerd.runner_apt_repositories`, as runnerd's `apt_repositories`, each with its six keys. |
| `runnerd.prepull_images` | list of strings | `["postgres:18"]` | Images to pull into the slots: `runnerd.runner_prepull_images`, as runnerd's `prepull_images`. |
| `runnerd.termination_hook_name` | string | `drain` | The termination hook whose action the host completes, after heartbeats while its slots finish their jobs. |
| `runnerd.asg_name` | string | `actions-runner-runnerd-AbC123` | The host's group, for its lifecycle actions. The role can't look it up. |
| `runnerd.aws_region` | string | `us-west-1` | The region of the group, of the KMS key's calls and of the log group. |
| `runnerd.cloudwatch_log_group` | string | `/runnerd/actions-runner-runnerd-AbC123` | The log group for [the hosts' logs](#the-hosts-logs). |

The slots are named `runnerd-1` and up.

Besides `runnerd`, the cloud-init module sets `puppet_role` (`runnerd_host`) and `puppet_environment`
(`environment`), and the module sets `instance_role_name`, which Puppet doesn't need: a new instance role changes the
user data, so the hosts roll.

What a mode-off pool's instances get and a host doesn't: the `registration_token_delivery`, `bootstrap_hookname` and
`deregistration_hookname` facts, the `aws_region:` and `aws_account:` labels, and the `gh`, `make` and
`python-is-python3` packages, which are for jobs, and jobs run in the slots. No fact names the `ready` hook: the user
data's own script completes it. A host has no Amazon Inspector exclusion tag, which its role couldn't remove.
