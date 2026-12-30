output "runner_role_arn" {
  description = "ARN of the runner instance role, the role the runner EC2 instances use, or the runnerd hosts."
  value       = local.instance_role_arn
}

output "runner_role_name" {
  description = <<-EOT
    Name of the runner instance role: actions-runner-instance-<pool>, with the same <pool> as
    lambda_role_name_prefix. It never matches actions-runner-lambda-*, the prefix of the module's Lambda roles.
  EOT
  value       = local.instance_role_name_created
}

output "lambda_role_name_prefix" {
  description = <<-EOT
    Name prefix shared by this pool's three Lambda execution roles: actions-runner-lambda-<pool>-.
    Each role is named <prefix><function>-<suffix>, where <function> is reg, dereg or metric.
    <pool> stays the same for the life of the pool. Every pool's Lambda roles match actions-runner-lambda-*.
  EOT
  value       = local.lambda_role_name_prefix
}

output "lambda_role_arn_pattern" {
  description = <<-EOT
    ARN pattern that matches this pool's three Lambda execution roles and none of its other roles,
    e.g. for an ArnLike condition on aws:PrincipalArn:
    arn:<partition>:iam::<account>:role/actions-runner-lambda-<pool>-*
  EOT
  value = join("", [
    "arn:${data.aws_partition.current.partition}:iam::${data.aws_caller_identity.current.account_id}:role/",
    "${local.lambda_role_name_prefix}*",
  ])
}

output "autoscaling_group_name" {
  description = "Autoscaling group name."
  value       = aws_autoscaling_group.actions-runner.name
}

output "installation_id" {
  description = <<-EOT
    The pool's unique id. Each of its runners has the label installation_id:<id>, which tells them from the runners
    of other pools in the organization.
  EOT
  value       = random_uuid.installation-id.result
}

output "registration_token_secret_prefix" {
  description = <<-EOT
    Deprecated, to be removed in a major version. The name prefix of the runner registration-token secrets
    in AWS Secrets Manager that earlier versions of the module created. This version delivers the token over
    SSM and creates no secret; its Lambdas only delete secrets left over from before the upgrade.
  EOT
  value       = local.registration_token_secret_prefix
}

output "deregistration_log_group" {
  description = "CloudWatch log group name for the deregistration lambda. null in runnerd mode, which has none."
  value       = one(module.deregistration[*].log_group_name)
}

output "registration_lambda_name" {
  description = "Name of the runner_registration lambda function. null in runnerd mode, which has no such Lambda."
  value       = one(module.registration[*].lambda_name)
}

output "deregistration_lambda_name" {
  description = "Name of the runner_deregistration lambda function. null in runnerd mode, which has no such Lambda."
  value       = one(module.deregistration[*].lambda_name)
}

output "record_metric_lambda_name" {
  description = "Name of the record_metric lambda function."
  value       = module.record_metric.lambda_name
}

output "alarm_topic_arn" {
  description = "ARN of the SNS topic this module creates for alarm notifications. alarm_emails are subscribed to this topic; any ARNs passed in alarm_topic_arns receive the same alarms in addition to this one."
  value       = aws_sns_topic.alarms.arn
}

output "alarm_topic_kms_key_arn" {
  description = <<-EOT
    ARN of the KMS key that encrypts the alarm topic. CloudWatch alarms of this account and region can publish to the
    topic. A role of the account that publishes to it needs kms:GenerateDataKey* and kms:Decrypt on this key in its IAM
    policy, besides sns:Publish on the topic.
  EOT
  value       = aws_kms_key.alarms.arn
}

output "dashboard_name" {
  description = "Name of the CloudWatch dashboard the module creates for this runner pool."
  value       = aws_cloudwatch_dashboard.actions_runner.dashboard_name
}

output "dashboard_url" {
  description = "URL of the CloudWatch dashboard the module creates for this runner pool."
  value       = "https://${data.aws_region.current.name}.console.aws.amazon.com/cloudwatch/home?region=${data.aws_region.current.name}#dashboards:name=${aws_cloudwatch_dashboard.actions_runner.dashboard_name}"
}

output "runnerd_log_group" {
  description = <<-EOT
    CloudWatch log group for the logs of a runnerd pool's hosts: /runnerd/<autoscaling_group_name>. Each host's streams
    begin with its instance ID. null with enable_runnerd off.
  EOT
  value       = one(aws_cloudwatch_log_group.this[*].name)
}

output "runnerd_pool" {
  description = <<-EOT
    What the module worked out for a runnerd pool from runnerd.runners, a runner's size and the instance types:
    hosts (the group's size), runners_per_host, runners (in all: hosts times runners_per_host, which can be a few more
    than runnerd.runners) and root_volume_size (a host's root volume, in GB). null with enable_runnerd off.
  EOT
  value = var.enable_runnerd ? {
    hosts            = local.runnerd_hosts
    runners_per_host = local.runnerd_runners_per_host
    runners          = local.runnerd_hosts * local.runnerd_runners_per_host
    root_volume_size = local.runnerd_root_volume_gb
  } : null

  # EC2 would refuse every host that the group launches. Here, not in terraform_data.runnerd: the volume comes from what
  # EC2 reports of the instance types and the image, and a check there would hold the mode's other rules back until
  # Terraform has read that.
  precondition {
    condition     = var.enable_runnerd ? local.runnerd_root_volume_gb <= local.runnerd_largest_volume_gb : true
    error_message = <<-EOT
      runnerd.runner_disk_gb is too large: a host's runners, ${local.runnerd_runners_per_host} with
      ${var.runnerd.runner_disk_gb} GB each, need a root volume of ${local.runnerd_root_volume_gb} GB, and EC2's largest
      gp3 volume has ${local.runnerd_largest_volume_gb}.
      Set a smaller runnerd.runner_disk_gb. It is in GB, not in MB.
    EOT
  }
}
