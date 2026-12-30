locals {
  module_version = "9.0.0"

  lts_codenames = ["noble"]

  module_marker = "infrahouse/actions-runner/aws"
  default_module_tags = merge(
    {
      environment : var.environment
      service : "actions-runner"
      account : data.aws_caller_identity.current.account_id
      created_by_module : local.module_marker
    },
    var.tags
  )
  ami_name_pattern = contains(local.lts_codenames, var.ubuntu_codename) ? (
    "ubuntu-pro-server/images/hvm-ssd-gp3/ubuntu-${var.ubuntu_codename}-*"
    ) : (
    "ubuntu/images/hvm-ssd-gp3/ubuntu-${var.ubuntu_codename}-*"
  )

  ami_id             = var.ami_id == null ? data.aws_ami.ubuntu.id : var.ami_id
  instance_memory_gb = ceil(data.aws_ec2_instance_type.this.memory_size / 1024.0)
  # Extra space on root volume for OS, packages, and swap beyond what hibernation needs for RAM
  hibernation_volume_overhead_gb = 10
  # A runnerd pool's group keeps the hosts the module works out (runnerd.tf), with room for as many again while it
  # replaces them.
  asg_min = var.enable_runnerd ? local.runnerd_hosts : (
    var.asg_min_size != null ? var.asg_min_size : length(var.subnet_ids)
  )
  asg_max = var.enable_runnerd ? 2 * local.runnerd_hosts : (
    var.asg_max_size != null ? var.asg_max_size : length(var.subnet_ids) + 1
  )
  # The group's shape. Mode off: a launch template and a warm pool, or Spot through a mixed instances policy when
  # on_demand_base_capacity is set. runnerd mode: Spot through the policy, no warm pool.
  mixed_instances_policy_enabled = var.enable_runnerd ? true : var.on_demand_base_capacity != null
  warm_pool_enabled              = !local.mixed_instances_policy_enabled
  warm_pool_max                  = var.warm_pool_max_size != null ? var.warm_pool_max_size : local.asg_max
  # +1 ensures at least one pre-warmed instance is always available during scale-out
  warm_pool_min = min(
    var.warm_pool_min_size != null ? var.warm_pool_min_size : var.idle_runners_target_count + 1,
    local.warm_pool_max
  )

  # Issue #109: every Lambda execution role is named actions-runner-lambda-<pool>-<function>-<suffix>,
  # so a policy can select this pool's Lambdas, or every pool's, by name pattern without also
  # selecting an instance role (those start with actions-runner-instance-).
  # <pool> is random_string.asg_name, the suffix of the ASG name. Unlike the ASG name, which embeds
  # the launch template's timestamped name, it doesn't change when the launch template is replaced.
  lambda_role_name_prefix = "actions-runner-lambda-${random_string.asg_name.result}-"
  # lambda-monitored accepts at most 38 characters, which AWS's 64-character role name limit leaves
  # after Terraform's 26-character suffix. The longest is 22 + 6 (pool) + 1 + 6 ("metric") + 1 = 36.
  registration_role_name_prefix   = "${local.lambda_role_name_prefix}reg-"
  deregistration_role_name_prefix = "${local.lambda_role_name_prefix}dereg-"
  record_metric_role_name_prefix  = "${local.lambda_role_name_prefix}metric-"

  # Issue #111: the instance role is named from the same <pool>, so a pool's roles read as a set and the
  # name is unique per pool without any input from the caller. The fixed prefix keeps it out of the
  # actions-runner-lambda-* namespace above. instance-profile uses it verbatim as the role name.
  instance_role_name = "actions-runner-instance-${random_string.asg_name.result}"

  registration_token_secret_prefix = "GH-reg-token-${random_string.reg_token_suffix.result}"
  registration_hookname            = "registration"
  deregistration_hookname          = "deregistration"
  bootstrap_hookname               = "bootstrap"

  # Inspector scans a new instance roughly 70-80 seconds into boot, minutes
  # before profile::github_runner finishes applying security upgrades. Without
  # this tag every launch reports vulnerabilities that are already fixed by the
  # time anyone reads the finding.
  inspector_exclusion_tag = "InspectorEc2Exclusion"

  # Runs from post_runcmd, which the cloud-init bootstrap script executes before
  # it signals the bootstrap lifecycle hook. A failure here trips that script's
  # ERR trap and the instance is ABANDONed, so an instance cannot reach service
  # while still excluded from scanning.
  inspector_unexclude_cmd = join(" ", [
    "aws ec2 delete-tags",
    "--region ${data.aws_region.current.name}",
    "--resources $(ec2metadata --instance-id)",
    "--tags Key=${local.inspector_exclusion_tag}",
  ])

  # SEC-95: runnerd mode. Its group's name doesn't depend on the launch template, so the host's user data can name it.
  runnerd_asg_name             = "actions-runner-runnerd-${random_string.asg_name.result}"
  runnerd_instance_types       = distinct(concat([var.instance_type], var.runnerd.extra_instance_types))
  runnerd_puppet_role          = "runnerd_host"
  runnerd_launch_hookname      = "ready"
  runnerd_termination_hookname = "drain"
  # The launch hook's time, in seconds, from the launch or from the ready script's heartbeat.
  # - From the launch to that heartbeat, the bootstrap: Puppet, which also installs Multipass, gets the slot image or
  #   builds it, and makes the slots. The longest that must succeed is a host that waits for other hosts' image as long
  #   as the Puppet role lets it, 900 s, and then builds it itself: about 1540 s on an m7i-flex.xlarge with 3 runners
  #   (docs/runnerd.md, "The times of a start"). Without a wait, a first host needed 521 s. Each runner more adds about
  #   28 s, so it holds up to about 12 on a host ("How many runners the times allow").
  # - From that heartbeat, the script's longest wait and every try to complete the hook (tests/test_runnerd_ready.py).
  #   Runners listened 40 s after that heartbeat at the latest; the wait allows for a slot whose first restore fails and
  #   is tried again.
  runnerd_launch_hook_timeout = 1800
  runnerd_ready_wait_seconds  = 1200
  runnerd_ready_poll_seconds  = 5
  runnerd_ready_retry_seconds = 10
  runnerd_ready_script        = "/usr/local/sbin/runnerd-ready"
  # How long the group may have fewer hosts in service than its size before the alarm says so, in minutes. More than
  # an ordinary first start takes: a new pool's first host, which builds the slot image, is in service about 10 min
  # after its launch, and a host that takes over from one that died at the end of its build after about 16 min. Both
  # are for 3 runners on a host. It holds up to about 15 for the first, and about 9 for the second.
  runnerd_hosts_below_size_minutes = 20
  # Memory an instance type keeps for the host itself, besides the runners': the OS, multipassd and each VM's overhead.
  # SEC-91's host ran 3 slots of 4 GB on 16 GB.
  runnerd_host_memory_reserve_mib = 2048
  # The runners share a host's vCPUs: at most this many runner vCPUs for each of the type's. Three runners of 2 vCPUs
  # on 4 is what has run.
  runnerd_runner_vcpus_per_host_vcpu = 2
  # A host's root volume, in GB: this much for the host itself, and for each runner its disk and this much beside it.
  runnerd_host_disk_gb          = 20
  runnerd_runner_disk_beside_gb = 5
  # The largest gp3 volume EC2 makes, in GB.
  runnerd_largest_volume_gb = 65536
  # Where the hosts keep the slot image and its lock in the pool's bucket (runnerd_bucket.tf).
  runnerd_images_prefix = "images/"
  runnerd_locks_prefix  = "locks/"
  # The GitHub App's JWT is RS256: the signing algorithm the Lambdas' roles, and a runnerd host's, may use.
  github_app_jwt_signing_algorithm = "RSASSA_PKCS1_V1_5_SHA_256"

  all_alarm_topic_arns = concat(
    [aws_sns_topic.alarms.arn],
    var.alarm_topic_arns,
  )
}
