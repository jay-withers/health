# Per-project: this identity reads the passcode and writes the training log.
resource "azurerm_user_assigned_identity" "this" {
  name                = local.names.user_assigned_identity
  resource_group_name = data.azurerm_resource_group.this.name
  location            = data.azurerm_resource_group.this.location
  tags                = local.tags
}
