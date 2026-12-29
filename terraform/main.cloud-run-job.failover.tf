# Catches up copies to the Azure standby that a save couldn't make.
resource "google_cloud_run_v2_job" "replicate" {
  name     = local.job_names.replicate
  location = var.region

  deletion_protection = false

  template {
    task_count = 1

    template {
      service_account = google_service_account.runtime.email
      timeout         = "300s"
      max_retries     = 1

      containers {
        image = local.placeholder_image
        args  = ["replicate"]

        resources {
          limits = {
            cpu    = "1"
            memory = "512Mi"
          }
        }

        dynamic "env" {
          for_each = merge(local.failover_job_env, { CONTAINER_APP_JOB_NAME = local.job_names.replicate })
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

resource "google_cloud_run_v2_job_iam_member" "replicate_scheduler" {
  name     = google_cloud_run_v2_job.replicate.name
  location = google_cloud_run_v2_job.replicate.location
  role     = "roles/run.invoker"
  member   = google_service_account.scheduler.member
}

resource "google_cloud_scheduler_job" "replicate" {
  name   = local.job_names.replicate
  region = var.region

  # Off, it exits 1.
  paused = !local.failover_on

  # Off the hour, clear of the other jobs.
  schedule  = "17 * * * *"
  time_zone = "Etc/UTC"

  http_target {
    http_method = "POST"
    uri         = "https://run.googleapis.com/v2/${google_cloud_run_v2_job.replicate.id}:run"

    oauth_token {
      service_account_email = google_service_account.scheduler.email
    }
  }

  depends_on = [google_cloud_run_v2_job_iam_member.replicate_scheduler]
}

# Brings the standby's saves home. No schedule: `make failback` runs it.
resource "google_cloud_run_v2_job" "failback" {
  name     = local.job_names.failback
  location = var.region

  deletion_protection = false

  template {
    task_count = 1

    template {
      service_account = google_service_account.runtime.email
      timeout         = "600s"
      # One that stops is for a person to read, not to repeat.
      max_retries = 0

      containers {
        image = local.placeholder_image
        args  = ["failback"]

        resources {
          limits = {
            cpu    = "1"
            memory = "512Mi"
          }
        }

        dynamic "env" {
          for_each = merge(local.failover_job_env, { CONTAINER_APP_JOB_NAME = local.job_names.failback })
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
