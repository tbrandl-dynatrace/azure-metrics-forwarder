#!/usr/bin/env bash
# Deploys the poller as an Azure Function with default settings. Safe to run again (updates the code and settings).
#
#   az login
#   export DT_ENVIRONMENT=https://abc12345.live.dynatrace.com DT_TOKEN=<token with metrics.ingest>   # or put them in .env.local
#   ./scripts/deploy.sh
#
# What is polled is read from a config.json blob in the Function's storage account (container "config"), which you can
# edit in the Azure portal while the Function runs (storage account > Containers > config > config.json > Edit).
# A starter configuration is created on the first run; re-running never overwrites your edits (unless CONFIG_FILE is set).
#
# Optional environment variables:
#   CONFIG_FILE     a configuration to upload (see config.example.json), replaces the blob
#   SUBSCRIPTIONS   comma-separated subscription ids to poll (default: the current az subscription); they go into the
#                   starter configuration and get the Monitoring Reader role
#   RG, LOCATION    resource group (default rg-dt-metrics) and region (default westeurope)
#   APP             Function app name (default dt-metrics-poller-<hash of the subscription id>, stable across runs)
set -euo pipefail
cd "$(dirname "$0")/.."

if [ -f .env.local ]; then set -a; . <(tr -d '\r' < .env.local); set +a; fi
: "${DT_ENVIRONMENT:?set DT_ENVIRONMENT (https://...)}"
: "${DT_TOKEN:?set DT_TOKEN (token with metrics.ingest)}"
command -v az >/dev/null || { echo "Azure CLI (az) is required"; exit 1; }
command -v func >/dev/null || { echo "Azure Functions Core Tools (func) are required"; exit 1; }

HOME_SUB=$(az account show --query id -o tsv)
SUBSCRIPTIONS=${SUBSCRIPTIONS:-$HOME_SUB}
RG=${RG:-rg-dt-metrics}
LOCATION=${LOCATION:-westeurope}
SUFFIX=$(printf %s "$HOME_SUB$RG" | cksum | cut -d' ' -f1)
APP=${APP:-dt-metrics-poller-$SUFFIX}
STORAGE=dtmetrics$SUFFIX

echo "Deploying $APP in $RG ($LOCATION); polling: $SUBSCRIPTIONS"
az provider register --namespace Microsoft.Web --wait
az group create -n "$RG" -l "$LOCATION" -o none
az storage account create -g "$RG" -n "$STORAGE" -l "$LOCATION" --sku Standard_LRS -o none
az functionapp show -g "$RG" -n "$APP" -o none 2>/dev/null || \
  az functionapp create -g "$RG" -n "$APP" --storage-account "$STORAGE" --flexconsumption-location "$LOCATION" \
    --runtime python --runtime-version 3.11 --disable-app-insights -o none
PRINCIPAL=$(az functionapp identity assign -g "$RG" -n "$APP" --query principalId -o tsv)

# the configuration blob (uploaded with the storage account key, so Contributor is enough)
BLOB_ARGS=(--account-name "$STORAGE" --container-name config --name config.json --auth-mode key)
az storage container create --account-name "$STORAGE" --name config --auth-mode key -o none
if [ -n "${CONFIG_FILE:-}" ]; then
  az storage blob upload "${BLOB_ARGS[@]}" --file "$CONFIG_FILE" --overwrite -o none
  echo "Uploaded $CONFIG_FILE as the configuration"
elif [ "$(az storage blob exists "${BLOB_ARGS[@]}" --query exists -o tsv)" != "true" ]; then
  STARTER=$(mktemp)
  printf '{\n  "subscriptions": [%s],\n  "resourceGroups": [],\n  "resourceTypes": ["microsoft.keyvault/vaults", "microsoft.storage/storageaccounts"],\n  "metrics": []\n}\n' \
    "$(printf '"%s", ' ${SUBSCRIPTIONS//,/ } | sed 's/, $//')" > "$STARTER"
  az storage blob upload "${BLOB_ARGS[@]}" --file "$STARTER" -o none
  rm -f "$STARTER"
  echo "Created a starter configuration (Key Vaults and storage accounts); edit it in the portal"
fi

az functionapp config appsettings set -g "$RG" -n "$APP" -o none --settings \
  "DT_ENVIRONMENT=$DT_ENVIRONMENT" "DT_TOKEN=$DT_TOKEN" \
  "AZMON_CONFIG_URL=https://$STORAGE.blob.core.windows.net/config/config.json"
func azure functionapp publish "$APP" --python

STORAGE_ID=$(az storage account show -g "$RG" -n "$STORAGE" --query id -o tsv)
az role assignment create --assignee-object-id "$PRINCIPAL" --assignee-principal-type ServicePrincipal \
  --role "Storage Blob Data Reader" --scope "$STORAGE_ID" -o none 2>/dev/null \
  && echo "Storage Blob Data Reader granted on $STORAGE" \
  || echo "!! Could not assign Storage Blob Data Reader on $STORAGE (needs Owner / User Access Administrator). Ask an admin to run:
   az role assignment create --assignee-object-id $PRINCIPAL --assignee-principal-type ServicePrincipal --role \"Storage Blob Data Reader\" --scope $STORAGE_ID"

for SUB in ${SUBSCRIPTIONS//,/ }; do
  az role assignment create --assignee-object-id "$PRINCIPAL" --assignee-principal-type ServicePrincipal \
    --role "Monitoring Reader" --scope "/subscriptions/$SUB" -o none 2>/dev/null \
    && echo "Monitoring Reader granted on $SUB" \
    || echo "!! Could not assign Monitoring Reader on $SUB (needs Owner / User Access Administrator). Ask an admin to run:
   az role assignment create --assignee-object-id $PRINCIPAL --assignee-principal-type ServicePrincipal --role \"Monitoring Reader\" --scope /subscriptions/$SUB"
done

echo
echo "Done. Data appears in Dynatrace after ~5-10 minutes."
echo "What is polled: portal > storage account $STORAGE > Containers > config > config.json > Edit (picked up within about a minute)."
echo "Monitoring Reader is needed on every subscription you add to it. The app has no Application Insights; to see its logs, enable it:"
echo "  az monitor app-insights component create -g $RG -a $APP -l $LOCATION && az functionapp config appsettings set -g $RG -n $APP --settings APPLICATIONINSIGHTS_CONNECTION_STRING=<connection string>"
