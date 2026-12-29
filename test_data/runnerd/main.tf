module "actions-runner" {
  source = "../.."

  enable_runnerd = true
  instance_type  = var.instance_type
  # The shape of a real pool (SEC-97): 3 runners of 2 vCPUs, 4 GiB and 30 GB, which the module puts on one host with
  # a root volume of 125 GB. There is no ami_id: the host boots Canonical's image, and makes its slots.
  runnerd = {
    runners                 = 3
    runner_vcpus            = 2
    runner_memory_gb        = 4
    runner_disk_gb          = 30
    runner_packages         = var.runner_packages
    runner_apt_repositories = var.runner_apt_repositories
    runner_prepull_images   = var.runner_prepull_images
    extra_instance_types    = var.extra_instance_types
  }

  environment            = "development"
  subnet_ids             = var.subnet_ids
  github_org_name        = var.github_org_name
  github_app_kms_key_arn = var.github_app_kms_key_arn
  github_app_id          = var.github_app_id
  # Another marker is other user data, for which the group replaces its hosts. The runners' VMs, and so the image that
  # they are made from, stay as they are.
  extra_files = [
    {
      path        = "/etc/runnerd-test-marker"
      permissions = "0644"
      content     = var.host_marker
    }
  ]
  # The test's job asks for its own label, which no other pool's runners have.
  extra_labels   = ["awesome", var.job_label]
  architecture   = var.architecture
  python_version = var.python_version
  alarm_emails = [
    "aleks+terraform-aws-actions-runner@infrahouse.com"
  ]
}
