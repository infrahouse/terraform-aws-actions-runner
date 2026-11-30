resource "aws_iam_policy" "required" {
  policy = data.aws_iam_policy_document.required_permissions.json
}

resource "random_string" "profile-suffix" {
  length  = 12
  special = false
}

resource "random_uuid" "installation-id" {
}

module "instance-profile" {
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

module "userdata" {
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


resource "tls_private_key" "actions-runner" {
  algorithm = "RSA"
}

resource "aws_key_pair" "actions-runner" {
  key_name_prefix = "actions-runner-generated-"
  public_key      = tls_private_key.actions-runner.public_key_openssh
  tags            = local.default_module_tags
}

resource "aws_launch_template" "actions-runner" {
  name_prefix   = "actions-runner-"
  instance_type = var.instance_type
  key_name      = var.keypair_name == null ? aws_key_pair.actions-runner.key_name : var.keypair_name
  image_id      = local.ami_id
  iam_instance_profile {
    arn = module.instance-profile.instance_profile_arn
  }
  block_device_mappings {
    device_name = data.aws_ami.selected.root_device_name
    ebs {
      volume_size           = var.root_volume_size
      delete_on_termination = true
      encrypted             = true
    }
  }
  metadata_options {
    http_tokens   = "required"
    http_endpoint = "enabled"
  }
  user_data = module.userdata.userdata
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
  asg_name = "${aws_launch_template.actions-runner.name}-${random_string.asg_name.result}"
}

resource "aws_autoscaling_group" "actions-runner" {
  name                      = local.asg_name
  min_size                  = var.asg_min_size == null ? length(var.subnet_ids) : var.asg_min_size
  max_size                  = local.asg_max
  vpc_zone_identifier       = var.subnet_ids
  max_instance_lifetime     = var.max_instance_lifetime_days * 24 * 3600
  health_check_grace_period = 0
  wait_for_capacity_timeout = "15m"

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
    for_each = var.on_demand_base_capacity == null ? [1] : []
    content {
      id      = aws_launch_template.actions-runner.id
      version = aws_launch_template.actions-runner.latest_version
    }
  }

  dynamic "mixed_instances_policy" {
    for_each = var.on_demand_base_capacity == null ? [] : [1]
    content {
      instances_distribution {
        on_demand_base_capacity                  = var.on_demand_base_capacity
        on_demand_percentage_above_base_capacity = 0
      }
      launch_template {
        launch_template_specification {
          launch_template_id = aws_launch_template.actions-runner.id
          version            = aws_launch_template.actions-runner.latest_version
        }
      }
    }
  }

  initial_lifecycle_hook {
    lifecycle_transition = "autoscaling:EC2_INSTANCE_LAUNCHING"
    name                 = local.registration_hookname
    heartbeat_timeout    = 300
    default_result       = "ABANDON"
  }

  initial_lifecycle_hook {
    lifecycle_transition = "autoscaling:EC2_INSTANCE_LAUNCHING"
    name                 = local.bootstrap_hookname
    heartbeat_timeout    = 1200
    default_result       = "ABANDON"
  }

  instance_refresh {
    strategy = "Rolling"
    preferences {
      min_healthy_percentage = 100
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
    for_each = var.on_demand_base_capacity == null ? [1] : []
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

  tag {
    key                 = "lambda_name"
    propagate_at_launch = true
    value               = module.registration.lambda_name
  }

  tag {
    key                 = "module_version"
    propagate_at_launch = true
    value               = local.module_version
  }

  # Removed by local.inspector_unexclude_cmd once the instance has converged.
  tag {
    key                 = local.inspector_exclusion_tag
    propagate_at_launch = true
    value               = "bootstrapping"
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
      condition     = var.on_demand_base_capacity != null ? true : var.root_volume_size >= local.instance_memory_gb + local.hibernation_volume_overhead_gb
      error_message = <<-EOT
        Warm pool uses hibernation, which requires root_volume_size to be at least
        as large as the instance RAM plus some overhead.
        Instance type ${var.instance_type} has ${local.instance_memory_gb} GB RAM,
        but root_volume_size is only ${var.root_volume_size} GB.
        Set root_volume_size to at least ${local.instance_memory_gb + local.hibernation_volume_overhead_gb} GB.
      EOT
    }
  }
  depends_on = [
    module.instance-profile
  ]
  timeouts {
    delete = "30m"
  }
}


resource "aws_autoscaling_lifecycle_hook" "terminating" {
  name                   = local.deregistration_hookname
  autoscaling_group_name = aws_autoscaling_group.actions-runner.name
  lifecycle_transition   = "autoscaling:EC2_INSTANCE_TERMINATING"
  # Short per-call timeout; the on-host heartbeater extends it every 10 min
  # while a job is still running. See .claude/plans/warm-pool-protection-race.md.
  heartbeat_timeout = 1800
  default_result    = "ABANDON"
}
