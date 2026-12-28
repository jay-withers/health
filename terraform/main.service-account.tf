# What the service and jobs run as. Its grants here are only on the log bucket and
# the secrets. The pipeline has no project IAM, so gcp-landingzone grants its right
# to call Gemini.
resource "google_service_account" "runtime" {
  account_id   = "health"
  display_name = "health runtime"
}

# What Cloud Scheduler calls the jobs as.
resource "google_service_account" "scheduler" {
  account_id   = "health-scheduler"
  display_name = "health scheduler"
}
