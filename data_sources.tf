data "aws_caller_identity" "current" {}
data "aws_partition" "current" {}
data "aws_region" "current" {}
data "aws_default_tags" "provider" {}

data "aws_iam_policy_document" "required_permissions" {
  source_policy_documents = var.extra_instance_profile_permissions != null ? [var.extra_instance_profile_permissions] : []
  statement {
    actions = [
      "ec2:DescribeInstances",
      "autoscaling:DescribeAutoScalingInstances",
    ]
    resources = [
      "*"
    ]
  }
  statement {
    actions = [
      "autoscaling:CompleteLifecycleAction",
      "autoscaling:RecordLifecycleActionHeartbeat",
      "autoscaling:SetInstanceHealth",
      "autoscaling:SetInstanceProtection",
    ]
    resources = [
      join(
        ":",
        [
          "arn",
          "aws",
          "autoscaling",
          data.aws_region.current.name,
          data.aws_caller_identity.current.account_id,
          "autoScalingGroup",
          "*",
          "autoScalingGroupName/${local.asg_name}"
        ]
      )
    ]
  }
  # Lets an instance drop its own Inspector exclusion tag once it has converged.
  # Scoped both to instances this module created and to that single tag key, so
  # the role cannot strip arbitrary tags off arbitrary instances.
  statement {
    actions = [
      "ec2:DeleteTags",
    ]
    resources = [
      join(
        ":",
        [
          "arn",
          "aws",
          "ec2",
          data.aws_region.current.name,
          data.aws_caller_identity.current.account_id,
          "instance/*"
        ]
      )
    ]
    condition {
      test     = "StringEquals"
      variable = "aws:ResourceTag/created_by_module"
      values = [
        local.module_marker
      ]
    }
    condition {
      test     = "ForAllValues:StringEquals"
      variable = "aws:TagKeys"
      values = [
        local.inspector_exclusion_tag
      ]
    }
  }
  # No Secrets Manager grant (SEC-46): any job on a runner can use this role, and the registration
  # token reaches the instance over SSM, encrypted to a key only the instance holds.
  #
  # Nor may a caller's grant give the role the pool's registration-token secrets, which earlier module
  # versions created: an explicit Deny wins over an Allow in extra_instance_profile_permissions, merged
  # into this document, or in extra_policies, attached to the role. A caller statement with the same sid
  # can't replace it either: this document's statements override the source documents'.
  statement {
    sid       = "DenyRegistrationTokenSecrets"
    effect    = "Deny"
    actions   = ["secretsmanager:*"]
    resources = [local.registration_token_secrets_arn]
  }
}

locals {
  # The pool's registration-token secrets, which earlier module versions created: both instance roles deny them.
  registration_token_secrets_arn = format(
    "arn:%s:secretsmanager:*:*:secret:%s-*",
    data.aws_partition.current.partition,
    local.registration_token_secret_prefix,
  )
}

# Canonical's newest image for ubuntu_codename, which both modes boot when ami_id is left out. It has no count on
# ami_id: an image made in the same apply has an ID that the plan doesn't know yet.
data "aws_ami" "ubuntu" {
  most_recent = true

  filter {
    name   = "name"
    values = [local.ami_name_pattern]
  }

  filter {
    name   = "architecture"
    values = ["x86_64"]
  }

  filter {
    name   = "virtualization-type"
    values = ["hvm"]
  }

  filter {
    name = "state"
    values = [
      "available"
    ]
  }

  owners = ["099720109477"] # Canonical
}

data "aws_subnet" "selected" {
  id = var.subnet_ids[0]
}

data "aws_vpc" "selected" {
  id = data.aws_subnet.selected.vpc_id
}

data "aws_ami" "selected" {
  filter {
    name = "image-id"
    values = [
      local.ami_id
    ]
  }
}

data "aws_ec2_instance_type" "this" {
  instance_type = var.instance_type
}

data "aws_iam_policy" "ssm" {
  name = "AmazonSSMManagedInstanceCore"
}
