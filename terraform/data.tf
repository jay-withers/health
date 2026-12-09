data "azurerm_client_config" "current" {}

# Resolved by name rather than from the platform's state, so a plan fails
# against an environment the platform hasn't been applied to.
data "azurerm_container_app_environment" "platform" {
  name                = var.platform_environment_name
  resource_group_name = var.platform_resource_group_name
}

data "azurerm_application_insights" "platform" {
  name                = var.platform_app_insights_name
  resource_group_name = var.platform_resource_group_name
}

# Created by github-repos, with the pipeline identity's grants on it.
data "azurerm_resource_group" "this" {
  name = local.names.resource_group
}
