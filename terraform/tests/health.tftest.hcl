mock_provider "google" {}

variables {
  environment         = "dev"
  project_id          = "test-project"
  alert_email_address = "alerts@example.com"
  administrators      = ["user:admin@example.com"]
  custom_domain_name  = "health.example.com"
  insight_email_from  = "Health <insights@example.com>"
  backup_bucket       = "test-backups"
  replica = {
    container_url = "https://test.blob.core.windows.net/log"
    tenant_id     = "test-tenant"
    client_id     = "test-client"
  }
}

run "the_log_bucket_is_private_and_keeps_old_versions" {
  command = plan

  assert {
    condition     = google_storage_bucket.log.name == "test-project-log"
    error_message = "unexpected bucket name"
  }
  assert {
    condition     = google_storage_bucket.log.versioning[0].enabled
    error_message = "the log bucket must be versioned"
  }
  assert {
    condition     = google_storage_bucket.log.soft_delete_policy[0].retention_duration_seconds == 2592000
    error_message = "soft delete must keep 30 days"
  }
  assert {
    condition     = google_storage_bucket.log.public_access_prevention == "enforced" && google_storage_bucket.log.uniform_bucket_level_access
    error_message = "the log bucket must not be able to go public"
  }
  assert {
    condition     = !google_storage_bucket.log.force_destroy
    error_message = "a destroy must not empty the log bucket"
  }
}

run "every_secret_is_a_container_the_runtime_account_can_read" {
  command = plan

  assert {
    condition     = keys(google_secret_manager_secret.this) == keys(google_secret_manager_secret_iam_member.runtime) && length(google_secret_manager_secret.this) == 12 && length(setintersection(keys(google_secret_manager_secret.this), ["FAILOVER-ADMIN-TOKEN", "GOOGLE-SIGN-IN", "MCP-TOKEN", "SENTRY-DSN"])) == 4
    error_message = "each secret needs its own accessor grant"
  }
  assert {
    condition     = alltrue([for m in google_secret_manager_secret_iam_member.runtime : m.role == "roles/secretmanager.secretAccessor"])
    error_message = "the runtime account only reads secrets"
  }
}

run "one_instance_scales_to_zero_and_names_only_a_subcommand" {
  command = plan

  assert {
    condition     = google_cloud_run_v2_service.this.template[0].scaling[0].min_instance_count == 0 && google_cloud_run_v2_service.this.template[0].scaling[0].max_instance_count == 1
    error_message = "each save rewrites one document, so there is one instance at most"
  }
  assert {
    condition     = google_cloud_run_v2_service.this.template[0].containers[0].command == null && google_cloud_run_v2_service.this.template[0].containers[0].args == tolist(["serve"])
    error_message = "args picks the subcommand; command stays the image's"
  }
  assert {
    condition     = google_cloud_run_v2_service.this.template[0].containers[0].startup_probe[0].http_get[0].path == "/health"
    error_message = "probes must not read storage"
  }
  assert {
    condition     = google_cloud_run_v2_service.this.template[0].containers[0].image == "europe-west1-docker.pkg.dev/jaywithers-platform/ghcr/jay-withers/dev-containers/placeholder:latest"
    error_message = "the first revision is the placeholder, through the proxy"
  }
}

run "each_job_runs_on_its_cron_and_the_placeholder_exits" {
  command = plan

  assert {
    condition     = google_cloud_scheduler_job.insight.schedule == "0 20 * * 0" && google_cloud_scheduler_job.garmin.schedule == "0 9 * * *" && google_cloud_scheduler_job.backup.schedule == "30 2 * * *"
    error_message = "unexpected schedule"
  }
  assert {
    condition = alltrue([
      for job in [google_cloud_run_v2_job.insight, google_cloud_run_v2_job.garmin, google_cloud_run_v2_job.backup, google_cloud_run_v2_job.replicate, google_cloud_run_v2_job.failback] :
      one([for e in job.template[0].template[0].containers[0].env : e.value if e.name == "CONTAINER_APP_JOB_NAME"]) == job.name
    ])
    error_message = "without it the placeholder serves forever and every run times out"
  }
  assert {
    condition     = [for e in google_cloud_run_v2_job.backup.template[0].template[0].containers[0].env : e.value if e.name == "BACKUP_BUCKET"] == ["test-backups"]
    error_message = "the backup job needs its bucket"
  }
  assert {
    condition     = [for e in google_cloud_run_v2_job.insight.template[0].template[0].containers[0].env : e.value if e.name == "PUBLIC_URL"] == ["https://health.example.com"]
    error_message = "the email links to the custom domain"
  }
}

run "the_backup_alert_watches_a_line_only_a_real_backup_logs" {
  command = plan

  assert {
    condition     = strcontains(google_logging_metric.backup_succeeded.filter, "resource.labels.job_name=\"health-backup\"")
    error_message = "only the backup job's lines count"
  }
  assert {
    condition     = strcontains(google_monitoring_alert_policy.backup_missing.conditions[0].condition_prometheus_query_language[0].query, "logging_googleapis_com:user_${google_logging_metric.backup_succeeded.name}{")
    error_message = "an execution count is also reset by smoke's selfcheck and placeholder runs"
  }
}

run "visitors_are_counted_apart_from_the_workers_checks" {
  command = plan

  assert {
    condition     = strcontains(google_logging_metric.visitor_requests.filter, "NOT httpRequest.requestUrl=~\"^https?://[^/]+/ready([?]|$)\"")
    error_message = "the Worker asks /ready each minute, which would hide a visitor's errors"
  }
  assert {
    condition     = google_logging_metric.visitor_requests.value_extractor == "REGEXP_EXTRACT(httpRequest.latency, \"^([0-9.]+)s$\")"
    error_message = "a latency is logged as text such as 0.25s, and one that isn't a number is dropped"
  }
}

run "copying_to_the_standby_is_off_until_the_worker_has_an_address" {
  command = plan

  assert {
    condition     = google_cloud_scheduler_job.replicate.paused && !google_monitoring_alert_policy.replica_behind.enabled
    error_message = "off, every hourly run would fail and the alert would fire"
  }
  assert {
    condition     = output.failover_env == "REPLICA_CONTAINER_URL=,REPLICA_TENANT_ID=,REPLICA_CLIENT_ID=,FAILOVER_URL="
    error_message = "all empty, so that a deploy also turns it off again"
  }
}

run "one_address_turns_on_the_copy_its_job_and_its_alert" {
  command = plan

  variables {
    failover_url = "https://failover.example.com"
  }

  assert {
    condition     = !google_cloud_scheduler_job.replicate.paused && google_monitoring_alert_policy.replica_behind.enabled
    error_message = "copying needs its hourly catch-up and its alert"
  }
  assert {
    condition     = output.failover_env == "REPLICA_CONTAINER_URL=https://test.blob.core.windows.net/log,REPLICA_TENANT_ID=test-tenant,REPLICA_CLIENT_ID=test-client,FAILOVER_URL=https://failover.example.com"
    error_message = "a half-set process refuses every save"
  }
  assert {
    condition     = google_cloud_run_v2_job.failback.template[0].template[0].max_retries == 0
    error_message = "a failback that stopped is for a person to read, not to repeat"
  }
}

run "a_plain_http_worker_is_refused" {
  command = plan

  variables {
    failover_url = "http://failover.example.com"
  }

  expect_failures = [var.failover_url]
}

run "the_alert_address_stays_out_of_the_plan" {
  command = plan

  assert {
    condition     = issensitive(google_monitoring_notification_channel.email.labels["email_address"])
    error_message = "plans of this public repo are posted on PRs"
  }
}
