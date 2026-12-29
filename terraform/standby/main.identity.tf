# What the standby runs as.
resource "azurerm_user_assigned_identity" "app" {
  name                = "uai-health-dev"
  resource_group_name = data.azurerm_resource_group.this.name
  location            = data.azurerm_resource_group.this.location
  tags                = local.tags
}

# What health on Google copies its saves as. Apart from the app's, so Google never
# reaches the standby's secrets.
resource "azurerm_user_assigned_identity" "replicator" {
  name                = "uai-health-replicator-dev"
  resource_group_name = data.azurerm_resource_group.this.name
  location            = data.azurerm_resource_group.this.location
  tags                = local.tags
}

# Google signs in with its own service account's token, so there is no key to store.
resource "azurerm_federated_identity_credential" "google" {
  name                      = "google-health-runtime"
  user_assigned_identity_id = azurerm_user_assigned_identity.replicator.id
  issuer                    = "https://accounts.google.com"
  subject                   = var.google_runtime_account_id
  audience                  = ["api://AzureADTokenExchange"]
}
