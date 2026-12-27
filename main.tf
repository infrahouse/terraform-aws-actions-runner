# Not attached to any role; kept as it was for a pool with the mode off.
resource "aws_iam_policy" "required" {
  count  = var.enable_runnerd ? 0 : 1
  policy = data.aws_iam_policy_document.required_permissions.json
}

resource "random_string" "profile-suffix" {
  length  = 12
  special = false
}

resource "random_uuid" "installation-id" {
}

# The mode-off pool's instance role. instance-profile adds ec2:DescribeTags and Amazon Inspector's CIS session actions
# to every role it makes, and has no input to leave them out, so a runnerd host's role is made in runnerd.tf instead.
module "instance-profile" {
  count        = var.enable_runnerd ? 0 : 1
  source       = "registry.infrahouse.com/infrahouse/instance-profile/aws"
  version      = "2.0.0"
  permissions  = data.aws_iam_policy_document.required_permissions.json
  profile_name = "actions-runner-${random_string.profile-suffix.result}"
  role_name    = local.instance_role_name
  extra_policies = merge(
    {
      ssm : data.aws_iam_policy.ssm.arn
    },
    var.extra_policies
  )
}

# The gha_runner role's user data: one runner per instance. runnerd mode's is module.runnerd_userdata (runnerd.tf).
module "userdata" {
  count   = var.enable_runnerd ? 0 : 1
  source  = "registry.infrahouse.com/infrahouse/cloud-init/aws"
  version = "2.4.1"

  environment              = var.environment
  role                     = "gha_runner"
  puppet_debug_logging     = var.puppet_debug_logging
  puppet_environmentpath   = var.puppet_environmentpath
  puppet_hiera_config_path = var.puppet_hiera_config_path
  puppet_module_path       = var.puppet_module_path
  puppet_root_directory    = var.puppet_root_directory
  puppet_manifest          = var.puppet_manifest
  ubuntu_codename          = var.ubuntu_codename
  gzip_userdata            = var.gzip_userdata
  packages = concat(
    var.packages,
    [
      "gh",
      "make",
      "python-is-python3",
    ]
  )
  extra_files = var.extra_files
  extra_repos = var.extra_repos
  custom_facts = {
    labels : concat(
      [
        "aws_region:${data.aws_region.current.name}",
        "aws_account:${data.aws_caller_identity.current.account_id}",
        "installation_id:${random_uuid.installation-id.result}",
      ],
      var.extra_labels
    )
    # SEC-46: the registration Lambda delivers the registration token over SSM, encrypted to a key the
    # instance makes for that delivery, and Puppet registers with it (puppet-code's
    # profile::github_runner::register). The fact registration_token_secret_prefix, which pointed Puppet at
    # a secret with the token, is no longer set: the instance role can't read such a secret any more.
    registration_token_delivery : "ssm"
    bootstrap_hookname : local.bootstrap_hookname
    deregistration_hookname : local.deregistration_hookname
    # Also what makes replacing the instance role roll the runners: the instance profile keeps its
    # name and ARN, so without this fact the launch template wouldn't change. Running instances keep
    # the old role's credentials, and AWS says a role swapped into an instance profile can take up
    # to an hour to reach them, by when the old role is deleted. A new user data makes a new launch
    # template version, and the ASG's instance refresh replaces the runners. The ASG depends on the
    # instance profile, so the refresh starts only after the profile holds the new role.
    instance_role_name : local.instance_role_name
  }
  # Signal the bootstrap lifecycle hook from the cloud-init wrapper so that any failure in the
  # runcmd chain (puppet, package installs, consumer post_runcmd) results in ABANDON rather than
  # a false CONTINUE. See https://github.com/infrahouse/terraform-aws-actions-runner/issues/86
  lifecycle_hook_name = local.bootstrap_hookname
  # The un-exclude must be the last thing to run: post_runcmd is executed before
  # the bootstrap script signals the hook with CONTINUE, so Inspector only ever
  # sees an instance that has finished patching itself.
  post_runcmd = concat(
    var.post_runcmd,
    [local.inspector_unexclude_cmd],
  )
}


# A runnerd host takes no SSH key: its security group has no inbound rule, and SSM reaches it.
resource "tls_private_key" "actions-runner" {
  count     = var.enable_runnerd ? 0 : 1
  algorithm = "RSA"
}

