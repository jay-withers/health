# The resource group now belongs to github-repos; dropped from state only.
removed {
  from = azurerm_resource_group.this

  lifecycle {
    destroy = false
  }
}
