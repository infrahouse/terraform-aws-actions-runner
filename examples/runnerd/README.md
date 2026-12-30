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
- A CloudWatch log group for the hosts' logs, in the `runnerd_log_group` output. Each host ships its bootstrap's output
  and its syslog there, so they outlive it.

The `runnerd_pool` output has what the module worked out: `hosts = 2`, `runners_per_host = 3`, `runners = 6` and
`root_volume_size = 125`.

It creates no registration Lambdas, no warm pool, no SSH key and no inbound rule.

## Prerequisites

- Private subnets with a way out to the internet, through a NAT gateway. A host installs packages from Ubuntu's and
  InfraHouse's archives and Multipass from the Snap Store, and it and its runners talk to GitHub. VPC endpoints reach
  AWS's own services only, so they can't take the NAT gateway's place.
- A GitHub App installed in the organization with the organization's Self-hosted runners permission, read and write,
  and its private key imported into a KMS key in the region: follow infrahouse-core's runbook
  [GitHub App key in KMS](https://infrahouse-core.readthedocs.io/en/stable/github_app_kms.html).
  If the key's policy names the roles that may sign, as
  [GitHub App key in KMS](../../README.md#github-app-key-in-kms) in the module's README shows, add the pool's
  `runner_role_arn`.
- An `environment` that the hosts' Puppet code has: `development`, `sandbox` or `production`. Every host installs
  InfraHouse's [puppet-code](https://github.com/infrahouse/puppet-code), which has the `runnerd_host` role and its data
  for each of the three. There is nothing of Puppet's to provide.

## Usage

Create a `terraform.tfvars`:

```hcl
region                 = "us-west-2"
environment            = "production"
github_org_name        = "your-org"
subnet_ids             = ["subnet-0123456789abcdef0", "subnet-0fedcba9876543210"]
alarm_emails           = ["oncall@example.com"]
runner_packages        = ["golang", "postgresql-client"]
github_app_kms_key_arn = "arn:aws:kms:us-west-2:123456789012:key/1234abcd-12ab-34cd-56ef-1234567890ab"
github_app_id          = 123456
```

Both packages are in Ubuntu 24.04's own archive. A package that isn't, such as HashiCorp's `packer`, needs its
repository in `runner_apt_repositories` too: without it, the image of the runners' VMs can't be built, and no host gets
ready.

Then:

```bash
terraform init
terraform plan
terraform apply
```

The plan refuses an instance type without nested virtualization, or too small for one runner, before it creates
anything. It shows `runnerd_pool`, the hosts the module worked out: read it before you apply.

There is no image to make. `terraform apply` ends before the hosts are ready: the first one builds the image of the
runners' VMs, and is in service about 10 minutes after its launch.

## Options

- **An S3 gateway endpoint** in the hosts' VPC, associated with the route tables of `subnet_ids`. It costs nothing.
  Without one, every download of the image of the runners' VMs, 1.3 GB or more, is billed as NAT gateway data.
- **Your own Hiera data** in place of puppet-code's, in a package that the hosts can install:

  ```hcl
  packages                 = ["your-puppet-data"]
  puppet_hiera_config_path = "/opt/your-puppet-data/environments/production/hiera.yaml"
  ```

  It must have what puppet-code's
  [runnerd_host.yaml](https://github.com/infrahouse/puppet-code/blob/main/environments/production/data/runnerd_host.yaml)
  has, which is what makes a host a runnerd host.
- **An image of your own**, an Ubuntu 24.04 one, in `ami_id`.
