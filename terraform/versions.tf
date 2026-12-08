terraform {
  required_version = ">= 1.9"

  # Partial: per-environment values live in backends/<env>.hcl.
  #   terraform init -backend-config=backends/dev.hcl
  # Anything not touching state must init with -backend=false, or this prompts.
  backend "azurerm" {}

  required_providers {
    azurerm = {
      source  = "hashicorp/azurerm"
      version = "~> 5.0"
    }
    # Unused since the Azure/naming module left, but the plan still needs it
    # to destroy that module's random_string resources from state. Remove it
    # (and its lock entry) in a follow-up once that destroy is applied.
    # tflint-ignore: terraform_unused_required_providers
    random = {
      source  = "hashicorp/random"
      version = "~> 3.0"
    }
  }
}

provider "azurerm" {
  features {
    resource_group {
      prevent_deletion_if_contains_resources = false
    }

    key_vault {
      # Let destroy actually remove the vault rather than leaving a soft-deleted
      # one holding the name.
      purge_soft_delete_on_destroy = true
    }
  }

  use_oidc = true
}
