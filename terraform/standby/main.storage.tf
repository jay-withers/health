resource "random_string" "unique" {
  length  = 4
  special = false
  upper   = false
}

# The standby's copy of the log, written by Google on each save.
resource "azurerm_storage_account" "log" {
  # prevent_destroy: after a failover this holds saves that exist nowhere else.
  #
  # checkov:skip=CKV_AZURE_206: LRS on purpose. This is already the second cloud's copy.
  # checkov:skip=CKV_AZURE_59: public network access stays on: neither Cloud Run nor a
  #   Consumption-only Container Apps environment has a VNet or a static address.
  # checkov:skip=CKV_AZURE_33: no queues are used.
  # checkov:skip=CKV2_AZURE_1: platform-managed keys are enough for this.
  # checkov:skip=CKV2_AZURE_32: no private endpoint, as above.
  # checkov:skip=CKV2_AZURE_33: no private endpoint, as above.
  # checkov:skip=CKV2_AZURE_47: public access as above.
  name                = "sthealthdev${local.unique}"
  resource_group_name = data.azurerm_resource_group.this.name
  location            = data.azurerm_resource_group.this.location

  account_tier             = "Standard"
  account_kind             = "StorageV2"
  account_replication_type = "LRS"

  min_tls_version                 = "TLS1_2"
  https_traffic_only_enabled      = true
  allow_nested_items_to_be_public = false
  public_network_access           = "Enabled"

  # Entra ID only: no key or SAS to leak.
  shared_access_key_enabled = false

  blob_properties {
    versioning_enabled = true

    delete_retention_policy {
      days = 30
    }
    container_delete_retention_policy {
      days = 30
    }
  }

  lifecycle {
    prevent_destroy = true
  }

  tags = local.tags
}

# The pipeline can create a lock but not remove one: that is github-repos'
# manual-remove-lock workflow.
resource "azurerm_management_lock" "log" {
  name       = "lock-${azurerm_storage_account.log.name}"
  scope      = azurerm_storage_account.log.id
  lock_level = "CanNotDelete"
  notes      = "health's failover copy of the training log. Remove with github-repos' manual-remove-lock."
}

# tflint-ignore: azurerm_resources_missing_prevent_destroy
resource "azurerm_storage_container" "log" {
  # checkov:skip=CKV2_AZURE_21: no read logging: it would fill the shared workspace's
  #   small daily quota with a line for every page load.
  name                  = "log"
  storage_account_id    = azurerm_storage_account.log.id
  container_access_type = "private"
}

resource "azurerm_role_assignment" "log" {
  for_each = {
    app        = azurerm_user_assigned_identity.app.principal_id
    replicator = azurerm_user_assigned_identity.replicator.principal_id
  }

  scope                = local.log_container_scope
  role_definition_name = "Storage Blob Data Contributor"
  principal_id         = each.value
  # Stated: looking up a just-created identity fails intermittently.
  principal_type = "ServicePrincipal"
}

resource "azurerm_role_assignment" "log_administrator" {
  for_each = toset(var.key_vault_administrator_object_ids)

  scope                = local.log_container_scope
  role_definition_name = "Storage Blob Data Contributor"
  principal_id         = each.value
}
