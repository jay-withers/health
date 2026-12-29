# The weekly AI insight. A job, not an in-process timer: the service scales to zero.
resource "google_cloud_run_v2_job" "insight" {
  name     = local.job_names.insight
  location = var.region

  deletion_protection = false

  template {
    task_count = 1

    template {
      service_account = google_service_account.runtime.email
      timeout         = "300s"
      # A retry costs another Gemini call.
      max_retries = 1

      containers {
        image = local.placeholder_image
        args  = ["insight", "--email"]

        resources {
          limits = {
            cpu    = "1"
            memory = "512Mi"
          }
        }

        dynamic "env" {
          for_each = merge(local.insight_env, local.failover_env, { CONTAINER_APP_JOB_NAME = local.job_names.insight })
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

resource "google_cloud_run_v2_job_iam_member" "insight_scheduler" {
  name     = google_cloud_run_v2_job.insight.name
  location = google_cloud_run_v2_job.insight.location
  role     = "roles/run.invoker"
  member   = google_service_account.scheduler.member
}

resource "google_cloud_scheduler_job" "insight" {
  name   = local.job_names.insight
  region = var.region

  # Sunday 20:00 UTC: the week is done, and it's ready before the next session.
  schedule  = "0 20 * * 0"
  time_zone = "Etc/UTC"

  http_target {
    http_method = "POST"
    uri         = "https://run.googleapis.com/v2/${google_cloud_run_v2_job.insight.id}:run"

    oauth_token {
      service_account_email = google_service_account.scheduler.email
    }
  }

  depends_on = [google_cloud_run_v2_job_iam_member.insight_scheduler]
}
