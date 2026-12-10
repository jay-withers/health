# What the service and jobs run as. Its only grants are on the log bucket and
# the secrets: the pipeline has no project IAM to give it more.
resource "google_service_account" "runtime" {
  account_id   = "health"
  display_name = "health runtime"
}

# What Cloud Scheduler calls the jobs as.
resource "google_service_account" "scheduler" {
  account_id   = "health-scheduler"
  display_name = "health scheduler"
}
