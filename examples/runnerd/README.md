# runnerd Example

A pool of [runnerd](https://github.com/infrahouse/runnerd) hosts for one GitHub organization: every job runs in its
own VM, and the VM is restored from its snapshot after the job. The example says what a runner is, 2 vCPUs, 4 GiB and
30 GB, and that there are 6 of them. The module works out the hosts. These inputs need the module's 9.0.0 or later.
See [runnerd mode](https://infrahouse.github.io/terraform-aws-actions-runner/runnerd/).

## What This Example Creates

- An Auto Scaling Group of two `m7i-flex.xlarge` hosts on Spot with 3 runners each, which is what fits on 16 GiB
  beside the host's own 2. `m7i.xlarge` and `c7i.2xlarge` are other Spot choices, each with nested virtualization and
  the same memory. A replacement launches before the host it replaces ends.
- A launch template with nested virtualization, IMDSv2 with hop limit 1 and an encrypted gp3 root volume of 125 GB:
  20 for the host, and 30 + 5 for each of its 3 runners. It boots Canonical's newest Ubuntu 24.04, or `ami_id`.
- An S3 bucket through which the hosts share the image of their runners' VMs: one host builds it, the others download
  it. Its policy lets nobody replace an image that is there, and its lifecycle rules delete an image after a week.
- The host's role: `kms:Sign` on the App's key with RS256's algorithm, the lifecycle actions on its own group, the
  images and locks of that bucket, writing to the pool's log group, and SSM. Nothing else.
- The launch hook `ready`, which the host completes once every runner listens, and the termination hook `drain`,
  which it holds by heartbeats while its runners finish their jobs.
- The record_metric Lambda, which counts the pool's listening runners, alarms on no listening runner and on fewer
  hosts in service than two, an SNS topic subscribed to `alarm_emails`, and a CloudWatch dashboard.
- A CloudWatch log group for the hosts' logs, in the `runnerd_log_group` output. It stays empty until puppet-code ships
  them (a later part of [SEC-94](https://linear.app/infrahouse/issue/SEC-94)).

The `runnerd_pool` output has what the module worked out: `hosts = 2`, `runners_per_host = 3`, `runners = 6` and
`root_volume_size = 125`.

It creates no registration Lambdas, no warm pool, no SSH key and no inbound rule.

## Prerequisites

- Private subnets with a NAT gateway, or VPC endpoints (KMS, SSM and Auto Scaling among them), and an S3 gateway
  endpoint: without one, every download of the 1.7 GB image is billed as NAT gateway data.
- Until puppet-code makes a host's slots (part 3d of [SEC-94](https://linear.app/infrahouse/issue/SEC-94)): an image
  with Multipass, runnerd, its firewall rules and 3 slots built in, in the region, as `ami_id`. After that, leave
  `ami_id` out.
- A GitHub App installed in the organization with the organization's Self-hosted runners permission, read and write,
  and its private key imported into a KMS key in the region: follow infrahouse-core's runbook
  [GitHub App key in KMS](https://infrahouse-core.readthedocs.io/en/stable/github_app_kms.html).
  If the key's policy names the roles that may sign, as
  [GitHub App key in KMS](../../README.md#github-app-key-in-kms) in the module's README shows, add the pool's
  `runner_role_arn`.
- Puppet code with the `runnerd_host` role, which reads the module's `runnerd` facts
  ([runnerd mode](https://infrahouse.github.io/terraform-aws-actions-runner/runnerd/#the-hosts-puppet-role-and-facts)),
  and Hiera data at `puppet_hiera_config_path`, for instance in a package listed in `packages`.

## Usage

Create a `terraform.tfvars`:

```hcl
region                   = "us-west-2"
environment              = "production"
github_org_name          = "your-org"
subnet_ids               = ["subnet-0123456789abcdef0", "subnet-0fedcba9876543210"]
alarm_emails             = ["oncall@example.com"]
runner_packages          = ["golang", "packer"]
github_app_kms_key_arn   = "arn:aws:kms:us-west-2:123456789012:key/1234abcd-12ab-34cd-56ef-1234567890ab"
github_app_id            = 123456
puppet_hiera_config_path = "/opt/your-puppet-data/environments/production/hiera.yaml"
packages                 = ["your-puppet-data"]
```

Then:

```bash
terraform init
terraform plan
terraform apply
```

The plan refuses an instance type without nested virtualization, or too small for one runner, before it creates
anything. It shows `runnerd_pool`, the hosts the module worked out: read it before you apply.
