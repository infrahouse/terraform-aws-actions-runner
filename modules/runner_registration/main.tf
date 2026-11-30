# Local values needed for IAM policy
locals {
  asg_arn = "arn:aws:autoscaling:${data.aws_region.current.name}:${data.aws_caller_identity.current.account_id}:autoScalingGroup:*:autoScalingGroupName/${var.asg_name}"

  # A KMS key's ARN goes into its own variable, so a kms Lambda is given no secret ARN.
  github_credential_environment = var.github_credentials.type == "kms" ? {
    GITHUB_APP_KMS_KEY_ARN = var.github_credentials.arn
    } : {
    GITHUB_SECRET = var.github_credentials.arn
  }
}

# Custom IAM policy for runner_registration lambda
data "aws_iam_policy_document" "runner_registration_permissions" {
  statement {
    actions = [
      "autoscaling:CompleteLifecycleAction",
      "autoscaling:RecordLifecycleActionHeartbeat",
    ]
    resources = [
      local.asg_arn
    ]
  }
  statement {
    # Describe actions require "*" resource. DescribeAutoScalingInstances reads the instance's lifecycle state
    # again after the key request, before the token is delivered (SEC-46).
    actions = [
      "autoscaling:DescribeAutoScalingInstances",
      "ec2:DescribeInstances",
      "ec2:DescribeTags",
      "ssm:GetCommandInvocation",
    ]
    resources = ["*"]
  }
  statement {
    actions = [
      "ssm:SendCommand",
    ]
    resources = [
      "arn:aws:ec2:${data.aws_region.current.name}:${data.aws_caller_identity.current.account_id}:instance/*",
    ]
    condition {
      test     = "StringEquals"
      variable = "aws:ResourceTag/aws:autoscaling:groupName"
      values   = [var.asg_name]
    }
  }
  statement {
    actions = [
      "ssm:SendCommand",
    ]
    resources = [
      "arn:aws:ssm:${data.aws_region.current.name}::document/AWS-RunShellScript",
    ]
  }
  statement {
    actions = [
      "ec2:CreateTags",
    ]
    resources = [
      "arn:aws:ec2:*:${data.aws_caller_identity.current.account_id}:instance/*"
    ]
  }
  # The GitHub credential: read the token or PEM secret, or sign with the KMS key, never both (SEC-46).
  dynamic "statement" {
    for_each = var.github_credentials.type == "kms" ? [] : [var.github_credentials.arn]
    content {
      actions = [
        "secretsmanager:GetSecretValue"
      ]
      resources = [statement.value]
    }
  }
  dynamic "statement" {
    for_each = var.github_credentials.type == "kms" ? [var.github_credentials.arn] : []
    content {
      actions = [
        "kms:Sign"
      ]
      resources = [statement.value]
      # The App JWT is RS256, so the Lambda signs with this algorithm only.
      condition {
        test     = "StringEquals"
        variable = "kms:SigningAlgorithm"
        values   = ["RSASSA_PKCS1_V1_5_SHA_256"]
      }
    }
  }
  # The Lambda creates no registration-token secret (SEC-46): it delivers the token over SSM. It deletes
  # the secret an earlier version of the module left for an instance that comes back from the warm pool.
  statement {
    actions = [
      "secretsmanager:DeleteSecret",
      "secretsmanager:DescribeSecret",
    ]
    resources = [
      join(
        ":",
        [
          "arn",
          "aws",
          "secretsmanager",
          data.aws_region.current.name,
          data.aws_caller_identity.current.account_id,
          "secret",
          "${var.registration_token_secret_prefix}-*"
        ]
      )
    ]
  }
}

resource "aws_iam_policy" "runner_registration_permissions" {
  name_prefix = "${var.asg_name}-runner-registration-"
  description = "IAM policy for runner_registration lambda permissions"
  policy      = data.aws_iam_policy_document.runner_registration_permissions.json
  tags = merge(
    var.tags,
    {
      "asg_name" : var.asg_name
    }
  )
}

# Lambda function with monitoring using terraform-aws-lambda-monitored module
module "lambda_monitored" {
  source  = "registry.infrahouse.com/infrahouse/lambda-monitored/aws"
  version = "2.2.1"

  function_name                        = "${var.asg_name}_registration"
  lambda_source_dir                    = "${path.module}/lambda"
  architecture                         = var.architecture
  python_version                       = var.python_version
  timeout                              = var.lambda_timeout
  memory_size                          = 512
  memory_utilization_threshold_percent = 80
  cloudwatch_log_retention_days        = var.cloudwatch_log_group_retention
  alarm_emails                         = var.alarm_emails
  additional_iam_policy_arns           = [aws_iam_policy.runner_registration_permissions.arn]
  role_name_prefix                     = var.role_name_prefix

  # Error alarm: any failed registration alarms (issue #91). The function runs only on launch
  # lifecycle events, which can be hours or days apart, so no error-rate period spans the gap
  # between invocations. lambda-monitored sizes the immediate alarm's window from the timeout,
  # so an error late in a long invocation still alarms.
  alert_strategy = "immediate"

  # VPC Configuration
  lambda_subnet_ids         = var.subnet_ids
  lambda_security_group_ids = var.security_group_ids

  environment_variables = merge(
    {
      GITHUB_ORG_NAME                  = var.github_org_name
      GITHUB_SECRET_TYPE               = var.github_credentials.type
      GH_APP_ID                        = var.github_app_id
      REGISTRATION_TOKEN_SECRET_PREFIX = var.registration_token_secret_prefix
      LAMBDA_TIMEOUT                   = var.lambda_timeout
    },
    local.github_credential_environment,
  )

  tags = merge(
    var.tags,
    {
      "asg_name" : var.asg_name
    }
  )
}
