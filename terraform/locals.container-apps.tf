locals {
  # Built by hand: the container's `id` is the data-plane URL, which a role
  # assignment rejects.
  log_container_scope = "${azurerm_storage_account.log.id}/blobServices/default/containers/${azurerm_storage_container.log.name}"

  # A placeholder: Terraform only needs an image to create the app and jobs,
  # and `make deploy` owns it after that (ignore_changes). A job or app that is
  # replaced comes back on this, so run `make deploy` after such an apply.
  image = "ghcr.io/jay-withers/dev-containers/placeholder:latest"

  target_port = 8000

  # The smallest size Container Apps accepts; the app is bound by cold start, not CPU.
  container_cpu    = 0.25
  container_memory = "0.5Gi"

  # Not secrets: the passcode is resolved from Key Vault at runtime.
  common_env = {
    AZURE_CLIENT_ID                       = azurerm_user_assigned_identity.this.client_id
    KEY_VAULT_URI                         = azurerm_key_vault.this.vault_uri
    APPLICATIONINSIGHTS_CONNECTION_STRING = data.azurerm_application_insights.platform.connection_string
    ENVIRONMENT                           = var.environment
    # IMAGE_TAG is set by `make deploy`: the placeholder has no release tag.
    STATE_CONTAINER_URL = "${azurerm_storage_account.log.primary_blob_endpoint}${azurerm_storage_container.log.name}"
  }

  public_url = var.custom_domain_name != "" ? "https://${var.custom_domain_name}" : "https://${azurerm_container_app.this.ingress[0].fqdn}"

  insight_env = merge(local.common_env, {
    INSIGHT_EMAIL_FROM = var.insight_email_from
    PUBLIC_URL         = local.public_url
  })

  # The R2 keys and the drill key are in Key Vault, not here.
  backup_env = merge(local.common_env, {
    BACKUP_BUCKET        = var.backup_bucket
    BACKUP_R2_ENDPOINT   = var.backup_r2_endpoint
    BACKUP_AGE_RECIPIENT = var.backup_age_recipient
  })
}
