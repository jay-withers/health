terraform {
  required_version = ">= 1.9"

  # Partial: per-environment values live in backends/<env>.hcl.
  # Anything not touching state must init with -backend=false, or this prompts.
  backend "gcs" {}

  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 8.0"
    }
  }
}

provider "google" {
  project = var.project_id
  region  = var.region

  default_labels = {
    environment = var.environment
    managed-by  = "terraform"
    repo        = "health"
  }
}
