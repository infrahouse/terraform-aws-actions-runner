# Configuration Reference

This page documents all available configuration options.

## Required Variables

| Variable | Description |
|----------|-------------|
| `environment` | Environment name (e.g., "production"). Passed to Puppet as a fact. |
| `github_org_name` | GitHub organization name where runners will be registered. |
| `subnet_ids` | List of subnet IDs for runner instances. |
| `alarm_emails` | List of email addresses for Lambda error alerts. |

Plus one of:

| Variable | Description |
|----------|-------------|
| `github_app_kms_key_arn` + `github_app_id` | ARN of the KMS key with the App's private key, and App ID (recommended) |
| `github_app_pem_secret_arn` + `github_app_id` | ARN of secret containing GitHub App PEM key and App ID |
| `github_token_secret_arn` | ARN of secret containing GitHub PAT |

`github_app_kms_key_arn` can't be combined with the others. A token and a PEM secret may be set together, for backward
compatibility; the token is then used. See [Authentication](authentication.md).

## runnerd Mode

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `enable_runnerd` | bool | `false` | Launch runnerd hosts, a VM per job, instead of one runner per instance |
| `runnerd` | object | `{}` | `runners` (3), `runner_vcpus` (2), `runner_memory_gb` (4), `runner_disk_gb` (30), `runner_packages`, `runner_apt_repositories`, `runner_prepull_images` and `extra_instance_types` (`[]` each) |

With `enable_runnerd = true`, `github_app_kms_key_arn` and `github_app_id` are required, every instance type must have
nested virtualization and room for one runner, and the plan refuses the inputs only a mode-off pool reads,
`root_volume_size` among them. The module works out the hosts and their root volume: the `runnerd_pool` output has
them. See [runnerd mode](runnerd.md).

## Instance Configuration

### Compute

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `instance_type` | string | `"t3a.micro"` | EC2 instance type |
| `architecture` | string | `"x86_64"` | CPU architecture (`x86_64` or `arm64`) |
| `ami_id` | string | `null` | Custom AMI ID. Defaults to latest Ubuntu. |
| `ubuntu_codename` | string | `"noble"` | Ubuntu version when using default AMI |
| `root_volume_size` | number | `30` | Root volume size in GB |
| `keypair_name` | string | `null` | SSH key pair name. Creates new if not specified. |

### Auto Scaling

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `asg_min_size` | number | `null` | Minimum instances. Default: number of subnets. |
| `asg_max_size` | number | `null` | Maximum instances. Default: subnets + 1. |
| `idle_runners_target_count` | number | `1` | Target idle runner count for scaling. |
| `autoscaling_step` | number | `1` | Instances to add/remove per scaling action. |
| `autoscaling_scaleout_evaluation_period` | number | `60` | Seconds to evaluate before scaling out. |
| `max_instance_lifetime_days` | number | `30` | Max days before instance recycling. 0 to disable. |
| `allowed_drain_time` | number | `900` | Timeout of the registration and deregistration Lambdas, in seconds. Max 900. The registration token's SSM delivery needs 430 or more. |

### Warm Pool

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `warm_pool_min_size` | number | `null` | Minimum warm pool instances. Default: `idle_runners_target_count + 1` |
| `warm_pool_max_size` | number | `null` | Maximum warm pool instances. Default: `asg_max_size` |

!!! note
    Warm pool is disabled when `on_demand_base_capacity` is set (spot instances).

### Spot Instances

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `on_demand_base_capacity` | number | `null` | On-demand instances before using spot. Enables spot mode. |

