# No uptime check: it would keep waking a service that scales to zero.
resource "google_monitoring_notification_channel" "email" {
  display_name = "health alerts"
  type         = "email"

  labels = {
    email_address = var.alert_email_address
  }
}

resource "google_monitoring_alert_policy" "job_failed" {
  display_name          = "health: a job run failed"
  combiner              = "OR"
  notification_channels = [google_monitoring_notification_channel.email.id]

  conditions {
    display_name = "A Cloud Run job execution failed"

    condition_threshold {
      filter          = "resource.type = \"cloud_run_job\" AND metric.type = \"run.googleapis.com/job/completed_execution_count\" AND metric.labels.result = \"failed\""
      comparison      = "COMPARISON_GT"
      threshold_value = 0
      duration        = "0s"

      aggregations {
        alignment_period   = "300s"
        per_series_aligner = "ALIGN_DELTA"
      }
    }
  }
}

# Cloud Run has no restart metric, so its own log lines are what say a container died.
resource "google_monitoring_alert_policy" "service_crashed" {
  display_name          = "health: the service's container crashed"
  combiner              = "OR"
  notification_channels = [google_monitoring_notification_channel.email.id]

  conditions {
    display_name = "The container exited, was killed or failed a probe"

    condition_matched_log {
      filter = <<-EOT
        resource.type="cloud_run_revision"
        resource.labels.service_name="${google_cloud_run_v2_service.this.name}"
        textPayload=~"Container called exit[(][1-9]|Container terminated on signal|Memory limit of|probe failed"
      EOT
    }
  }

  # Required for a log-based condition; also stops a crash loop sending a mail a minute.
  alert_strategy {
    notification_rate_limit {
      period = "3600s"
    }
  }
}

# The line only a real backup logs. An execution count is also reset by smoke's selfcheck
# and by the placeholder image, which succeed without copying anything.
resource "google_logging_metric" "backup_succeeded" {
  name   = "health_backup_succeeded"
  filter = <<-EOT
    resource.type="cloud_run_job"
    resource.labels.job_name="${local.job_names.backup}"
    jsonPayload.message="backup: all documents copied and verified"
  EOT

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
  }
}

# A job that never runs fails nothing, so the backup is also watched for silence.
# PromQL because a metric-absence condition can't look back more than 23.5 hours.
resource "google_monitoring_alert_policy" "backup_missing" {
  display_name          = "health: no successful backup in 25 hours"
  combiner              = "OR"
  notification_channels = [google_monitoring_notification_channel.email.id]

  conditions {
    display_name = "No successful ${local.job_names.backup} run"

    condition_prometheus_query_language {
      # `or vector(0)` covers no series at all, which is how a dead job looks.
      query               = "(max(max_over_time(logging_googleapis_com:user_${google_logging_metric.backup_succeeded.name}{monitored_resource=\"cloud_run_job\"}[25h])) or vector(0)) < 1"
      evaluation_interval = "900s"
      # A new log-based metric isn't known to Monitoring until it has counted something.
      disable_metric_validation = true
    }
  }
}
