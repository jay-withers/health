# The daily Garmin sync.
resource "google_cloud_run_v2_job" "garmin" {
  name     = local.job_names.garmin
  location = var.region

  deletion_protection = false

  template {
    task_count = 1

    template {
      service_account = google_service_account.runtime.email
      timeout         = "600s"
      # A retry costs another round of calls against an unofficial API.
      max_retries = 1

      containers {
        image = local.placeholder_image
        args  = ["garmin-sync"]

        resources {
          limits = {
            cpu    = "1"
            memory = "512Mi"
          }
        }

        dynamic "env" {
          for_each = merge(local.common_env, local.failover_env, { CONTAINER_APP_JOB_NAME = local.job_names.garmin })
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

resource "google_cloud_run_v2_job_iam_member" "garmin_scheduler" {
  name     = google_cloud_run_v2_job.garmin.name
  location = google_cloud_run_v2_job.garmin.location
  role     = "roles/run.invoker"
  member   = google_service_account.scheduler.member
}

resource "google_cloud_scheduler_job" "garmin" {
  name   = local.job_names.garmin
  region = var.region

  # 09:00 UTC: last night's sleep only exists once the watch syncs after waking.
  schedule  = "0 9 * * *"
  time_zone = "Etc/UTC"

  http_target {
    http_method = "POST"
    uri         = "https://run.googleapis.com/v2/${google_cloud_run_v2_job.garmin.id}:run"

    oauth_token {
      service_account_email = google_service_account.scheduler.email
    }
  }

  depends_on = [google_cloud_run_v2_job_iam_member.garmin_scheduler]
}