## GitHub Configuration

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `github_org_name` | string | required | GitHub organization name |
| `github_token_secret_arn` | string | `null` | ARN of PAT secret |
| `github_app_kms_key_arn` | string | `null` | ARN of the KMS key with the App's private key (a key ARN) |
| `github_app_pem_secret_arn` | string | `null` | ARN of App PEM secret |
| `github_app_id` | number | `null` | GitHub App ID (required with the App's key, in KMS or in a secret) |
| `extra_labels` | list(string) | `[]` | Additional runner labels |

## Puppet Configuration

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `puppet_hiera_config_path` | string | `"{root_directory}/environments/{environment}/hiera.yaml"` | Path to Hiera config |
| `puppet_module_path` | string | `"{root_directory}/environments/{environment}/modules:{root_directory}/modules"` | Puppet module path |
| `puppet_root_directory` | string | `"/opt/puppet-code"` | Puppet code root |
| `puppet_environmentpath` | string | `"{root_directory}/environments"` | Environment path |
| `puppet_manifest` | string | `null` | Custom manifest path |
| `puppet_debug_logging` | bool | `false` | Enable Puppet debug logging |

## Cloud-init Configuration

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `packages` | list(string) | `[]` | APT packages to install |
| `extra_files` | list(object) | `[]` | Additional files to create |
| `extra_repos` | map(object) | `{}` | Additional APT repositories |
| `post_runcmd` | list(string) | `[]` | Commands to run after setup |

### extra_files format

```hcl
extra_files = [
  {
    content     = "file content here"
    path        = "/etc/myconfig"
    permissions = "0644"
  }
]
```

### extra_repos format

```hcl
extra_repos = {
  docker = {
    source = "deb https://download.docker.com/linux/ubuntu noble stable"
    key    = "https://download.docker.com/linux/ubuntu/gpg"
  }
}
```

## Lambda Configuration

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `python_version` | string | `"python3.12"` | Lambda Python runtime: `python3.12` or `python3.13` |
| `lambda_subnet_ids` | list(string) | `null` | Lambda VPC subnets. Default: `subnet_ids` |
| `cloudwatch_log_group_retention` | number | `365` | Log retention in days |
| `error_rate_threshold` | number | `10` | Error rate % for the deregistration and record_metric error alarms |

## IAM Configuration

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `extra_policies` | map(string) | `{}` | Additional IAM policy ARNs |
| `extra_instance_profile_permissions` | string | `null` | Additional IAM policy JSON |

The module names the instance role `actions-runner-instance-<pool>`, with the same `<pool>` as the pool's Lambda
roles; there is no input for it. Use the `runner_role_name` and `runner_role_arn` outputs to refer to it.
See [Architecture → IAM role naming](architecture.md#iam-role-naming).

## Networking

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `subnet_ids` | list(string) | required | Subnets for runner instances |
| `lambda_subnet_ids` | list(string) | `null` | Subnets for Lambda functions |

## Monitoring

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `alarm_emails` | list(string) | required | Email addresses for alerts |
| `error_rate_threshold` | number | `10` | Error rate % above which the deregistration and record_metric error alarms fire. The registration error alarm fires on any error. See [Monitoring → Error alarms](monitoring.md#error-alarms). |
| `alarm_topic_arns` | list(string) | `[]` | Additional SNS topic ARNs to fan alarms out to (PagerDuty, Slack, shared org topics). The module always creates its own topic for `alarm_emails`; this list is additive. |

## Tags

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `tags` | map(string) | `{}` | Additional tags for all resources |

## Outputs

| Output | Description |
|--------|-------------|
| `autoscaling_group_name` | ASG name for monitoring queries |
| `deregistration_log_group` | CloudWatch log group for deregistration Lambda; `null` in runnerd mode |
| `runnerd_log_group` | CloudWatch log group for [the hosts' logs](runnerd.md#the-hosts-logs), `/runnerd/<autoscaling_group_name>`; `null` with runnerd mode off |
| `registration_token_secret_prefix` | Deprecated: prefix of the registration-token secrets that earlier versions created; this version delivers the token over SSM |
| `runner_role_arn` | IAM role ARN for runner instances |
| `runner_role_name` | Instance role name, `actions-runner-instance-<pool>` |
| `lambda_role_name_prefix` | Name prefix of the pool's Lambda roles, `actions-runner-lambda-<pool>-` |
| `lambda_role_arn_pattern` | `ArnLike` pattern that matches the pool's Lambda roles only |

## Complete Example

```hcl
module "actions-runner" {
  source  = "registry.infrahouse.com/infrahouse/actions-runner/aws"
  version = "9.0.1"

  # Required
  environment             = "production"
  github_org_name         = "my-org"
  subnet_ids              = data.aws_subnets.private.ids
  alarm_emails            = ["oncall@example.com"]
  github_token_secret_arn = aws_secretsmanager_secret.token.arn

  # Instance sizing
  instance_type    = "t3a.large"
  root_volume_size = 100

  # Scaling
  asg_min_size              = 2
  asg_max_size              = 20
  idle_runners_target_count = 3
  warm_pool_min_size        = 3

  # Labels
  extra_labels = ["docker", "terraform", "large"]

  # Packages
  packages = [
    "docker.io",
    "awscli",
    "jq"
  ]

  # Puppet
  puppet_hiera_config_path = "/opt/infrahouse-puppet-data/environments/production/hiera.yaml"

  # Tags
  tags = {
    Team    = "platform"
    Project = "ci-cd"
  }
}
```
