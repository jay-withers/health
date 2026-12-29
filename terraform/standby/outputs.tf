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
  value       = "https://${azurerm_container_app.this.ingress[0].fqdn}"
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
