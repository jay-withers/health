output "resource_group_name" {
  description = "This project's resource group."
  value       = data.azurerm_resource_group.this.name
}

# From the ingress block: `latest_revision_fqdn` changes with every revision.
output "app_url" {
  description = "The application's stable HTTPS URL. Bookmark this one; it survives deploys."
  value       = "https://${azurerm_container_app.this.ingress[0].fqdn}"
}

output "container_app_name" {
  description = "Name of the container app, which `make deploy` passes to `az containerapp update`."
  value       = azurerm_container_app.this.name
}

output "container_app_job_name" {
  description = "Name of the weekly insight job, which `make deploy` passes to `az containerapp job update`."
  value       = azurerm_container_app_job.insight.name
}

output "container_app_job_garmin_name" {
  description = "Name of the daily Garmin sync job, which `make deploy` passes to `az containerapp job update`."
  value       = azurerm_container_app_job.garmin_sync.name
}

output "container_app_job_backup_name" {
  description = "Name of the nightly backup job, which `make deploy` passes to `az containerapp job update`."
  value       = azurerm_container_app_job.backup.name
}

output "backup_bucket" {
  description = "The backup job's R2 bucket, which `make deploy` sets on it alongside the image."
  value       = var.backup_bucket
}

output "backup_r2_endpoint" {
  description = "The backup bucket's S3 endpoint, which `make deploy` sets on the backup job."
  value       = var.backup_r2_endpoint
}

output "backup_age_recipient" {
  description = "The owner's age public key, which `make deploy` sets on the backup job."
  value       = var.backup_age_recipient
}

output "key_vault_name" {
  description = "Key Vault name, for populating APP-PASSCODE with `az keyvault secret set`."
  value       = azurerm_key_vault.this.name
}

output "identity_client_id" {
  description = "Client ID of the workload identity, which the container receives as `AZURE_CLIENT_ID` and uses to reach Key Vault and the log."
  value       = azurerm_user_assigned_identity.this.client_id
}

# `make deploy` pushes this: `common_env` is under `ignore_changes`.
output "state_container_url" {
  description = "Blob container holding the training log, for `make deploy` and for `health import` run locally."
  value       = "${azurerm_storage_account.log.primary_blob_endpoint}${azurerm_storage_container.log.name}"
}

# Pushed by `make deploy`, as state_container_url.
output "insight_email_from" {
  description = "Sender of the weekly insight email, for `make deploy`."
  value       = var.insight_email_from
}

output "public_url" {
  description = "The URL the insight email links back to, for `make deploy`."
  value       = local.public_url
}

# --- the custom domain --------------------------------------------------------
#
# Both are empty when var.custom_domain_name is unset.

output "custom_domain_url" {
  description = "The bound custom domain, if var.custom_domain_name is set. Empty otherwise."
  value       = var.custom_domain_name != "" ? "https://${var.custom_domain_name}" : ""
}

# The asuid.<label> TXT record's value, which Azure checks during binding.
output "custom_domain_verification_id" {
  description = "Domain verification ID, published as the `asuid.<label>` TXT record before apply."
  value       = azurerm_container_app.this.custom_domain_verification_id
  sensitive   = true
}
