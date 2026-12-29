# The standby's own copies of the few secrets it needs, as Google's are out of reach
# when it is used. Values are set by hand, never through Terraform.
resource "azurerm_key_vault" "this" {
  # checkov:skip=CKV_AZURE_42: purge protection off, so a rebuilt vault can reuse the name.
  # checkov:skip=CKV_AZURE_110: same.
  # checkov:skip=CKV_AZURE_109: no network ACLs: a scale-to-zero app has no static address.
  # checkov:skip=CKV_AZURE_189: same.
  # checkov:skip=CKV2_AZURE_32: no private endpoint, as there is no VNet.
  name                = "kv-health-dev-${local.unique}"
  resource_group_name = data.azurerm_resource_group.this.name
  location            = data.azurerm_resource_group.this.location
  tenant_id           = data.azurerm_client_config.current.tenant_id
  sku_name            = "standard"

  rbac_authorization_enabled    = true
  purge_protection_enabled      = false
  soft_delete_retention_days    = 7
  public_network_access_enabled = true

  tags = local.tags
}

resource "azurerm_management_lock" "key_vault" {
  name       = "lock-${azurerm_key_vault.this.name}"
  scope      = azurerm_key_vault.this.id
  lock_level = "CanNotDelete"
  notes      = "health's standby can't start without the passcode in here. Remove with github-repos' manual-remove-lock."
}

resource "azurerm_role_assignment" "app_secrets_user" {
  scope                = azurerm_key_vault.this.id
  role_definition_name = "Key Vault Secrets User"
  principal_id         = azurerm_user_assigned_identity.app.principal_id
  principal_type       = "ServicePrincipal"
}

# Not "whoever applies": that is the pipeline.
resource "azurerm_role_assignment" "secrets_officer" {
  for_each = toset(var.key_vault_administrator_object_ids)

  scope                = azurerm_key_vault.this.id
  role_definition_name = "Key Vault Secrets Officer"
  principal_id         = each.value
}
