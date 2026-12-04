data "aws_availability_zones" "available" {
  state = "available"
}

data "aws_caller_identity" "current" {}
data "aws_partition" "current" {}

# A caller's own grants for the instance role, passed in extra_instance_profile_permissions. One overlaps the
# registration-token secrets (their prefix is GH-reg-token-<suffix>), which the module's Deny must still refuse;
# the module must keep the other.
data "aws_iam_policy_document" "caller_grants" {
  statement {
    actions = [
      "secretsmanager:DeleteSecret",
      "secretsmanager:GetSecretValue",
    ]
    resources = [
      format(
        "arn:%s:secretsmanager:*:%s:secret:GH-reg-token-*",
        data.aws_partition.current.partition,
        data.aws_caller_identity.current.account_id,
      )
    ]
  }
  statement {
    actions = ["ssm:GetParameter"]
    resources = [
      format(
        "arn:%s:ssm:*:%s:parameter/actions-runner-test/caller-grant",
        data.aws_partition.current.partition,
        data.aws_caller_identity.current.account_id,
      )
    ]
  }
}
