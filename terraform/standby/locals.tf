locals {
  tags = {
    environment = "dev"
    managed-by  = "terraform"
    repo        = "health"
  }

  # Vault and storage account names are global.
  unique = random_string.unique.result

  # `make deploy` owns the image after the first apply.
  placeholder_image = "ghcr.io/jay-withers/dev-containers/placeholder:latest"

  port = 8000

  # Built by hand: the container's `id` is the data-plane URL, which a role
  # assignment rejects.
  log_container_scope = "${azurerm_storage_account.log.id}/blobServices/default/containers/${azurerm_storage_container.log.name}"
  log_container_url   = "${azurerm_storage_account.log.primary_blob_endpoint}${azurerm_storage_container.log.name}"
}
