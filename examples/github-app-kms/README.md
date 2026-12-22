# GitHub App Example, Key in KMS

A pool of self-hosted runners for one GitHub organization that authenticate as a GitHub App whose private key is in a
KMS key. The key can't be exported: the module's Lambdas sign the App's JWT with `kms:Sign`, and each asks GitHub for
an installation token with only the permissions it needs.

## What This Example Creates

- An Auto Scaling Group of `t3a.small` runners (one to two in service) with a hibernated warm pool
- The registration, deregistration and record_metric Lambda functions and their lifecycle hooks. Their roles may call
  `kms:Sign` on the key, with `RSASSA_PKCS1_V1_5_SHA_256` only, and read no GitHub credential from Secrets Manager.
- An SNS topic for alarms, subscribed to `alarm_emails`, and a CloudWatch dashboard

## Prerequisites

- Private subnets with a NAT gateway, or VPC endpoints (KMS among them), so that the runners and the Lambda functions
  reach GitHub and the AWS APIs.
- A GitHub App installed in the organization, with Read access to Actions and Read & Write access to
  Self-hosted runners.
- A KMS key in the runners' region with the App's private key imported into it, and the PEM deleted afterwards:
  follow infrahouse-core's runbook
  [GitHub App key in KMS](https://infrahouse-core.readthedocs.io/en/stable/github_app_kms.html).
  [GitHub App key in KMS](../../README.md#github-app-key-in-kms) in the module's README describes key policies that
  limit signing to the pool's Lambdas.
- Puppet Hiera data that sets `profile::github_runner::url` and `profile::github_runner::org` for the `gha_runner`
  role, on the runner by the time Puppet runs, for instance in a package listed in `packages`.
  `puppet_hiera_config_path` points at its `hiera.yaml`.

## Usage

Create a `terraform.tfvars`:

```hcl
region                   = "us-west-2"
environment              = "production"
github_org_name          = "your-org"
subnet_ids               = ["subnet-0123456789abcdef0", "subnet-0fedcba9876543210"]
alarm_emails             = ["oncall@example.com"]
github_app_kms_key_arn   = "arn:aws:kms:us-west-2:123456789012:key/1234abcd-12ab-34cd-56ef-1234567890ab"
github_app_id            = 123456
puppet_hiera_config_path = "/opt/your-puppet-data/environments/production/hiera.yaml"
packages                 = ["your-puppet-data"]
```

Then apply it:

```bash
terraform init
terraform apply
```

Every address in `alarm_emails` gets a confirmation email from SNS; alarms reach it only after the link in it is
clicked. The runners show up in the organization's settings, under Actions → Runners, with labels such as
`self-hosted`, `Linux` and `aws_region:us-west-2`.

## Outputs

| Name | Description |
|------|-------------|
| `autoscaling_group_name` | Name of the runners' Auto Scaling Group |
| `runner_role_arn` | ARN of the runner instance role |
| `alarm_topic_arn` | ARN of the SNS topic the pool's alarms go to |
| `dashboard_url` | URL of the pool's CloudWatch dashboard |
