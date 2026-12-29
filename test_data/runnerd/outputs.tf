output "autoscaling_group_name" {
  description = "Name of the pool's Auto Scaling group."
  value       = module.actions-runner.autoscaling_group_name
}

output "installation_id" {
  description = "The pool's unique id, in its runners' label installation_id:<id>."
  value       = module.actions-runner.installation_id
}

output "runner_role_arn" {
  description = "ARN of the host's role."
  value       = module.actions-runner.runner_role_arn
}

output "registration_token_secret_prefix" {
  description = "The name prefix of the registration-token secrets the host's role is denied."
  value       = module.actions-runner.registration_token_secret_prefix
}

output "registration_lambda_name" {
  description = "Name of the registration Lambda: null in runnerd mode."
  value       = module.actions-runner.registration_lambda_name
}

output "deregistration_lambda_name" {
  description = "Name of the deregistration Lambda: null in runnerd mode."
  value       = module.actions-runner.deregistration_lambda_name
}

output "record_metric_lambda_name" {
  description = "Name of the record_metric Lambda, which counts the pool's listening runners."
  value       = module.actions-runner.record_metric_lambda_name
}

output "alarm_topic_arn" {
  description = "ARN of the pool's alarm topic."
  value       = module.actions-runner.alarm_topic_arn
}

output "runnerd_log_group" {
  description = "CloudWatch log group for the hosts' logs."
  value       = module.actions-runner.runnerd_log_group
}

output "runnerd_pool" {
  description = "What the module worked out: the hosts, the runners of each and in all, and a host's root volume."
  value       = module.actions-runner.runnerd_pool
}
