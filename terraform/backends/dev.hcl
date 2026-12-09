#   terraform init -backend-config=backends/dev.hcl
resource_group_name  = "rg-tfstate-shared"
storage_account_name = "sttfsharedjw"
container_name       = "gym-log"
key                  = "dev.terraform.tfstate"

use_oidc         = true
use_azuread_auth = true
