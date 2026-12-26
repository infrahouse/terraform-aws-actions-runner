module "actions-runner" {
  source = "../.."

  enable_runnerd = true
  ami_id         = var.ami_id
  instance_type  = var.instance_type
  # The shape of a real pool (SEC-97): 3 runners of 2 vCPUs, 4 GiB and 30 GB, which the module puts on one host with
  # a root volume of 125 GB. The contents reach the host's facts only: until SEC-94's part 3d, Puppet takes the
  # host's slots as the test's image has them.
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
  # The test's job asks for its own label, which no other pool's runners have.
  extra_labels   = ["awesome", var.job_label]
  architecture   = var.architecture
  python_version = var.python_version
  alarm_emails = [
    "aleks+terraform-aws-actions-runner@infrahouse.com"
  ]
}
