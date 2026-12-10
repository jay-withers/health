variable "environment" {
  description = "Deployment environment."
  type        = string

  validation {
    condition     = contains(["dev", "stg", "prd"], var.environment)
    error_message = "environment must be one of: dev, stg, prd."
  }
}

variable "project_id" {
  description = "The Google Cloud project, created by gcp-landingzone. The log bucket is named after it."
  type        = string
}

variable "alert_email_address" {
  description = "Where monitoring alerts are emailed. Not committed: CI reads it from the TF_VAR_ALERT_EMAIL_ADDRESS variable on the `dev` environment; a local plan needs TF_VAR_alert_email_address exported."
  type        = string
  sensitive   = true
}
