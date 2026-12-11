module "actions-runner" {
  source = "../.."

  enable_runnerd = true
  ami_id         = var.ami_id
  instance_type  = var.instance_type
  # One slot is enough to prove the host: no job runs in slice 1, and a small host is cheap.
  runnerd = {
    hosts                = 1
    slots                = 1
    slot_vcpus           = 2
    slot_memory_gb       = 4
    extra_instance_types = var.extra_instance_types
  }

  environment            = "development"
  subnet_ids             = var.subnet_ids
  github_org_name        = var.github_org_name
  github_app_kms_key_arn = var.github_app_kms_key_arn
  github_app_id          = var.github_app_id
  extra_labels           = ["awesome"]
  architecture           = var.architecture
  python_version         = var.python_version
  alarm_emails = [
    "aleks+terraform-aws-actions-runner@infrahouse.com"
  ]
}
