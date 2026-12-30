# The key of the alarms topic. CloudWatch publishes an alarm's notification as itself, so the key's policy must let it use
# the key. The AWS managed key for SNS, alias/aws/sns, doesn't, and nobody can change its policy: from 4.0.0 to 9.0.0 the
# topic had that key, and every notification of the module's alarms was lost (issue #135).
#
# Not infrahouse/key/aws: it lets IAM principals use a key, not an AWS service.
resource "aws_kms_key" "alarms" {
  description         = "Encrypts the alarms topic of the actions-runner pool ${random_string.asg_name.result}"
  enable_key_rotation = true
  # The shortest that KMS takes. Only the topic uses the key, for messages on their way to its subscribers, and a destroy
  # deletes the topic first: a longer window would keep nothing that anybody could still read.
  deletion_window_in_days = 7
  policy                  = data.aws_iam_policy_document.alarms_key.json
  tags                    = local.default_module_tags
}

# Named from <pool> (locals.tf), not from the Auto Scaling group, whose name can change during the pool's life.
resource "aws_kms_alias" "alarms" {
  name          = "alias/actions-runner-alarms-${random_string.asg_name.result}"
  target_key_id = aws_kms_key.alarms.key_id
}

data "aws_iam_policy_document" "alarms_key" {
  # The account's IAM policies say who administers the key, and which other principals of the account may use it.
  statement {
    sid       = "AccountAdministersTheKey"
    actions   = ["kms:*"]
    resources = ["*"]
    principals {
      type = "AWS"
      identifiers = [
        "arn:${data.aws_partition.current.partition}:iam::${data.aws_caller_identity.current.account_id}:root"
      ]
    }
    # The principal says the same already. Written out, it is the constraint that Checkov wants on such a grant
    # (CKV_AWS_109, CKV_AWS_111).
    condition {
      test     = "StringEquals"
      variable = "kms:CallerAccount"
      values   = [data.aws_caller_identity.current.account_id]
    }
  }

  # What a publisher needs on an encrypted topic's key, for alarms of this account and region only: CloudWatch acts for
  # every AWS account.
  statement {
    sid       = "AlarmsPublishToTheTopic"
    actions   = ["kms:Decrypt", "kms:GenerateDataKey*"]
    resources = ["*"]
    principals {
      type        = "Service"
      identifiers = ["cloudwatch.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [data.aws_caller_identity.current.account_id]
    }
    condition {
      test     = "ArnLike"
      variable = "aws:SourceArn"
      values = [join(":", [
        "arn",
        data.aws_partition.current.partition,
        "cloudwatch",
        data.aws_region.current.region,
        data.aws_caller_identity.current.account_id,
        "alarm",
        "*",
      ])]
    }
  }
}

resource "aws_sns_topic" "alarms" {
  name              = "${aws_autoscaling_group.actions-runner.name}-alarms"
  kms_master_key_id = aws_kms_key.alarms.arn
  tags              = local.default_module_tags
}

resource "aws_sns_topic_subscription" "alarm_emails" {
  for_each  = toset(var.alarm_emails)
  topic_arn = aws_sns_topic.alarms.arn
  protocol  = "email"
  endpoint  = each.value
}
