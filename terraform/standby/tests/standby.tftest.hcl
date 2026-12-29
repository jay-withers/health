mock_provider "azurerm" {
  mock_data "azurerm_client_config" {
    defaults = { tenant_id = "00000000-0000-0000-0000-000000000001" }
  }
  mock_data "azurerm_resource_group" {
    defaults = {
      id       = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-health-dev"
      location = "northeurope"
    }
  }
  mock_data "azurerm_container_app_environment" {
    defaults = {
      id = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-platform-dev/providers/Microsoft.App/managedEnvironments/cae-platform-dev"
    }
  }
}

mock_provider "random" {}

variables {
  key_vault_administrator_object_ids = ["00000000-0000-0000-0000-000000000002"]
  google_runtime_account_id          = "123456789012345678901"
}

run "the_copy_is_private_versioned_and_keyless" {
  command = plan

  assert {
    condition     = azurerm_storage_account.log.blob_properties[0].versioning_enabled
    error_message = "every save must stay recoverable"
  }
  assert {
    condition     = !azurerm_storage_account.log.shared_access_key_enabled && !azurerm_storage_account.log.allow_nested_items_to_be_public
    error_message = "the copy must need an Entra identity to read"
  }
  assert {
    condition     = azurerm_storage_container.log.container_access_type == "private"
    error_message = "the container must be private"
  }
}

run "only_healths_google_account_is_trusted" {
  command = plan

  assert {
    condition     = azurerm_federated_identity_credential.google.issuer == "https://accounts.google.com" && azurerm_federated_identity_credential.google.subject == "123456789012345678901"
    error_message = "only health's runtime account may copy saves"
  }
}

run "an_account_email_is_refused" {
  command = plan

  variables {
    google_runtime_account_id = "health@example.iam.gserviceaccount.com"
  }

  expect_failures = [var.google_runtime_account_id]
}

run "one_replica_at_most_and_none_when_idle" {
  command = plan

  assert {
    condition     = azurerm_container_app.this.template[0].min_replicas == 0 && azurerm_container_app.this.template[0].max_replicas == 1
    error_message = "each save rewrites one document, so there is one replica at most"
  }
  assert {
    condition     = length(azurerm_container_app.this.template[0].container[0].command == null ? [] : azurerm_container_app.this.template[0].container[0].command) == 0
    error_message = "args picks the subcommand; command stays the image's"
  }
}
