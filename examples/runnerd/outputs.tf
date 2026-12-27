output "autoscaling_group_name" {
  description = "Name of the hosts' Auto Scaling Group."
  value       = module.actions_runner.autoscaling_group_name
}

output "runner_role_arn" {
  description = "ARN of the hosts' role. It may sign as the GitHub App; grant it nothing else."
  value       = module.actions_runner.runner_role_arn
}

output "runnerd_log_group" {
  description = "CloudWatch log group for the hosts' logs."
  value       = module.actions_runner.runnerd_log_group
}

output "runnerd_pool" {
  description = "What the module worked out: the hosts, the runners of each and in all, and a host's root volume."
  value       = module.actions_runner.runnerd_pool
}

output "installation_id" {
  description = "The pool's id. Its runners carry the label installation_id:<id>."
  value       = module.actions_runner.installation_id
}

output "alarm_topic_arn" {
  description = "ARN of the SNS topic the pool's alarms go to. Subscribe more endpoints to it."
  value       = module.actions_runner.alarm_topic_arn
}

output "dashboard_url" {
  description = "URL of the pool's CloudWatch dashboard."
  value       = module.actions_runner.dashboard_url
}
