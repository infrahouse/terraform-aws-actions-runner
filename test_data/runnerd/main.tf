module "actions-runner" {
  source = "../.."

  enable_runnerd = true
  ami_id         = var.ami_id
  instance_type  = var.instance_type
  # The shape of a real pool (SEC-97): one host with 3 slots, and the disk its image was made with.
  runnerd = {
    hosts                = 1
    slots                = 3
    slot_vcpus           = 2
    slot_memory_gb       = 4
    extra_instance_types = var.extra_instance_types
  }
  root_volume_size = 60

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
