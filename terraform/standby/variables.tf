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

variable "microsoft_client_id" {
  description = "Client ID of the Microsoft app registration, which the commands from `make microsoft-sign-in` create. Empty hides the button, leaving the passcode."
  type        = string
  default     = ""

  validation {
    condition     = var.microsoft_client_id == "" || can(regex("^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$", var.microsoft_client_id))
    error_message = "microsoft_client_id must be empty or a lower-case GUID."
  }
}

variable "public_url" {
  description = "Where people open the standby, which signing in with Microsoft returns to: an https origin with no trailing slash. Empty means its own address."
  type        = string
  default     = ""

  validation {
    condition     = var.public_url == "" || can(regex("^https://[a-z0-9.-]+$", var.public_url))
    error_message = "public_url must be empty or an https origin, such as https://health.example.com."
  }
}
