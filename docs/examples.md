# Examples

Common deployment patterns for the `terraform-aws-actions-runner` module.

Complete root modules for the GitHub token and the GitHub App cases, which the test suite validates, are in
[examples/](https://github.com/infrahouse/terraform-aws-actions-runner/tree/main/examples) in the repository.

## Minimal: GitHub Token Auth

The smallest viable configuration — a single runner authenticated with a classic GitHub token.

```hcl
module "actions_runner" {
  source  = "registry.infrahouse.com/infrahouse/actions-runner/aws"
  version = "9.0.1"

  environment             = "production"
  github_org_name         = "your-org"
  subnet_ids              = ["subnet-abc123", "subnet-def456"]
  alarm_emails            = ["oncall@example.com"]
  github_token_secret_arn = aws_secretsmanager_secret.github_token.arn
}
```

## GitHub App Authentication, Key in KMS

The recommended way to authenticate: the App's private key is imported into a KMS key that can't export it, and the
Lambdas sign with `kms:Sign`.

```hcl
module "actions_runner" {
  source  = "registry.infrahouse.com/infrahouse/actions-runner/aws"
  version = "9.0.1"

  environment     = "production"
  github_org_name = "your-org"
  subnet_ids      = module.service_network.subnet_private_ids
  alarm_emails    = ["oncall@example.com"]

  github_app_kms_key_arn = "arn:aws:kms:us-west-2:123456789012:key/1234abcd-12ab-34cd-56ef-1234567890ab"
  github_app_id          = 123456
}
```

See [Authentication](authentication.md) for how to import the App's key, and
[examples/github-app-kms](https://github.com/infrahouse/terraform-aws-actions-runner/tree/main/examples/github-app-kms)
for a complete root module.

## GitHub App Authentication, Key in Secrets Manager

Preferred over classic tokens — App credentials scope cleanly to the org and rotate automatically.

```hcl
module "actions_runner" {
  source  = "registry.infrahouse.com/infrahouse/actions-runner/aws"
  version = "9.0.1"

  environment              = "production"
  github_org_name          = "your-org"
  subnet_ids               = module.service_network.subnet_private_ids
  alarm_emails             = ["oncall@example.com"]

  github_app_pem_secret_arn = aws_secretsmanager_secret.github_app_pem.arn
  github_app_id             = 123456
}
```

See [Authentication](authentication.md) for how to provision the GitHub App and PEM secret.

## Spot Instances with an On-Demand Floor

Use spot for the elastic tail, keep a small on-demand baseline so at least one runner is always available for critical jobs.

```hcl
module "actions_runner" {
  source  = "registry.infrahouse.com/infrahouse/actions-runner/aws"
  version = "9.0.1"

  environment             = "production"
  github_org_name         = "your-org"
  subnet_ids              = module.service_network.subnet_private_ids
  alarm_emails            = ["oncall@example.com"]
  github_token_secret_arn = aws_secretsmanager_secret.github_token.arn

  asg_min_size            = 2
  asg_max_size            = 20
  on_demand_base_capacity = 1
  instance_type           = "t3a.large"
}
```

## Warm Pool for Fast Job Starts

The warm pool keeps hibernated instances ready so newly scheduled jobs don't wait for full EC2 boot. See [Scaling](scaling.md) for how warm pool interacts with autoscaling.

```hcl
module "actions_runner" {
  source  = "registry.infrahouse.com/infrahouse/actions-runner/aws"
  version = "9.0.1"

  environment             = "production"
  github_org_name         = "your-org"
  subnet_ids              = module.service_network.subnet_private_ids
  alarm_emails            = ["oncall@example.com"]
  github_token_secret_arn = aws_secretsmanager_secret.github_token.arn

  asg_min_size           = 2
  asg_max_size           = 10
  warm_pool_min_size     = 2
  warm_pool_max_size     = 5
}
```

## Custom Labels and Larger Instances

Add labels so specific workflows can target this runner pool with `runs-on: [self-hosted, docker, terraform]`.

```hcl
module "actions_runner_heavy" {
  source  = "registry.infrahouse.com/infrahouse/actions-runner/aws"
  version = "9.0.1"

  environment             = "production"
  github_org_name         = "your-org"
  subnet_ids              = module.service_network.subnet_private_ids
  alarm_emails            = ["oncall@example.com"]
  github_token_secret_arn = aws_secretsmanager_secret.github_token.arn

  instance_type = "c6a.4xlarge"
  extra_labels  = ["docker", "terraform", "heavy"]
  asg_min_size  = 0
  asg_max_size  = 8
}
```

## Multiple Pools in One Account

Deploy separate pools for different workload classes by invoking the module multiple times with distinct labels.

```hcl
module "runners_linux_small" {
  source  = "registry.infrahouse.com/infrahouse/actions-runner/aws"
  version = "9.0.1"

  environment             = "production"
  github_org_name         = "your-org"
  subnet_ids              = module.service_network.subnet_private_ids
  alarm_emails            = ["oncall@example.com"]
  github_token_secret_arn = aws_secretsmanager_secret.github_token.arn

  instance_type = "t3a.medium"
  extra_labels  = ["small"]
}

module "runners_linux_large" {
  source  = "registry.infrahouse.com/infrahouse/actions-runner/aws"
  version = "9.0.1"

  environment             = "production"
  github_org_name         = "your-org"
  subnet_ids              = module.service_network.subnet_private_ids
  alarm_emails            = ["oncall@example.com"]
  github_token_secret_arn = aws_secretsmanager_secret.github_token.arn

  instance_type = "c6a.2xlarge"
  extra_labels  = ["large"]
}
```

## Fan Out Alarms to PagerDuty / Slack

`alarm_emails` is required and drives the module-owned SNS topic. To route the same alarms to additional destinations, pass existing SNS topic ARNs via `alarm_topic_arns` — every alarm fires to both channels.

```hcl
module "actions_runner" {
  source  = "registry.infrahouse.com/infrahouse/actions-runner/aws"
  version = "9.0.1"

  environment             = "production"
  github_org_name         = "your-org"
  subnet_ids              = module.service_network.subnet_private_ids
  github_token_secret_arn = aws_secretsmanager_secret.github_token.arn

  alarm_emails = ["oncall@example.com"]
  alarm_topic_arns = [
    aws_sns_topic.pagerduty_bridge.arn,
    aws_sns_topic.shared_org_alerts.arn,
  ]
}
```

## runnerd Hosts: a VM per Job

runnerd hosts on Spot, every job in its own VM (these inputs: 9.0.0 and later). You say what a runner is and how many
there are, and the module works out the hosts: here two, with three runners each. The host signs the GitHub App's JWT
in KMS. See [runnerd mode](runnerd.md) and
[examples/runnerd](https://github.com/infrahouse/terraform-aws-actions-runner/tree/main/examples/runnerd).

```hcl
module "actions_runner" {
  source  = "registry.infrahouse.com/infrahouse/actions-runner/aws"
  version = "9.0.1"

  environment     = "production"
  github_org_name = "your-org"
  subnet_ids      = ["subnet-abc123", "subnet-def456"]
  alarm_emails    = ["oncall@example.com"]

  enable_runnerd = true
  instance_type  = "m7i-flex.xlarge"
  runnerd = {
    runners              = 6
    runner_vcpus         = 2
    runner_memory_gb     = 4
    runner_disk_gb       = 30
    runner_packages      = ["golang", "postgresql-client"]
    extra_instance_types = ["m7i.xlarge"]
  }

  github_app_kms_key_arn = aws_kms_external_key.github_app.arn
  github_app_id          = 123456
}
```

## See Also

- [Getting Started](getting-started.md)
- [Configuration](configuration.md) — full variable reference
- [Scaling](scaling.md) — warm pool and autoscaling tuning
- [Monitoring](monitoring.md) — alarm contract and SNS fan-out
- [Troubleshooting](troubleshooting.md)