resource "aws_key_pair" "actions-runner" {
  count           = var.enable_runnerd ? 0 : 1
  key_name_prefix = "actions-runner-generated-"
  public_key      = tls_private_key.actions-runner[0].public_key_openssh
  tags            = local.default_module_tags
}

resource "aws_launch_template" "actions-runner" {
  # checkov:skip=CKV_AWS_341: a runnerd host's hop limit is 1. A mode-off pool keeps the image's default, as it always
  # has (SEC-95 leaves it out of scope); Checkov can't tell the modes apart and reads the conditional as above 1.
  name_prefix   = "actions-runner-"
  instance_type = var.instance_type
  key_name = var.enable_runnerd ? null : (
    var.keypair_name == null ? aws_key_pair.actions-runner[0].key_name : var.keypair_name
  )
  image_id = local.ami_id
  iam_instance_profile {
    arn = local.instance_profile_arn
  }
  block_device_mappings {
    device_name = data.aws_ami.selected.root_device_name
    ebs {
      volume_size           = var.enable_runnerd ? local.runnerd_root_volume_gb : var.root_volume_size
      volume_type           = var.enable_runnerd ? "gp3" : null
      delete_on_termination = true
      encrypted             = true
    }
  }
  metadata_options {
    http_tokens   = "required"
    http_endpoint = "enabled"
    # A runnerd host's metadata, and so its role, is for the host only: a packet forwarded from a slot is one hop
    # further. A mode-off pool keeps the image's default.
    http_put_response_hop_limit = var.enable_runnerd ? 1 : null
  }
  # Each job's VM runs in KVM on the host, nested in the EC2 instance.
  dynamic "cpu_options" {
    for_each = var.enable_runnerd ? [1] : []
    content {
      nested_virtualization = "enabled"
    }
  }
  user_data = var.enable_runnerd ? one(module.runnerd_userdata[*].userdata) : one(module.userdata[*].userdata)
  vpc_security_group_ids = [
    aws_security_group.actions-runner.id
  ]
  tags = local.default_module_tags
  tag_specifications {
    resource_type = "volume"
    tags = merge(
      data.aws_default_tags.provider.tags,
      local.default_module_tags
    )
  }
  tag_specifications {
    resource_type = "network-interface"
    tags = merge(
      data.aws_default_tags.provider.tags,
      local.default_module_tags
    )
  }

}

resource "random_string" "asg_name" {
  length  = 6
  special = false
}

resource "random_string" "reg_token_suffix" {
  length  = 6
  special = false
}

locals {
  # A runnerd pool's group has a name that doesn't depend on the launch template, so the host's user data can name
  # it: the host completes its own lifecycle actions, and its role may not look its group up.
  mode_off_asg_name = "${aws_launch_template.actions-runner.name}-${random_string.asg_name.result}"
  asg_name          = var.enable_runnerd ? local.runnerd_asg_name : local.mode_off_asg_name
}

