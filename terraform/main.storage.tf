# The training log: one small JSON document, read and written whole.
resource "google_storage_bucket" "log" {
  # prevent_destroy: the log is years of history that exists nowhere else.
  #
  # checkov:skip=CKV_GCP_62: access logs would record every page load's read of one file.
  name     = "${var.project_id}-log"
  location = var.region

  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = false

  # Every save becomes a version: the undo the app doesn't otherwise have.
  versioning {
    enabled = true
  }

  soft_delete_policy {
    retention_duration_seconds = 30 * 24 * 60 * 60
  }

  lifecycle {
    prevent_destroy = true
  }
}

resource "google_storage_bucket_iam_member" "runtime" {
  bucket = google_storage_bucket.log.name
  role   = "roles/storage.objectUser"
  member = google_service_account.runtime.member
}

resource "google_storage_bucket_iam_member" "administrators" {
  for_each = var.administrators

  bucket = google_storage_bucket.log.name
  role   = "roles/storage.objectUser"
  member = each.value
}
