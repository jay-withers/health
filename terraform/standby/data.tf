data "azurerm_client_config" "current" {}

# Resolved by name rather than from the platform's state.
data "azurerm_container_app_environment" "platform" {
  name                = var.platform_environment_name
  resource_group_name = var.platform_resource_group_name
}

# Created by github-repos, with the pipeline identity's grants on it.
data "azurerm_resource_group" "this" {
  name = "rg-health-dev"
}
