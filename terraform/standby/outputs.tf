output "resource_group_name" {
  description = "The standby's resource group."
  value       = data.azurerm_resource_group.this.name
}

output "container_app_name" {
  description = "The standby's container app."
  value       = azurerm_container_app.this.name
}

output "app_url" {
  description = "The standby's own address, which stays the same across deploys."
  value       = local.app_url
}

output "key_vault_name" {
  description = "The vault the standby's secrets are set in by hand."
  value       = azurerm_key_vault.this.name
}

output "log_container_url" {
  description = "The blob container Google copies saves to and the standby works from."
  value       = local.log_container_url
}

output "app_client_id" {
  description = "Client ID of the identity the standby runs as."
  value       = azurerm_user_assigned_identity.app.client_id
}

output "replicator_client_id" {
  description = "Client ID of the identity health on Google copies its saves as."
  value       = azurerm_user_assigned_identity.replicator.client_id
}

output "tenant_id" {
  description = "The Entra tenant health on Google signs in to, to copy its saves."
  value       = data.azurerm_client_config.current.tenant_id
}

output "app_principal_id" {
  description = "Principal ID of the identity the standby runs as, which the Microsoft app registration trusts (`make microsoft-sign-in`)."
  value       = azurerm_user_assigned_identity.app.principal_id
}

output "key_vault_uri" {
  description = "The vault the standby reads its secrets from."
  value       = azurerm_key_vault.this.vault_uri
}

output "environment" {
  description = "The environment's name, which the standby reports on `/healthz`."
  value       = local.environment
}

output "public_url" {
  description = "Where people open the standby, which signing in with Microsoft returns to."
  value       = var.public_url != "" ? var.public_url : local.app_url
}

output "microsoft_client_id" {
  description = "Client ID of the Microsoft app registration. Empty while signing in with Microsoft is off."
  value       = var.microsoft_client_id
}

output "microsoft_allowed_object_ids" {
  description = "Who may sign in with Microsoft. Sensitive, to stay out of a public PR's plan."
  value       = join(",", distinct(var.key_vault_administrator_object_ids))
  sensitive   = true
}

output "microsoft_sign_in_key_secret" {
  description = "Name of the container app secret `make deploy-standby` maps to `MICROSOFT_SIGN_IN_KEY`. Missing until the secret exists."
  value       = local.microsoft_sign_in_key_secret

  depends_on = [azurerm_container_app.this]
}
