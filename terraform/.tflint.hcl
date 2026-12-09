config {
  call_module_type = "local"
}

plugin "terraform" {
  enabled = true
  preset  = "recommended"
}

plugin "azurerm" {
  enabled = true
  version = "0.33.0"
  source  = "github.com/terraform-linters/tflint-ruleset-azurerm"
}

# The stack should be destroyable, so prevent_destroy is excluded per type
# rather than disabling the rule for anything added later.
rule "azurerm_resources_missing_prevent_destroy" {
  enabled = true
  exclude = [
    "azurerm_key_vault",
    "azurerm_postgresql_flexible_server",
    "azurerm_postgresql_flexible_server_database",
  ]
}
