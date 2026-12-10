# A job here rather than a workflow: this account already reads the log.
resource "google_cloud_run_v2_job" "backup" {
  name     = local.job_names.backup
  location = var.region

  deletion_protection = false

  template {
    task_count = 1

    template {
      service_account = google_service_account.runtime.email
      timeout         = "300s"
      # A retry writes a second copy under its own dated key.
      max_retries = 1

      containers {
        image = local.placeholder_image
        args  = ["backup"]

        resources {
          limits = {
            cpu    = "1"
            memory = "512Mi"
          }
        }

        dynamic "env" {
          for_each = merge(local.backup_env, { CONTAINER_APP_JOB_NAME = local.job_names.backup })
          content {
            name  = env.key
            value = env.value
          }
        }
      }
    }
  }

  lifecycle {
    ignore_changes = [
      client,
      client_version,
      template[0].template[0].containers[0].image,
      template[0].template[0].containers[0].env,
    ]
  }

  depends_on = [google_secret_manager_secret_iam_member.runtime]
}

resource "google_cloud_run_v2_job_iam_member" "backup_scheduler" {
  name     = google_cloud_run_v2_job.backup.name
  location = google_cloud_run_v2_job.backup.location
  role     = "roles/run.invoker"
  member   = google_service_account.scheduler.member
}

resource "google_cloud_scheduler_job" "backup" {
  name   = local.job_names.backup
  region = var.region

  # 02:30 UTC, after the day's sessions and before the 09:00 Garmin sync.
  schedule  = "30 2 * * *"
  time_zone = "Etc/UTC"

  http_target {
    http_method = "POST"
    uri         = "https://run.googleapis.com/v2/${google_cloud_run_v2_job.backup.id}:run"

    oauth_token {
      service_account_email = google_service_account.scheduler.email
    }
  }

  depends_on = [google_cloud_run_v2_job_iam_member.backup_scheduler]
}
