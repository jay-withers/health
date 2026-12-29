variable "region" {
  description = "Region of everything. Domain mappings need one that supports them, as europe-west1 does."
  type        = string
  default     = "europe-west1"
}

variable "image_proxy" {
  description = "gcp-landingzone's Artifact Registry proxy of ghcr.io (its `repository` output): Cloud Run can't pull from ghcr.io itself."
  type        = string
  default     = "europe-west1-docker.pkg.dev/jaywithers-platform/ghcr"
}

variable "administrators" {
  description = "IAM members (e.g. `user:someone@example.com`) granted read and write on the log bucket's objects, for `make import`, `make show` and the migration."
  type        = set(string)
  default     = []
}

# --- the custom domain --------------------------------------------------------

variable "custom_domain_name" {
  description = "Hostname of the service's hand-made domain mapping, used by Google sign-in and in the links it emails. Empty uses the `run.app` address."
  type        = string
  default     = ""
}

# --- the weekly insight email -------------------------------------------------

variable "insight_email_from" {
  description = "Sender of the weekly insight email, e.g. `Health <insights@jaywithers.uk>`. Must be on a domain verified in Resend. The recipient is the secret `INSIGHT-EMAIL-TO`, not a variable, so the address stays out of the repository and the state."
  type        = string
  default     = ""
}

# --- the nightly off-site backup ----------------------------------------------

variable "backup_bucket" {
  description = "The R2 bucket the backup job writes to (the cloudflare repo's `jw-app-backups`). Empty turns the backup job's selfcheck checks off, and its runs fail as not configured."
  type        = string
  default     = ""
}

variable "backup_r2_endpoint" {
  description = "The bucket's S3 endpoint, `https://<account id>.eu.r2.cloudflarestorage.com` (the cloudflare repo's `backup_bucket` output). Empty leaves the backup job failing until it is set."
  type        = string
  default     = ""
}

variable "backup_age_recipient" {
  description = "The owner's age public key (`age1...`). Every backup is encrypted to it, and its private half stays offline. Empty leaves the backup job failing until it is set."
  type        = string
  default     = ""

  validation {
    condition     = var.backup_age_recipient == "" || can(regex("^age1[0-9a-z]{58}$", var.backup_age_recipient))
    error_message = "An age X25519 public key: age1 followed by 58 lowercase letters and digits."
  }
}

# --- failing over to Azure ----------------------------------------------------

variable "failover_url" {
  description = "Address of the Cloudflare Worker that knows which cloud is active. Empty turns copying to the Azure standby off. Before setting it, the Worker must answer there and `FAILOVER-ADMIN-TOKEN` must be set, or saves are refused and releases roll back."
  type        = string
  default     = ""

  validation {
    condition     = var.failover_url == "" || startswith(var.failover_url, "https://")
    error_message = "failover_url must start with https://: an admin token is sent there."
  }
}

variable "replica" {
  description = "Where saves are copied on Azure, and as whom: terraform/standby's `log_container_url`, `tenant_id` and `replicator_client_id` outputs. Unused while `failover_url` is empty."
  type = object({
    container_url = string
    tenant_id     = string
    client_id     = string
  })
  default = {
    container_url = ""
    tenant_id     = ""
    client_id     = ""
  }
}