resource "aws_autoscaling_group" "actions-runner" {
  name = local.asg_name
  # A runnerd pool is a fixed number of hosts. Its max leaves room for as many again, so that a replacement, by
  # an instance refresh or at the maximum lifetime, launches the new host before the old one ends (the instance
  # maintenance policy below).
  min_size                  = local.asg_min
  max_size                  = local.asg_max
  desired_capacity          = var.enable_runnerd ? local.runnerd_hosts : null
  vpc_zone_identifier       = var.subnet_ids
  max_instance_lifetime     = var.max_instance_lifetime_days * 24 * 3600
  health_check_grace_period = 0
  # A runnerd pool doesn't wait: a Spot shortage at apply would fail it and taint the group. The alarm on hosts in
  # service tells when the group has fewer than its size.
  wait_for_capacity_timeout = var.enable_runnerd ? "0" : "15m"
  # No default_instance_warmup: without one, the group's warmup is the grace period above, 0. A runnerd host is in
  # service only once its runners listen (the launch hook below), so a replacement ends the old host right then.

  # Group metrics are not emitted to CloudWatch by default; enabling here
  # makes the alarms in cloudwatch.tf and the dashboard widgets actually
  # receive data. 1-minute granularity is free.
  metrics_granularity = "1Minute"
  enabled_metrics = [
    "GroupMinSize",
    "GroupMaxSize",
    "GroupDesiredCapacity",
    "GroupInServiceInstances",
    "GroupPendingInstances",
    "GroupStandbyInstances",
    "GroupTerminatingInstances",
    "GroupTotalInstances",
    "WarmPoolDesiredCapacity",
    "WarmPoolWarmedCapacity",
    "WarmPoolPendingCapacity",
    "WarmPoolTerminatingCapacity",
    "WarmPoolTotalCapacity",
    "GroupAndWarmPoolDesiredCapacity",
    "GroupAndWarmPoolTotalCapacity",
  ]
  dynamic "launch_template" {
    for_each = local.mixed_instances_policy_enabled ? [] : [1]
    content {
      id      = aws_launch_template.actions-runner.id
      version = aws_launch_template.actions-runner.latest_version
    }
  }

  # A runnerd pool is all Spot: no On-Demand base, none above it, and never an On-Demand fallback. Its types, each
  # with nested virtualization and room for a host's runners, give Spot more pools to launch from.
  dynamic "mixed_instances_policy" {
    for_each = local.mixed_instances_policy_enabled ? [1] : []
    content {
      instances_distribution {
        on_demand_base_capacity                  = var.enable_runnerd ? 0 : var.on_demand_base_capacity
        on_demand_percentage_above_base_capacity = 0
        spot_allocation_strategy                 = var.enable_runnerd ? "price-capacity-optimized" : null
      }
      launch_template {
        launch_template_specification {
          launch_template_id = aws_launch_template.actions-runner.id
          version            = aws_launch_template.actions-runner.latest_version
        }
        dynamic "override" {
          for_each = var.enable_runnerd ? local.runnerd_instance_types : []
          content {
            instance_type = override.value
          }
        }
      }
    }
  }

  # Hooks that are there before the first instance launches. A runnerd host registers its own runners, so its pool has
  # neither the registration nor the bootstrap hook, but these two:
  #   ready  A new host completes it once every slot's runner has listened (files/runnerd-ready.sh.tftpl). ABANDON: a
  #          host whose runners never listen is replaced, and never takes the place of one that works.
  #   drain  A host holds its end by heartbeats while its slots finish their jobs. It is here and not a resource of
  #          its own, as the mode-off pool's is, because a destroy would delete that one before the group ends its
  #          last hosts, which then wouldn't drain.
  # One attribute a line: tests/test_lambdas.py reads the registration hook's heartbeat_timeout after its name.
  dynamic "initial_lifecycle_hook" {
    for_each = var.enable_runnerd ? [
      {
        name                 = local.runnerd_launch_hookname
        heartbeat_timeout    = local.runnerd_launch_hook_timeout
        lifecycle_transition = "autoscaling:EC2_INSTANCE_LAUNCHING"
        default_result       = "ABANDON"
      },
      {
        # AWS ends an action after 100 heartbeat timeouts or 48 hours, whichever is shorter, so 1800 s allows the 48
        # hours. A host that dies without completing the action misses a heartbeat and ends 1800 s later. For a
        # termination, both results end the instance; CONTINUE says the host is done.
        name                 = local.runnerd_termination_hookname
        heartbeat_timeout    = 1800
        lifecycle_transition = "autoscaling:EC2_INSTANCE_TERMINATING"
        default_result       = "CONTINUE"
      },
      ] : [
      {
        name                 = local.registration_hookname
        heartbeat_timeout    = 300
        lifecycle_transition = "autoscaling:EC2_INSTANCE_LAUNCHING"
        default_result       = "ABANDON"
      },
      {
        name                 = local.bootstrap_hookname
        heartbeat_timeout    = 1200
        lifecycle_transition = "autoscaling:EC2_INSTANCE_LAUNCHING"
        default_result       = "ABANDON"
      },
    ]
    content {
      lifecycle_transition = initial_lifecycle_hook.value.lifecycle_transition
      name                 = initial_lifecycle_hook.value.name
      heartbeat_timeout    = initial_lifecycle_hook.value.heartbeat_timeout
      default_result       = initial_lifecycle_hook.value.default_result
    }
  }

  # Launch before terminating: a replacement at the maximum lifetime, or after a failed health check, launches the
  # new runnerd host first, and the old one ends after the new one's runners listen. A Spot interruption doesn't wait.
  dynamic "instance_maintenance_policy" {
    for_each = var.enable_runnerd ? [1] : []
    content {
      min_healthy_percentage = 100
      max_healthy_percentage = 200
    }
  }

  instance_refresh {
    strategy = "Rolling"
    preferences {
      min_healthy_percentage = 100
      # In an instance refresh too, a runnerd host's replacement launches before the host ends.
      max_healthy_percentage = var.enable_runnerd ? 200 : null
      # A runner protects itself from scale-in for the length of every job (gha_prerun.sh sets the
      # protection, gha_postrun.sh lifts it). With the provider's default, Ignore, a refresh leaves
      # such a runner out until the protection is lifted, and if it ends first, it ends Successful
      # with the runner still on the old launch template version. That is what happens when a job
      # on the pool's own runner applies the change. Wait lets the job finish and replaces the
      # runner once the protection is lifted; AWS waits one hour, then fails the refresh. Refresh
      # would terminate runners in the middle of long jobs. See issue #112.
      scale_in_protected_instances = "Wait"
    }
  }

  dynamic "warm_pool" {
    for_each = local.warm_pool_enabled ? [1] : []
    content {
      pool_state                  = "Hibernated"
      min_size                    = local.warm_pool_min
      max_group_prepared_capacity = local.warm_pool_max
      instance_reuse_policy {
        reuse_on_scale_in = false
      }
    }
  }
  tag {
    key                 = "Name"
    propagate_at_launch = true
    value               = "actions-runner"
  }

  dynamic "tag" {
    for_each = var.enable_runnerd ? [] : [one(module.registration[*].lambda_name)]
    content {
      key                 = "lambda_name"
      propagate_at_launch = true
      value               = tag.value
    }
  }

  tag {
    key                 = "module_version"
    propagate_at_launch = true
    value               = local.module_version
  }

  # Removed by local.inspector_unexclude_cmd once the instance has converged. A runnerd host's role can't remove
  # it, so the host isn't excluded.
  dynamic "tag" {
    for_each = var.enable_runnerd ? [] : ["bootstrapping"]
    content {
      key                 = local.inspector_exclusion_tag
      propagate_at_launch = true
      value               = tag.value
    }
  }

  dynamic "tag" {
    for_each = merge(
      local.default_module_tags,
      data.aws_default_tags.provider.tags
    )
    content {
      key                 = tag.key
      propagate_at_launch = true
      value               = tag.value
    }
  }
  lifecycle {
    precondition {
      condition = local.warm_pool_enabled ? (
        var.root_volume_size >= local.instance_memory_gb + local.hibernation_volume_overhead_gb
      ) : true
      error_message = <<-EOT
        Warm pool uses hibernation, which requires root_volume_size to be at least
        as large as the instance RAM plus some overhead.
        Instance type ${var.instance_type} has ${local.instance_memory_gb} GB RAM,
        but root_volume_size is only ${var.root_volume_size} GB.
        Set root_volume_size to at least ${local.instance_memory_gb + local.hibernation_volume_overhead_gb} GB.
      EOT
    }
  }
  # The instances get their role's grants, and the way out to the network, from their first boot. A destroy goes the
  # other way: the last runnerd hosts still have both while they drain, to reach GitHub and complete their hook.
  depends_on = [
    module.instance-profile,
    aws_iam_role_policy_attachment.runnerd,
    aws_iam_role_policy_attachment.runnerd_ssm,
    aws_vpc_security_group_egress_rule.default,
  ]
  timeouts {
    delete = "30m"
  }
}


# The mode-off pool's termination hook. A runnerd pool's is one of the group's initial_lifecycle_hooks.
resource "aws_autoscaling_lifecycle_hook" "terminating" {
  count                  = var.enable_runnerd ? 0 : 1
  name                   = local.deregistration_hookname
  autoscaling_group_name = aws_autoscaling_group.actions-runner.name
  lifecycle_transition   = "autoscaling:EC2_INSTANCE_TERMINATING"
  # Short per-call timeout; the on-host heartbeater extends it every 10 min
  # while a job is still running. See .claude/plans/warm-pool-protection-race.md.
  heartbeat_timeout = 1800
  default_result    = "ABANDON"
}
