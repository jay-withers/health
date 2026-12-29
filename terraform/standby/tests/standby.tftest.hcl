mock_provider "azurerm" {
  # So a plan knows what Azure would only say after an apply.
  override_during = plan

  mock_resource "azurerm_container_app" {
    defaults = { ingress = { fqdn = "ca-health-dev.example.com" } }
  }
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

run "microsoft_sign_in_has_its_own_long_random_key" {
  command = plan

  assert {
    condition     = random_password.microsoft_sign_in_key.length == 64 && !random_password.microsoft_sign_in_key.special
    error_message = "the key must be long, and plain enough to pass through an environment variable"
  }
  assert {
    condition     = [for each in azurerm_container_app.this.secret : each.name] == [output.microsoft_sign_in_key_secret]
    error_message = "a deploy maps the container app's secret by the name in the output"
  }
}

run "microsoft_sign_in_is_off_until_it_has_a_client_id" {
  command = plan

  variables {
    microsoft_client_id = ""
  }

  assert {
    condition     = output.microsoft_client_id == ""
    error_message = "with no app registration there is nothing to sign in with"
  }
}

run "the_vaults_administrators_may_sign_in" {
  command = plan

  variables {
    key_vault_administrator_object_ids = ["00000000-0000-0000-0000-000000000002", "00000000-0000-0000-0000-000000000003", "00000000-0000-0000-0000-000000000002"]
    microsoft_client_id                = "00000000-0000-0000-0000-00000000000a"
  }

  assert {
    condition     = nonsensitive(output.microsoft_allowed_object_ids) == "00000000-0000-0000-0000-000000000002,00000000-0000-0000-0000-000000000003"
    error_message = "each administrator is listed once"
  }
  assert {
    condition     = issensitive(output.microsoft_allowed_object_ids)
    error_message = "object IDs are personal, and a plan is public"
  }
  assert {
    condition     = output.microsoft_client_id == "00000000-0000-0000-0000-00000000000a"
    error_message = "a deploy needs the client ID"
  }
}

run "a_client_id_that_isnt_a_guid_is_refused" {
  command = plan

  variables {
    microsoft_client_id = "00000000-0000-0000-0000-00000000000A"
  }

  expect_failures = [var.microsoft_client_id]
}

run "people_open_the_standby_at_its_own_address_until_it_is_given_another" {
  command = plan

  variables {
    public_url = ""
  }

  assert {
    condition     = output.public_url == "https://ca-health-dev.example.com" && output.app_url == output.public_url
    error_message = "without a public_url, sign-in returns to the app's own address"
  }
}

run "people_open_the_standby_at_the_public_url_it_is_given" {
  command = plan

  variables {
    public_url = "https://health.example.com"
  }

  assert {
    condition     = output.public_url == "https://health.example.com"
    error_message = "sign-in must return to the address people use"
  }
}

run "a_public_url_with_a_path_is_refused" {
  command = plan

  variables {
    public_url = "https://health.example.com/"
  }

  expect_failures = [var.public_url]
}

run "a_public_url_without_tls_is_refused" {
  command = plan

  variables {
    public_url = "http://health.example.com"
  }

  expect_failures = [var.public_url]
}

run "a_deploy_is_told_who_and_where_the_app_is" {
  command = plan

  override_resource {
    target          = azurerm_user_assigned_identity.app
    override_during = plan
    values = {
      id           = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-health-dev/providers/Microsoft.ManagedIdentity/userAssignedIdentities/uai-health-dev"
      client_id    = "00000000-0000-0000-0000-00000000000b"
      principal_id = "00000000-0000-0000-0000-00000000000c"
    }
  }
  override_resource {
    target          = azurerm_key_vault.this
    override_during = plan
    values = {
      id        = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-health-dev/providers/Microsoft.KeyVault/vaults/kv-health-dev"
      vault_uri = "https://the-vault.example.com/"
    }
  }

  assert {
    condition     = output.app_principal_id == "00000000-0000-0000-0000-00000000000c" && output.app_client_id == "00000000-0000-0000-0000-00000000000b"
    error_message = "the app registration must trust the app's identity, not the one that copies saves"
  }
  assert {
    condition     = output.key_vault_uri == "https://the-vault.example.com/" && output.environment == "dev"
    error_message = "a deploy sets these on the app"
  }
}
