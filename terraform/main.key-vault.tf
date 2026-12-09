resource "azurerm_key_vault" "this" {
  # checkov:skip=CKV_AZURE_42: purge protection deliberately off — see below.
  # checkov:skip=CKV_AZURE_110: same.
  # checkov:skip=CKV_AZURE_109: no network ACLs — see CKV_AZURE_189.
  # checkov:skip=CKV_AZURE_189: public access stays enabled. Restricting it needs a
  #   private endpoint (a standing monthly cost, and there is no VNet — the shared
  #   Container Apps environment is Consumption-only) or a static egress IP a
  #   scale-to-zero container app does not have.
  # checkov:skip=CKV2_AZURE_32: no private endpoint, as above.
  name                = local.names.key_vault
  resource_group_name = data.azurerm_resource_group.this.name
  location            = data.azurerm_resource_group.this.location
  tenant_id           = data.azurerm_client_config.current.tenant_id
  sku_name            = "standard"

  rbac_authorization_enabled = true

  # Off, so destroy removes the vault rather than leaving its name soft-deleted.
  purge_protection_enabled   = false
  soft_delete_retention_days = 7

  # Stated because the skip above relies on it.
  public_network_access_enabled = true

  tags = local.tags
}

resource "azurerm_role_assignment" "identity_secrets_user" {
  scope                = azurerm_key_vault.this.id
  role_definition_name = "Key Vault Secrets User"
  principal_id         = azurerm_user_assigned_identity.this.principal_id
  # Stated: looking up a just-created identity fails intermittently.
  principal_type = "ServicePrincipal"
}

# Not "whoever applies": cd-terraform would move the grant to its own identity.
# No secret values in Terraform; see the README for setting them.
resource "azurerm_role_assignment" "deployer_secrets_officer" {
  for_each = toset(var.key_vault_administrator_object_ids)

  scope                = azurerm_key_vault.this.id
  role_definition_name = "Key Vault Secrets Officer"
  principal_id         = each.value
  principal_type       = "User"
  # A role assignment's description can't change in place.
  description = "Sets gym-log secret values by hand; see the gym-log README"
}
