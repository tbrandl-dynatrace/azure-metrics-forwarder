# Azure metrics → Dynatrace (near real time)

An Azure Function that forwards Azure platform metrics to Dynatrace within about 1–2 minutes. A timer runs **every minute**, finds the Azure resources you **selected in a configuration file**, reads their metrics for the minute that is 2 minutes old from the [Azure Monitor Metrics Batch API](https://learn.microsoft.com/en-us/rest/api/monitor/metrics-batch/batch) and posts them to the Dynatrace Metrics API v2. No Event Hub, data collection rules or diagnostic settings, and no resource tags needed.

```
config.json (blob) ─► timer (every minute) ─► Resource Graph ─► Metrics Batch API ─► Dynatrace /api/v2/metrics/ingest
```

- **Selection:** a `config.json` in the Function's storage account says which subscriptions, resource groups, resource types, resource IDs (regex) and metrics to poll. Edit it in the Azure portal while the Function runs; changes apply within about a minute. Alternatively select resources by tag (see below).
- **Dimensions:** every metric is collected split by **all its dimensions**.
- **Metric keys:** `cloud.azure.<namespace>.<type>.<Metric>` + suffix `.nearrealtime` (`METRIC_KEY_SUFFIX`), e.g. `cloud.azure.microsoft_keyvault.vaults.ServiceApiHit.nearrealtime`.
- **Attributes:** `cloud.provider`, `azure.subscription`, `azure.resource.group`, `azure.resource.id`, `azure.resource.name`, `azure.resource.type`, `azure.location` and the metric's dimensions (lower-case, e.g. `activityname`, `statuscode`).
- **Counters vs gauges:** metrics Azure aggregates as *Total* or *Count* (hits, transactions, bytes) are sent as counters (`count,delta`), the rest as gauges (`gauge,min,max,sum,count`). The timestamp is the start of Azure's one-minute slot (UTC).

> **Prefer Azure to push?** [event-hub-export](event-hub-export/README.md) is the alternative: DCRs or diagnostic settings export to an Event Hub, an Event Hub-triggered Function forwards. Separate Function app with its own docs.

## The configuration

```json
{
  "subscriptions": ["<subscription id>", "<subscription id>"],
  "resourceGroups": ["rg-prod", "rg-shared"],
  "resourceTypes": ["microsoft.keyvault/vaults", "microsoft.storage/storageaccounts"],
  "resourceIds": ["/resourcegroups/rg-prod-.*/providers/microsoft.sql/servers/sql-eu-.*"],
  "excludeResourceIds": ["-test$"],
  "metrics": ["ServiceApiHit", "Availability"],
  "metricsByType": { "microsoft.keyvault/vaults": ["ServiceApiHit"] },
  "costAllocation": {
    "<subscription id>": { "product": "webshop", "costcenter": "CC-1234" },
    "*": { "costcenter": "CC-0000" }
  }
}
```

Every key is optional; a missing key, an empty list or `"*"` means **all** (for `subscriptions`, `resourceGroups`, `resourceTypes` and `metrics`). A resource is polled when it passes all filters.

| Key | Meaning |
|---|---|
| `subscriptions` | Subscriptions to poll. Default: the `AZMON_SUBSCRIPTIONS` setting, else every subscription the identity can read. |
| `resourceGroups` | Only resources in these resource groups. |
| `resourceTypes` | Only these resource types, e.g. `microsoft.compute/virtualmachines`. |
| `resourceIds` | Regular expressions (Python syntax, case-insensitive) matched anywhere in the full resource ID `/subscriptions/<id>/resourcegroups/<rg>/providers/<namespace>/<type>/<name>`. A resource must match at least one. Anchor with `^` / `$`. |
| `excludeResourceIds` | Regular expressions; resources matching any are left out. |
| `metrics` | Metric names to collect (as in the Azure portal, case-insensitive). Default: every per-minute metric. Names a resource type doesn't have are skipped, so one list can serve several types. |
| `metricsByType` | Metric list per resource type, overrides `metrics` for that type. |
| `costAllocation` | Per subscription ID, `product` and/or `costcenter` values that are added to every metric line of that subscription as the dimensions `dt.cost.product` / `dt.cost.costcenter` (for Dynatrace cost allocation). `"*"` sets defaults for subscriptions not listed; a subscription's own values override the defaults per key. Only available with a configuration, not in tag mode. |

**Cost allocation examples** (only the `costAllocation` part of the file; every key is optional, but an entry needs at least one):

```json
// product and cost center per subscription
"costAllocation": {
  "<subscription id 1>": { "product": "webshop", "costcenter": "CC-1234" },
  "<subscription id 2>": { "product": "billing", "costcenter": "CC-5678" }
}

// only dt.cost.product (no cost center dimension at all)
"costAllocation": {
  "<subscription id 1>": { "product": "webshop" },
  "<subscription id 2>": { "product": "billing" }
}

// defaults for every subscription not listed, overridden per key where a subscription sets its own
"costAllocation": {
  "*": { "product": "shared", "costcenter": "CC-0000" },
  "<subscription id 1>": { "costcenter": "CC-1234" }          // product "shared", cost center CC-1234
}
```

A starter file is in [config.example.json](config.example.json). Be careful with an empty `resourceTypes`: it means *every* resource type, which can be a lot of data points (a VM has dozens of metrics, every minute).

**Where it is read from** (first match wins; re-read every 30 s, `AZMON_CONFIG_REFRESH_SECONDS`):

1. `AZMON_CONFIG_URL`: a blob, e.g. `https://<storage>.blob.core.windows.net/config/config.json`, read with the Function's managed identity (role *Storage Blob Data Reader*) or with a SAS token in the URL. **This is what [scripts/deploy.sh](scripts/deploy.sh) sets up**: edit it in the portal under *Storage account → Containers → config → config.json → Edit* (you need *Storage Blob Data Contributor* or access via the account key).
2. `AZMON_CONFIG_FILE`, or a `config.json` next to the code: for local runs or a configuration shipped with the deployment.
3. `AZMON_CONFIG`: the JSON itself as an app setting (changing an app setting restarts the app).

A configuration that is invalid or cannot be read is logged and the last good one stays in use. If there is none at startup, nothing is polled. With no configuration at all the Function selects resources by tag instead (next section).

### Alternative: select by tag

Without a configuration, every resource carrying the tag `dynatrace-nearrealtime` (`AZMON_TAG`) is polled, in any resource group or subscription:

```bash
az tag update --resource-id <resource id> --operation merge --tags dynatrace-nearrealtime=true
```

The tag value can restrict the metrics: `true` (or `all`, `yes`, `on`, `1`, `*`, empty) = all, `ServiceApiHit;ServiceApiLatency` (`,` or `;`) = only these, `false`, `no`, `off`, `0`, `none` = not polled. Azure limits the number of tags per resource and they don't inherit, which is why the configuration is the recommended way.

## Set it up

You need: Azure CLI, [Functions Core Tools](https://learn.microsoft.com/en-us/azure/azure-functions/functions-run-local) (`func`), Contributor on the subscription (plus Owner / User Access Administrator once for the role assignments) and a Dynatrace token with `metrics.ingest` (add `storage:metrics:read` to check with DQL).

**Quick way:** [scripts/deploy.sh](scripts/deploy.sh) does steps 1–4 below with default settings (re-run it to update the code; it never overwrites your edited configuration):

```bash
az login
export DT_ENVIRONMENT=https://abc12345.live.dynatrace.com DT_TOKEN=<token with metrics.ingest>   # or put them in .env.local
./scripts/deploy.sh                      # optional: SUBSCRIPTIONS=<id>,<id> CONFIG_FILE=my-config.json RG=... LOCATION=... APP=...
```

It creates a starter configuration (Key Vaults and storage accounts in the given subscriptions); change it in the portal as described above. The steps below are the same thing by hand, in case you want to know how it works or change something.

**1. Variables**

```bash
az login && az account set --subscription <subscription id>
SUBS="<subscription id 1>,<subscription id 2>"    # subscriptions to poll (one is fine)
RG=rg-dt-metrics; LOC=westeurope; APP=dt-metrics-poller-$RANDOM; ST=dtmetrics$RANDOM
DT_ENVIRONMENT=https://abc12345.live.dynatrace.com   # https:// required
DT_TOKEN=<token with metrics.ingest>
```

**2. Function app** (Flex Consumption, Python, managed identity, no Application Insights)

```bash
az provider register --namespace Microsoft.Web --wait
az group create -n $RG -l $LOC
az storage account create -g $RG -n $ST -l $LOC --sku Standard_LRS
az functionapp create -g $RG -n $APP --storage-account $ST --flexconsumption-location $LOC \
  --runtime python --runtime-version 3.11 --disable-app-insights
PRINCIPAL=$(az functionapp identity assign -g $RG -n $APP --query principalId -o tsv)
```

**3. Configuration, settings and code** (in production keep `DT_TOKEN` in Key Vault)

```bash
az storage container create --account-name $ST --name config --auth-mode key
az storage blob upload --account-name $ST --container-name config --name config.json --auth-mode key \
  --file config.example.json                          # edit it first: subscriptions, resource types, ...
az functionapp config appsettings set -g $RG -n $APP --settings \
  DT_ENVIRONMENT=$DT_ENVIRONMENT DT_TOKEN=$DT_TOKEN \
  AZMON_CONFIG_URL=https://$ST.blob.core.windows.net/config/config.json
func azure functionapp publish $APP --python        # from this folder
```

**4. Permissions for the Function's identity:** *Monitoring Reader* on every polled subscription (the batch API needs it at subscription level), and *Storage Blob Data Reader* on the storage account to read the configuration. Add the Monitoring Reader role again for every subscription you later add to the configuration.

```bash
for SUB in ${SUBS//,/ }; do
  az role assignment create --assignee-object-id $PRINCIPAL --assignee-principal-type ServicePrincipal \
    --role "Monitoring Reader" --scope /subscriptions/$SUB
done
az role assignment create --assignee-object-id $PRINCIPAL --assignee-principal-type ServicePrincipal \
  --role "Storage Blob Data Reader" --scope $(az storage account show -g $RG -n $ST --query id -o tsv)
```

**5. Check** (allow 5–10 minutes). The Function logs `polled hh:mm: forwarding N data points` each minute, but the app is created without Application Insights, so there is no log view unless you add it (`az monitor app-insights component create`, then set `APPLICATIONINSIGHTS_CONNECTION_STRING` as an app setting). `401/403` from Azure means a role is missing or not active yet (can take a few minutes); `400` from Dynatrace quotes the rejected lines. In Dynatrace:

```
timeseries sum(cloud.azure.microsoft_keyvault.vaults.ServiceApiHit.nearrealtime), by:{azure.resource.id}, from:now()-30m
```

Clean up with `az group delete -n $RG`.

## Settings

| Setting | Meaning |
|---|---|
| `DT_ENVIRONMENT`, `DT_TOKEN` | Dynatrace URL (with `https://`) and token with `metrics.ingest`. Required. |
| `AZMON_CONFIG_URL`, `AZMON_CONFIG_FILE`, `AZMON_CONFIG` | Where the configuration comes from, see above. |
| `AZMON_CONFIG_REFRESH_SECONDS` | How often the configuration is re-read, default `30`. |
| `AZMON_TAG` | Tag name used when there is no configuration. Default `dynatrace-nearrealtime`. |
| `AZMON_SUBSCRIPTIONS` | Comma-separated subscription IDs, used when the configuration (or tag mode) names none. Default: every subscription the identity can read. A failing subscription is logged and skipped. |
| `AZMON_DELAY_MINUTES` | Age of the polled minute, default `2`. `1` is faster but loses minutes Azure hasn't finished. |
| `METRIC_KEY_SUFFIX` | Appended to metric keys, default `.nearrealtime`. |
| `AZMON_DIMENSIONS` | `all` (default) splits by all dimensions; `none` aggregates instead. |
| `AZMON_TOP` | Max series per metric and resource when splitting, default `100`. |
| `AZMON_PARALLELISM` | Parallel (subscription, resource type) groups, default `8`. |

## Run locally (demos)

[scripts/poll_local.py](scripts/poll_local.py) runs the same handler every minute on your machine until Ctrl-C, using your `az login` (Reader + Monitoring Reader). `DT_ENVIRONMENT` / `DT_TOKEN` come from the environment or the git-ignored `.env.local` ([.env.example](.env.example)). The configuration file is re-read while it runs, so you can change it live. Stop the deployed Function meanwhile, or counters are sent twice.

```bash
pip install -r requirements.txt
az login
python scripts/poll_local.py --config config.json                               # selection from a file (see config.example.json)
python scripts/poll_local.py                                                    # or by tag (dynatrace-nearrealtime)
python scripts/poll_local.py --tag demo --subscriptions <id>,<id> --delay-minutes 2
```

## Tests

```bash
pip install -r requirements-dev.txt
pytest tests
```

The tests run the handler against local mocks of Resource Graph, ARM, the metric definitions, the Batch API, the configuration blob and Dynatrace ingest ([tests/conftest.py](tests/conftest.py)).

**Real end-to-end test in Azure:** [scripts/e2e-poller.sh](scripts/e2e-poller.sh) deploys a throw-away resource group with a tagged Key Vault and the Function app (tag mode), then checks that the values in Dynatrace equal what Azure Monitor reports (counter `ServiceApiHit`, gauge `ServiceApiLatency`).

```bash
az login
./scripts/e2e-poller.sh up       # resource group, Key Vault, Function app, deploy, role (prints the command if you may not assign roles)
./scripts/e2e-poller.sh run      # traffic, then compare Dynatrace with Azure
./scripts/e2e-poller.sh logs     # the Function's log
./scripts/e2e-poller.sh down     # or: all
```

`POLL_LOCAL=1` runs the handler on your machine instead of the deployed Function. `./scripts/e2e-poller.sh latency --minutes 15` (or `--continuous`) measures how long after each minute the data shows up in Azure Monitor and in Dynatrace.

## Limitations

- A failed poll (Azure throttling, Dynatrace outage) loses that minute; there is no replay as with an Event Hub.
- Custom / guest metrics and metrics without a 1-minute grain aren't supported. Series beyond `AZMON_TOP` are dropped.
- New resources are picked up within ~10 minutes (the resource list is cached); a changed configuration applies at once.
- Don't poll resources that [event-hub-export](event-hub-export/README.md) also exports under the same suffix: points would be ingested twice. Its default suffix `.metricstream` differs for that reason.
- The native Dynatrace Azure integration may already cover your needs; this Function is for near-real-time metrics and extra control.

[Dynatrace metrics ingest API](https://docs.dynatrace.com/docs/discover-dynatrace/references/dynatrace-api/environment-api/metric-v2/post-ingest-metrics): 1,000 lines or 1 MB per request, points older than about an hour are rejected.
