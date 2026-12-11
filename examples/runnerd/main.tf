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

# runnerd mode needs the module's 8.0.0 or later.
module "actions_runner" {
  source  = "registry.infrahouse.com/infrahouse/actions-runner/aws"
  version = "7.0.1"

  environment     = var.environment
  github_org_name = var.github_org_name
  subnet_ids      = var.subnet_ids
  alarm_emails    = var.alarm_emails

  # runnerd hosts: every job in its own VM, in one of the host's slots.
  enable_runnerd = true
  # The image with the slots built in, by its ID.
  ami_id = var.ami_id
  # Every type has nested virtualization and room for 3 slots of 2 vCPUs and 4 GiB: the plan checks both.
  instance_type = "m7i-flex.xlarge"
  runnerd = {
    hosts                = 1
    slots                = 3
    slot_vcpus           = 2
    slot_memory_gb       = 4
    extra_instance_types = ["m7i.xlarge", "c7i.2xlarge"]
  }
  root_volume_size           = 60
  max_instance_lifetime_days = 7
  extra_labels               = ["noble", "ci"]

  # The host signs the GitHub App's JWT with this key, and gets installation tokens to register its runners. See
  # "GitHub App key in KMS" in the module's README.
  github_app_kms_key_arn = var.github_app_kms_key_arn
  github_app_id          = var.github_app_id

  # Puppet's runnerd_host role configures the host from the module's facts and your Hiera data.
  puppet_hiera_config_path = var.puppet_hiera_config_path
  packages                 = var.packages
}
