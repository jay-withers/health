# Helps sign Microsoft sessions, so nobody can forge one from the passcode alone. Not in Key
# Vault: a Terraform-managed vault secret needs data-plane access just to plan.
resource "random_password" "microsoft_sign_in_key" {
  length  = 64
  special = false
}
