terraform {
  required_version = "~> 1.5"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.33"
    }
  }
}

provider "aws" {
  region = var.region
}

# These inputs need the module's 9.0.0 or later: 8.0.x asked for the hosts and their slots instead.
module "actions_runner" {
  source  = "registry.infrahouse.com/infrahouse/actions-runner/aws"
  version = "9.0.0"

  environment     = var.environment
  github_org_name = var.github_org_name
  subnet_ids      = var.subnet_ids
  alarm_emails    = var.alarm_emails

  # runnerd hosts: every job in its own VM. You say what a runner is and how many there are, and the module works out
  # the hosts: here two m7i-flex.xlarge hosts with 3 runners each, and a root volume of 125 GB (the runnerd_pool
  # output).
  enable_runnerd = true
  # Every type has nested virtualization, which the plan checks. The type that fits the fewest runners decides how
  # many a host has: each of these three has 16 GiB, which fits 3 runners of 4 GiB beside the host's own 2 GiB.
  instance_type = "m7i-flex.xlarge"
  runnerd = {
    runners          = 6
    runner_vcpus     = 2
    runner_memory_gb = 4
    runner_disk_gb   = 30
    # What a job finds in its VM, besides what runnerd's base.yaml sets up.
    runner_packages         = var.runner_packages
    runner_apt_repositories = var.runner_apt_repositories
    runner_prepull_images   = var.runner_prepull_images
    extra_instance_types    = ["m7i.xlarge", "c7i.2xlarge"]
  }
  # null boots Canonical's newest Ubuntu image, on which a host makes its slots itself.
  ami_id                     = var.ami_id
  max_instance_lifetime_days = 7
  extra_labels               = ["noble", "ci"]

  # The host signs the GitHub App's JWT with this key, and gets installation tokens to register its runners. See
  # "GitHub App key in KMS" in the module's README.
  github_app_kms_key_arn = var.github_app_kms_key_arn
  github_app_id          = var.github_app_id

  # Puppet's runnerd_host role configures the host from the module's facts and Hiera data: puppet-code's, which every
  # host installs, or your own.
  puppet_hiera_config_path = var.puppet_hiera_config_path
  # The host's own packages. The runners' are runnerd.runner_packages.
  packages = var.packages
}
