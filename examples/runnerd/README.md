# runnerd Example

A pool of [runnerd](https://github.com/infrahouse/runnerd) hosts for one GitHub organization: every job runs in its
own VM, in one of a host's slots, and the VM is restored from its snapshot after the job. runnerd mode needs the
module's 8.0.0 or later. See [runnerd mode](https://infrahouse.github.io/terraform-aws-actions-runner/runnerd/).

## What This Example Creates

- An Auto Scaling Group of one `m7i-flex.xlarge` host on Spot, with `m7i.xlarge` and `c7i.2xlarge` as other Spot
  choices, each with nested virtualization and room for 3 slots of 2 vCPUs and 4 GiB. A replacement launches before
  the host it replaces ends.
- A launch template with nested virtualization, IMDSv2 with hop limit 1 and an encrypted gp3 root volume of 60 GB,
  booting `ami_id`.
- The host's role: `kms:Sign` on the App's key with RS256's algorithm, the lifecycle actions on its own group, and
  SSM. Nothing else.
- The launch hook `ready`, which the host completes once every slot's runner listens, and the termination hook
  `drain`, which it holds by heartbeats while its slots finish their jobs.
- The record_metric Lambda, which counts the pool's listening runners, alarms on no listening runner and on fewer
  hosts in service than one, an SNS topic subscribed to `alarm_emails`, and a CloudWatch dashboard.

It creates no registration Lambdas, no warm pool, no SSH key and no inbound rule.

## Prerequisites

- Private subnets with a NAT gateway, or VPC endpoints (KMS, SSM and Auto Scaling among them).
- The host's image, with Multipass, runnerd and 3 slots built in, and its firewall rules
  ([SEC-93](https://linear.app/infrahouse/issue/SEC-93)), in the region, by its ID.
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
ami_id                   = "ami-0123456789abcdef0"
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

The plan refuses an instance type without nested virtualization, or too small for the slots, before it creates
anything.
