#!/usr/bin/env bash
# Prints, and never runs, the az commands that set up Microsoft sign-in: commands on stdout, advice on stderr.
# Usage: microsoft-sign-in.sh <tenant-id> <managed-identity-principal-id> <standby-url> <public-url>
set -euo pipefail

guid='^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$'
origin='^https://[a-z0-9.-]+$'
# Checked, as they are written into commands someone will paste.
if [[ $# -ne 4 || ! "$1" =~ $guid || ! "$2" =~ $guid || ! "$3" =~ $origin || ! "$4" =~ $origin ]]; then
  echo "usage: ${0##*/} <tenant-id> <managed-identity-principal-id> <standby-url> <public-url>" >&2
  exit 2
fi
tenant=$1 principal=$2 standby=$3 public=$4
callback=/login/microsoft/callback

cat >&2 <<EOF
Once, in a shell signed in as the owner (az login --tenant $tenant), paste this.
If a command fails, put it right and carry on from there: the variables are still set.

EOF

# 00000003-... is Microsoft Graph; the all-zero role is an app's default access.
cat <<EOF
test "\$(az account show --query tenantId --output tsv)" = '$tenant' &&
app_id="\$(az ad app create --display-name health-standby --sign-in-audience AzureADMyOrg --web-redirect-uris '$standby$callback' '$public$callback' --query appId --output tsv)" &&
sp_id="\$(az ad sp create --id "\$app_id" --query id --output tsv)" &&
owner_id="\$(az ad signed-in-user show --query id --output tsv)" &&
az rest --method patch --url "https://graph.microsoft.com/v1.0/servicePrincipals/\$sp_id" --body '{"appRoleAssignmentRequired":true}' &&
az rest --method post --url "https://graph.microsoft.com/v1.0/servicePrincipals/\$sp_id/appRoleAssignedTo" --body "{\"principalId\":\"\$owner_id\",\"resourceId\":\"\$sp_id\",\"appRoleId\":\"00000000-0000-0000-0000-000000000000\"}" --output none &&
az ad app permission grant --id "\$app_id" --api 00000003-0000-0000-c000-000000000000 --scope openid profile --output none &&
az ad app federated-credential create --id "\$app_id" --parameters '{"name":"health-standby-managed-identity","issuer":"https://login.microsoftonline.com/$tenant/v2.0","subject":"$principal","audiences":["api://AzureADTokenExchange"]}' --output none &&
echo "microsoft_client_id = \"\$app_id\"" ||
echo 'stopped: a command failed, or az is signed in to another tenant' >&2
EOF

cat >&2 <<EOF

Then put the line it prints in terraform/standby/terraform.tfvars and merge that.
The standby's next deploy after that shows the button.
EOF
