# The training log: one small JSON document, read and written whole, so a blob.
resource "azurerm_storage_account" "log" {
  # prevent_destroy: the log is years of history that exists nowhere else.
  # `terraform destroy` fails until this is removed by hand, on purpose.
  #
  # checkov:skip=CKV_AZURE_206: LRS on purpose. LRS is already eleven nines of
  #   durability within the region; the realistic risk to this document is a bad
  #   write or an accidental delete, which versioning and the retention policies
  #   below cover and which geo-redundancy would not.
  # checkov:skip=CKV_AZURE_59: public network access stays enabled, for the same
  #   reason as the Key Vault — a scale-to-zero container app on a
  #   Consumption-only shared environment has neither a VNet to peer nor a
  #   static egress IP to allow.
  # checkov:skip=CKV_AZURE_33: no queues are used, so queue logging has nothing
  #   to log.
  # checkov:skip=CKV2_AZURE_1: platform-managed keys. A CMK needs a second Key
  #   Vault key, rotation and a managed identity grant on it, to protect a list
  #   of how much someone lifted.
  # checkov:skip=CKV2_AZURE_33: no private endpoint, as above.
  # checkov:skip=CKV2_AZURE_47: public access as above.
  name                = local.names.storage_account
  resource_group_name = data.azurerm_resource_group.this.name
  location            = data.azurerm_resource_group.this.location

  account_tier             = "Standard"
  account_kind             = "StorageV2"
  account_replication_type = "LRS"

  min_tls_version                 = "TLS1_2"
  https_traffic_only_enabled      = true
  allow_nested_items_to_be_public = false
  public_network_access           = "Enabled"

  # Entra ID only: no key or SAS to leak. `az storage blob` needs `--auth-mode login`.
  shared_access_key_enabled = false

  blob_properties {
    # Every save becomes a version: the undo the app doesn't otherwise have.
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

# The lock also stops a portal or CLI delete. The pipeline can create it but not
# remove it; that is github-repos' manual-remove-lock workflow.
resource "azurerm_management_lock" "log" {
  name       = "lock-${azurerm_storage_account.log.name}"
  scope      = azurerm_storage_account.log.id
  lock_level = "CanNotDelete"
  notes      = "The training log: every session recorded, which cannot be rebuilt. Remove with github-repos' manual-remove-lock."
}

# tflint-ignore: azurerm_resources_missing_prevent_destroy
resource "azurerm_storage_container" "log" {
  # No prevent_destroy: the account above already blocks the destroy.
  #
  # checkov:skip=CKV2_AZURE_21: no blob read logging. It would land in the shared
  #   Log Analytics workspace, whose `daily_quota_gb = 0.15` is split across every
  #   tenant on the platform — spent on recording that a page load read one file.
  name                  = "state"
  storage_account_id    = azurerm_storage_account.log.id
  container_access_type = "private"
}

# Scoped to the container: the identity has no reason to reach any other.
resource "azurerm_role_assignment" "identity_log_contributor" {
  scope                = local.log_container_scope
  role_definition_name = "Storage Blob Data Contributor"
  principal_id         = azurerm_user_assigned_identity.this.principal_id
  # Stated: looking up a just-created identity fails intermittently.
  principal_type = "ServicePrincipal"
}

# For `health import` and `health show`, run locally against the real blob.
resource "azurerm_role_assignment" "deployer_log_contributor" {
  for_each = toset(var.key_vault_administrator_object_ids)

  scope                = local.log_container_scope
  role_definition_name = "Storage Blob Data Contributor"
  principal_id         = each.value
  principal_type       = "User"
  # A role assignment's description can't change in place.
  description = "Reads and edits the training log by hand (gymlog import/show)"
}
