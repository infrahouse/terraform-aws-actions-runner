# The slot image's bucket (SEC-95): a runnerd pool's hosts boot an ordinary Ubuntu image and make their slots from one
# image of a built slot. One host builds that image and puts it here, under a lock that is an object here too, and the
# others download it (SEC-91's design of 2026-12-24). The hosts write the bucket themselves. A job can't reach it: it
# runs in a VM that can't reach the host's role (runnerd.tf).
#
#   images/  The slot images, each named by what goes into it. Written once: no request replaces one that is there.
#   locks/   The locks. S3's conditional requests hold them: created with If-None-Match, renewed, taken over and
#            deleted with If-Match (infrahouse-core's S3 lock).
#
# In runnerd mode only: a pool with the mode off has no such bucket.

locals {
  # null with the mode off.
  runnerd_bucket_arn = one(module.runnerd_bucket[*].bucket_arn)
  # The same ARN, read where a destroy waits (time_sleep.runnerd_bucket_policy_gone).
  runnerd_bucket_arn_for_policy = one(time_sleep.runnerd_bucket_policy_gone[*].triggers["bucket_arn"])
}

# No versioning and no replica: an image is a cache, which any host builds again, and a lock's old versions would only
# pile up. S3's own encryption (SSE-S3), the module's default.
module "runnerd_bucket" {
  count   = var.enable_runnerd ? 1 : 0
  source  = "registry.infrahouse.com/infrahouse/s3-bucket/aws"
  version = "0.10.0"

  bucket_prefix = "runnerd-slot-images-"
  # A destroy takes the bucket with whatever is in it: images and locks are the hosts', not Terraform's.
  force_destroy = true
  # The module adds its own statements, which refuse requests without TLS and uploads encrypted with a KMS key.
  bucket_policy = data.aws_iam_policy_document.runnerd_bucket[0].json
  vanta_exemptions = {
    "aws-s3-cross-region-replication-enabled" = "A cache of slot images that any host of the pool builds again"
  }
  tags = local.default_module_tags
}

# A destroy removes the hosts, then the bucket's policy, then the bucket. The bucket goes with what is in it, which
# Terraform deletes by plain requests, and the policy refuses a plain delete of a lock. S3 may go on enforcing a
# policy for a moment after it is deleted, so a destroy waits here in between: the policy's document reads the bucket's
# ARN from this resource, which makes the policy depend on it, and it depends on the bucket.
resource "time_sleep" "runnerd_bucket_policy_gone" {
  count            = var.enable_runnerd ? 1 : 0
  destroy_duration = "60s"
  # A new bucket makes this resource new too, so the old bucket's policy and the old bucket have the wait between them.
  triggers = {
    bucket_arn = module.runnerd_bucket[0].bucket_arn
  }
}

# The policy binds everybody, an administrator and Terraform's own role included: its statements are Deny, for every
# principal. s3:ObjectCreationOperation is true for the requests that make an object: PutObject, CopyObject and
# CompleteMultipartUpload. It is false for the parts of a multipart upload, which carry no condition and pass; the
# upload's completion carries one and is checked.
data "aws_iam_policy_document" "runnerd_bucket" {
  count = var.enable_runnerd ? 1 : 0

  # Images are written once. With If-None-Match, S3 writes an object only where there is none, so nobody replaces a
  # published image, from which the pool's other hosts make the VMs their jobs run in. Without the header, no write.
  statement {
    sid       = "ImagesAreWrittenOnce"
    effect    = "Deny"
    actions   = ["s3:PutObject"]
    resources = ["${local.runnerd_bucket_arn_for_policy}/${local.runnerd_images_prefix}*"]
    principals {
      type        = "*"
      identifiers = ["*"]
    }
    condition {
      test     = "Null"
      variable = "s3:if-none-match"
      values   = ["true"]
    }
    condition {
      test     = "Bool"
      variable = "s3:ObjectCreationOperation"
      values   = ["true"]
    }
  }

  # A lock is written only on a condition: If-None-Match to take a free one, If-Match to renew one's own or to take
  # over one whose holder died. Denied only when both headers are missing: the two Null keys must both hold.
  statement {
    sid       = "LocksAreWrittenOnACondition"
    effect    = "Deny"
    actions   = ["s3:PutObject"]
    resources = ["${local.runnerd_bucket_arn_for_policy}/${local.runnerd_locks_prefix}*"]
    principals {
      type        = "*"
      identifiers = ["*"]
    }
    condition {
      test     = "Null"
      variable = "s3:if-none-match"
      values   = ["true"]
    }
    condition {
      test     = "Null"
      variable = "s3:if-match"
      values   = ["true"]
    }
    condition {
      test     = "Bool"
      variable = "s3:ObjectCreationOperation"
      values   = ["true"]
    }
  }

  # A lock is deleted only on a condition, If-Match. Whose lock it is, the policy can't tell: a request whose condition
  # holds passes, whoever sends it. That only its holder deletes it is up to the hosts' lock protocol.
  statement {
    sid       = "LocksAreDeletedOnACondition"
    effect    = "Deny"
    actions   = ["s3:DeleteObject"]
    resources = ["${local.runnerd_bucket_arn_for_policy}/${local.runnerd_locks_prefix}*"]
    principals {
      type        = "*"
      identifiers = ["*"]
    }
    condition {
      test     = "Null"
      variable = "s3:if-match"
      values   = ["true"]
    }
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "runnerd_bucket" {
  count  = var.enable_runnerd ? 1 : 0
  bucket = module.runnerd_bucket[0].bucket_name

  # An image's ID covers what was asked for, not the versions the packages had on the day of the build. A week, and
  # the next host that needs the image builds it again, with newer packages.
  rule {
    id     = "slot-images"
    status = "Enabled"
    filter {
      prefix = local.runnerd_images_prefix
    }
    expiration {
      days = 7
    }
  }

  # A holder renews its lock several times a minute, and deletes it at the end. One left for a day has no holder.
  rule {
    id     = "locks"
    status = "Enabled"
    filter {
      prefix = local.runnerd_locks_prefix
    }
    expiration {
      days = 1
    }
  }

  # The parts of an upload whose host died before it completed or aborted it.
  rule {
    id     = "unfinished-uploads"
    status = "Enabled"
    filter {}
    abort_incomplete_multipart_upload {
      days_after_initiation = 1
    }
  }
}
