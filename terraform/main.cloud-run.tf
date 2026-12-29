resource "google_cloud_run_v2_service" "this" {
  name     = "health"
  location = var.region
  ingress  = "INGRESS_TRAFFIC_ALL"

  # It holds no data, so a replacement is only a redeploy.
  deletion_protection = false

  template {
    service_account = google_service_account.runtime.email

    # One instance: each save read-modify-writes a single document. None between
    # workouts: the cold start is paid once.
    scaling {
      min_instance_count = 0
      max_instance_count = 1
    }

    containers {
      image = local.placeholder_image

      # No `command`: the image's ENTRYPOINT names the script, and a second copy
      # here once went stale under ignore_changes and crash-looped every workload.
      args = ["serve"]

      ports {
        container_port = local.port
      }

      resources {
        limits = {
          cpu    = "1"
          memory = "512Mi"
        }
        cpu_idle          = true
        startup_cpu_boost = true
      }

      dynamic "env" {
        for_each = merge(local.common_env, local.failover_env)
        content {
          name  = env.key
          value = env.value
        }
      }

      # Neither reads storage, or a bucket blip restarts the container.
      startup_probe {
        period_seconds    = 2
        timeout_seconds   = 1
        failure_threshold = 30

        http_get {
          path = "/health"
        }
      }

      liveness_probe {
        period_seconds    = 30
        timeout_seconds   = 5
        failure_threshold = 3

        http_get {
          path = "/health"
        }
      }
    }
  }

  # `make deploy` owns the image and env after the first revision. The whole env
  # list is ignored, so a change to another value here needs a deploy too.
  lifecycle {
    ignore_changes = [
      client,
      client_version,
      template[0].containers[0].image,
      template[0].containers[0].env,
    ]
  }

  depends_on = [google_secret_manager_secret_iam_member.runtime]
}

# Opened on a phone in a gym; the app's own sign-in, Google or the
# passcode, is the front door.
resource "google_cloud_run_v2_service_iam_member" "public" {
  # checkov:skip=CKV_GCP_102: public on purpose, as above.
  name     = google_cloud_run_v2_service.this.name
  location = google_cloud_run_v2_service.this.location
  role     = "roles/run.invoker"
  member   = "allUsers"
}
