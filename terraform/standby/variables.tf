variable "key_vault_administrator_object_ids" {
  description = "Entra object IDs that may set the standby's secrets and read or repair its copy of the log. Not committed: CI reads it from the TF_VAR_KEY_VAULT_ADMINISTRATOR_OBJECT_IDS secret github-repos sets on the `dev` environment; a local plan needs TF_VAR_key_vault_administrator_object_ids exported."
  type        = list(string)
}

variable "google_runtime_account_id" {
  description = "The numeric unique ID of the Google service account health runs as (`gcloud iam service-accounts describe`). It alone may copy saves here from Google. A recreated account has a new one."
  type        = string

  validation {
    condition     = can(regex("^[0-9]{21}$", var.google_runtime_account_id))
    error_message = "The unique ID is 21 digits, not the account's email address."
  }
}

variable "platform_resource_group_name" {
  description = "Resource group holding the shared Container Apps environment."
  type        = string
  default     = "rg-platform-dev"
}

variable "platform_environment_name" {
  description = "Name of the shared Container Apps environment the standby runs on."
  type        = string
  default     = "cae-platform-dev"
}
