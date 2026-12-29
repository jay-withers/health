terraform {
  required_version = ">= 1.9"

  # In Azure, not beside the Google root's: a Google outage must not block this.
  backend "azurerm" {
    resource_group_name  = "rg-tfstate-shared"
    storage_account_name = "sttfsharedjw2"
    container_name       = "health"
    key                  = "standby.terraform.tfstate"
    use_oidc             = true
    use_azuread_auth     = true
  }

  required_providers {
    azurerm = {
      source  = "hashicorp/azurerm"
      version = "~> 5.0"
    }
    random = {
      source  = "hashicorp/random"
      version = "~> 3.0"
    }
  }
}

provider "azurerm" {
  features {}

  use_oidc = true

  # Storage is Entra-only, and the provider otherwise falls back to key auth for
  # ancillary properties, which fails with KeyBasedAuthenticationNotPermitted.
  storage_use_azuread = true
}
