output "project_id" {
  description = "The project, for `gcloud` and for `GCP_PROJECT` when the CLI runs locally."
  value       = var.project_id
}

output "region" {
  description = "Region of the service and jobs."
  value       = var.region
}

output "image_repository" {
  description = "The app's image, untagged, as Cloud Run pulls it through the proxy."
  value       = local.image_repository
}

output "service_name" {
  description = "The Cloud Run service, which `make deploy` updates."
  value       = google_cloud_run_v2_service.this.name
}

output "job_insight_name" {
  description = "The weekly insight job."
  value       = google_cloud_run_v2_job.insight.name
}

output "job_garmin_name" {
  description = "The daily Garmin sync job."
  value       = google_cloud_run_v2_job.garmin.name
}

output "job_backup_name" {
  description = "The nightly backup job."
  value       = google_cloud_run_v2_job.backup.name
}

output "app_url" {
  description = "The service's own `run.app` URL, which works whatever DNS says."
  value       = google_cloud_run_v2_service.this.uri
}

# Pushed by `make deploy`: the env they are set in is under `ignore_changes`.
output "state_bucket" {
  description = "The bucket holding the training log."
  value       = google_storage_bucket.log.name
}

output "insight_email_from" {
  description = "Sender of the weekly insight email, for `make deploy`."
  value       = var.insight_email_from
}

output "public_url" {
  description = "Where people open the app, for `make deploy`: Google sign-in returns there and the insight email links to it."
  value       = local.public_url
}

output "backup_bucket" {
  description = "The backup job's R2 bucket, which `make deploy` sets on it."
  value       = var.backup_bucket
}

output "backup_r2_endpoint" {
  description = "The backup bucket's S3 endpoint, which `make deploy` sets on the backup job."
  value       = var.backup_r2_endpoint
}

output "backup_age_recipient" {
  description = "The owner's age public key, which `make deploy` sets on the backup job."
  value       = var.backup_age_recipient
}

output "job_replicate_name" {
  description = "The hourly job that catches up copies to the Azure standby."
  value       = google_cloud_run_v2_job.replicate.name
}

output "job_failback_name" {
  description = "The job `make failback` runs."
  value       = google_cloud_run_v2_job.failback.name
}

output "failover_env" {
  description = "The failover settings as `NAME=value` pairs, for `make deploy` and the targets that save to the deployed log. Never empty: off, the values are."
  value       = join(",", [for name in ["REPLICA_CONTAINER_URL", "REPLICA_TENANT_ID", "REPLICA_CLIENT_ID", "FAILOVER_URL"] : "${name}=${local.failover_env[name]}"])
}
