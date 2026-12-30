# The log group of a runnerd pool's hosts (SEC-95). A host is a Spot instance: when the group ends it, its disk goes,
# and with it the bootstrap's output and the journal. That is worst for a host that never got ready, which the launch
# hook abandons. The module gives the group, the host's grant to write to it (runnerd.tf) and its name in the runnerd
# fact. Puppet's runnerd_host role installs the CloudWatch agent, which ships the logs (docs/runnerd.md, "The hosts'
# logs").
#
# In runnerd mode only: a pool with the mode off has no such group.

# The role's policy and the user data read this resource, and the Auto Scaling group waits for both. So the log group
# is there before the first host launches, and a destroy deletes it after the last one ended: a host that drains still
# writes.
#
# A destroy takes the group with its events, as it takes the Lambdas' log groups. No host can bring it back: its role
# may not create a log group.
resource "aws_cloudwatch_log_group" "this" {
  # checkov:skip=CKV_AWS_158: CloudWatch Logs encrypts the group with its own key, as it does the Lambdas' log groups.
  # InfraHouse's standard for application logs is AWS's keys, and a KMS key here would need a policy for the service.
  count             = var.enable_runnerd ? 1 : 0
  name              = "/runnerd/${local.runnerd_asg_name}"
  retention_in_days = var.cloudwatch_log_group_retention
  tags              = local.default_module_tags
}
