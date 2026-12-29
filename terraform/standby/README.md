# terraform/standby

health's failover standby on Azure: a container app that scales to zero, its copy of
the log, its secrets, and the identity health on Google copies saves with. Its state
is in Azure, so it can be applied while Google Cloud is down.

<!-- BEGIN_TF_DOCS -->
## Requirements

| Name | Version |
| ---- | ------- |
| <a name="requirement_terraform"></a> [terraform](#requirement\_terraform) | >= 1.9 |
| <a name="requirement_azurerm"></a> [azurerm](#requirement\_azurerm) | ~> 5.0 |
| <a name="requirement_random"></a> [random](#requirement\_random) | ~> 3.0 |

## Providers

| Name | Version |
| ---- | ------- |
| <a name="provider_azurerm"></a> [azurerm](#provider\_azurerm) | ~> 5.0 |
| <a name="provider_random"></a> [random](#provider\_random) | ~> 3.0 |

## Modules

No modules.

## Resources

| Name | Type |
| ---- | ---- |
| [azurerm_container_app.this](https://registry.terraform.io/providers/hashicorp/azurerm/latest/docs/resources/container_app) | resource |
| [azurerm_federated_identity_credential.google](https://registry.terraform.io/providers/hashicorp/azurerm/latest/docs/resources/federated_identity_credential) | resource |
| [azurerm_key_vault.this](https://registry.terraform.io/providers/hashicorp/azurerm/latest/docs/resources/key_vault) | resource |
| [azurerm_management_lock.key_vault](https://registry.terraform.io/providers/hashicorp/azurerm/latest/docs/resources/management_lock) | resource |
| [azurerm_management_lock.log](https://registry.terraform.io/providers/hashicorp/azurerm/latest/docs/resources/management_lock) | resource |
| [azurerm_role_assignment.app_secrets_user](https://registry.terraform.io/providers/hashicorp/azurerm/latest/docs/resources/role_assignment) | resource |
| [azurerm_role_assignment.log](https://registry.terraform.io/providers/hashicorp/azurerm/latest/docs/resources/role_assignment) | resource |
| [azurerm_role_assignment.log_administrator](https://registry.terraform.io/providers/hashicorp/azurerm/latest/docs/resources/role_assignment) | resource |
| [azurerm_role_assignment.secrets_officer](https://registry.terraform.io/providers/hashicorp/azurerm/latest/docs/resources/role_assignment) | resource |
| [azurerm_storage_account.log](https://registry.terraform.io/providers/hashicorp/azurerm/latest/docs/resources/storage_account) | resource |
| [azurerm_storage_container.log](https://registry.terraform.io/providers/hashicorp/azurerm/latest/docs/resources/storage_container) | resource |
| [azurerm_user_assigned_identity.app](https://registry.terraform.io/providers/hashicorp/azurerm/latest/docs/resources/user_assigned_identity) | resource |
| [azurerm_user_assigned_identity.replicator](https://registry.terraform.io/providers/hashicorp/azurerm/latest/docs/resources/user_assigned_identity) | resource |
| [random_password.microsoft_sign_in_key](https://registry.terraform.io/providers/hashicorp/random/latest/docs/resources/password) | resource |
| [random_string.unique](https://registry.terraform.io/providers/hashicorp/random/latest/docs/resources/string) | resource |
| [azurerm_client_config.current](https://registry.terraform.io/providers/hashicorp/azurerm/latest/docs/data-sources/client_config) | data source |
| [azurerm_container_app_environment.platform](https://registry.terraform.io/providers/hashicorp/azurerm/latest/docs/data-sources/container_app_environment) | data source |
| [azurerm_resource_group.this](https://registry.terraform.io/providers/hashicorp/azurerm/latest/docs/data-sources/resource_group) | data source |

## Inputs

| Name | Description | Type | Default | Required |
| ---- | ----------- | ---- | ------- | :------: |
| <a name="input_google_runtime_account_id"></a> [google\_runtime\_account\_id](#input\_google\_runtime\_account\_id) | The numeric unique ID of the Google service account health runs as (`gcloud iam service-accounts describe`). It alone may copy saves here from Google. A recreated account has a new one. | `string` | n/a | yes |
| <a name="input_key_vault_administrator_object_ids"></a> [key\_vault\_administrator\_object\_ids](#input\_key\_vault\_administrator\_object\_ids) | Entra object IDs that may set the standby's secrets and read or repair its copy of the log. Not committed: CI reads it from the TF\_VAR\_KEY\_VAULT\_ADMINISTRATOR\_OBJECT\_IDS secret github-repos sets on the `dev` environment; a local plan needs TF\_VAR\_key\_vault\_administrator\_object\_ids exported. | `list(string)` | n/a | yes |
| <a name="input_microsoft_client_id"></a> [microsoft\_client\_id](#input\_microsoft\_client\_id) | Client ID of the Microsoft app registration, which the commands from `make microsoft-sign-in` create. Empty hides the button, leaving the passcode. | `string` | `""` | no |
| <a name="input_platform_environment_name"></a> [platform\_environment\_name](#input\_platform\_environment\_name) | Name of the shared Container Apps environment the standby runs on. | `string` | `"cae-platform-dev"` | no |
| <a name="input_platform_resource_group_name"></a> [platform\_resource\_group\_name](#input\_platform\_resource\_group\_name) | Resource group holding the shared Container Apps environment. | `string` | `"rg-platform-dev"` | no |
| <a name="input_public_url"></a> [public\_url](#input\_public\_url) | Where people open the standby, which signing in with Microsoft returns to: an https origin with no trailing slash. Empty means its own address. | `string` | `""` | no |

## Outputs

| Name | Description |
| ---- | ----------- |
| <a name="output_app_client_id"></a> [app\_client\_id](#output\_app\_client\_id) | Client ID of the identity the standby runs as. |
| <a name="output_app_principal_id"></a> [app\_principal\_id](#output\_app\_principal\_id) | Principal ID of the identity the standby runs as, which the Microsoft app registration trusts (`make microsoft-sign-in`). |
| <a name="output_app_url"></a> [app\_url](#output\_app\_url) | The standby's own address, which stays the same across deploys. |
| <a name="output_container_app_name"></a> [container\_app\_name](#output\_container\_app\_name) | The standby's container app. |
| <a name="output_environment"></a> [environment](#output\_environment) | The environment's name, which the standby reports on `/healthz`. |
| <a name="output_key_vault_name"></a> [key\_vault\_name](#output\_key\_vault\_name) | The vault the standby's secrets are set in by hand. |
| <a name="output_key_vault_uri"></a> [key\_vault\_uri](#output\_key\_vault\_uri) | The vault the standby reads its secrets from. |
| <a name="output_log_container_url"></a> [log\_container\_url](#output\_log\_container\_url) | The blob container Google copies saves to and the standby works from. |
| <a name="output_microsoft_allowed_object_ids"></a> [microsoft\_allowed\_object\_ids](#output\_microsoft\_allowed\_object\_ids) | Who may sign in with Microsoft. Sensitive, to stay out of a public PR's plan. |
| <a name="output_microsoft_client_id"></a> [microsoft\_client\_id](#output\_microsoft\_client\_id) | Client ID of the Microsoft app registration. Empty while signing in with Microsoft is off. |
| <a name="output_microsoft_sign_in_key_secret"></a> [microsoft\_sign\_in\_key\_secret](#output\_microsoft\_sign\_in\_key\_secret) | Name of the container app secret `make deploy-standby` maps to `MICROSOFT_SIGN_IN_KEY`. Missing until the secret exists. |
| <a name="output_public_url"></a> [public\_url](#output\_public\_url) | Where people open the standby, which signing in with Microsoft returns to. |
| <a name="output_replicator_client_id"></a> [replicator\_client\_id](#output\_replicator\_client\_id) | Client ID of the identity health on Google copies its saves as. |
| <a name="output_resource_group_name"></a> [resource\_group\_name](#output\_resource\_group\_name) | The standby's resource group. |
| <a name="output_tenant_id"></a> [tenant\_id](#output\_tenant\_id) | The Entra tenant health on Google signs in to, to copy its saves. |
<!-- END_TF_DOCS -->
