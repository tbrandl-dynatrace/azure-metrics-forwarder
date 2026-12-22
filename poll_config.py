"""What to poll, from a JSON configuration that can be edited while the Function runs (no tags needed).

{
  "subscriptions":  ["<id>", "<id>"],                       // optional, default: every subscription the identity can read
  "resourceGroups": ["rg-prod", "rg-shared"],               // optional, default: all resource groups
  "resourceTypes":  ["microsoft.keyvault/vaults",           // optional, default: all resource types
                     "microsoft.storage/storageaccounts"],
  "resourceIds":    ["/resourcegroups/rg-prod-.*/providers/microsoft.sql/servers/sql-eu-.*"],   // optional regexes
  "excludeResourceIds": ["-test$", "/databases/master$"],   // optional regexes: resources matching any are left out
  "metrics":        ["ServiceApiHit", "Availability"],      // optional, default: all per-minute metrics of each type
  "metricsByType":  {"microsoft.keyvault/vaults": ["ServiceApiHit"]},  // optional, overrides "metrics" for a type
  "costAllocation": {                                       // optional: Dynatrace cost allocation per subscription
    "<subscription id>": {"product": "webshop", "costcenter": "CC-1234"},
    "*":                 {"costcenter": "CC-0000"}          // default for the subscriptions not listed
  }
}

An empty list, "*" or a missing key means "all" (for resourceTypes, resourceGroups, subscriptions and metrics). Names
are case-insensitive. Metrics that a resource type does not have are skipped.

costAllocation adds the dimensions dt.cost.product and dt.cost.costcenter to every metric line of a subscription, which
Dynatrace uses for cost allocation. A subscription's own values override the "*" defaults per key.

resourceIds / excludeResourceIds are regular expressions (Python syntax, case-insensitive, matched anywhere in the full
resource ID, e.g. /subscriptions/<id>/resourcegroups/<rg>/providers/<namespace>/<type>/<name>; anchor with ^ and $).
A resource is polled when it matches the other filters AND any resourceIds pattern (if given) AND no excludeResourceIds
pattern.

Where the configuration comes from (first match wins), re-read at most every AZMON_CONFIG_REFRESH_SECONDS (default 30)
so an edit takes effect within about a minute:
  1. AZMON_CONFIG_URL   a blob, e.g. https://<storage>.blob.core.windows.net/config/config.json. Read with the
                        Function's managed identity (needs "Storage Blob Data Reader"), or with a SAS token in the URL.
                        Edit it in the Azure portal: storage account > Containers > config > config.json > Edit.
  2. AZMON_CONFIG_FILE  a file path, or config.json next to the code if it exists (local runs, bundled config).
  3. AZMON_CONFIG       the JSON itself, as an app setting (changing an app setting restarts the app).
No configuration at all: resources are selected by tag instead (AZMON_TAG, see azmon.py).
A configuration that cannot be read or parsed is logged and the last good one stays in use.
"""
import json, logging, os, re, time

import requests

KEYS = {"subscriptions", "resourceGroups", "resourceTypes", "resourceIds", "excludeResourceIds", "metrics", "metricsByType",
        "costAllocation"}
COST_KEYS = {"product": "dt.cost.product", "costcenter": "dt.cost.costcenter"}
STORAGE_SCOPE = "https://storage.azure.com/.default"
STORAGE_API_VERSION = "2021-08-06"
DEFAULT_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")

_state = {"fetched": 0.0, "raw": None, "config": None}


def _names(value, key):
    """A list of strings; "*", empty or missing means all (an empty list)."""
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ValueError(f'"{key}" must be a list of strings')
    items = [v.strip() for v in value if v.strip()]
    return [] if "*" in items else items


def _patterns(value, key):
    """A list of regular expressions (validated); empty or missing = none."""
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ValueError(f'"{key}" must be a list of regular expressions')
    for v in value:
        try:
            re.compile(v)
        except re.error as e:
            raise ValueError(f'"{key}": invalid regular expression {v!r}: {e}') from None
    return [v for v in value if v]


def _cost_allocation(value):
    """{subscription id (lower-case, or "*"): {"dt.cost.product": ..., "dt.cost.costcenter": ...}}"""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError('"costAllocation" must map a subscription id (or "*") to {"product": ..., "costcenter": ...}')
    result = {}
    for sub, entry in value.items():
        if not isinstance(entry, dict) or not entry:
            raise ValueError(f'"costAllocation.{sub}" must be an object with "product" and/or "costcenter"')
        unknown = set(entry) - set(COST_KEYS)
        if unknown:
            raise ValueError(f'"costAllocation.{sub}": unknown key(s) {sorted(unknown)}; allowed: {sorted(COST_KEYS)}')
        if not all(isinstance(v, str) and v.strip() for v in entry.values()):
            raise ValueError(f'"costAllocation.{sub}": values must be non-empty strings')
        result[sub.strip().lower()] = {COST_KEYS[k]: v.strip() for k, v in entry.items()}
    return result


def cost_dimensions(config, subscription):
    """The dt.cost.* dimensions for a subscription: its own values over the "*" defaults."""
    table = (config or {}).get("costAllocation") or {}
    return {**table.get("*", {}), **table.get((subscription or "").lower(), {})}


def matches(config, resource_id):
    """Does the resource ID pass the resourceIds / excludeResourceIds patterns of the configuration?"""
    include, exclude = config.get("resourceIds") or [], config.get("excludeResourceIds") or []
    if include and not any(re.search(p, resource_id, re.I) for p in include):
        return False
    return not any(re.search(p, resource_id, re.I) for p in exclude)


def parse(raw):
    """Validate a configuration (JSON text or dict) and normalise it: {subscriptions, resourceGroups, resourceTypes,
    resourceIds, excludeResourceIds, metrics, metricsByType, costAllocation}, resource types / groups lower-case, empty list = all."""
    obj = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
    if not isinstance(obj, dict):
        raise ValueError("the configuration must be a JSON object")
    unknown = set(obj) - KEYS
    if unknown:
        raise ValueError(f"unknown setting(s) {sorted(unknown)}; allowed: {sorted(KEYS)}")
    by_type = obj.get("metricsByType") or {}
    if not isinstance(by_type, dict):
        raise ValueError('"metricsByType" must map a resource type to a list of metrics')
    return {
        "subscriptions": _names(obj.get("subscriptions"), "subscriptions"),
        "resourceGroups": [g.lower() for g in _names(obj.get("resourceGroups"), "resourceGroups")],
        "resourceTypes": [t.lower() for t in _names(obj.get("resourceTypes"), "resourceTypes")],
        "resourceIds": _patterns(obj.get("resourceIds"), "resourceIds"),
        "excludeResourceIds": _patterns(obj.get("excludeResourceIds"), "excludeResourceIds"),
        "costAllocation": _cost_allocation(obj.get("costAllocation")),
        "metrics": _names(obj.get("metrics"), "metrics"),
        "metricsByType": {t.lower(): _names(m, f"metricsByType.{t}") for t, m in by_type.items()},
    }


def _read(get_token):
    url = os.environ.get("AZMON_CONFIG_URL")
    if url:
        headers = {"x-ms-version": STORAGE_API_VERSION}
        if "sig=" not in url:                                   # no SAS token: use the managed identity
            headers["Authorization"] = f"Bearer {get_token(STORAGE_SCOPE)}"
        resp = requests.get(url, headers=headers, timeout=15)
        resp.raise_for_status()
        return resp.content.decode("utf-8-sig")
    path = os.environ.get("AZMON_CONFIG_FILE") or (DEFAULT_FILE if os.path.isfile(DEFAULT_FILE) else None)
    if path:
        with open(path, encoding="utf-8-sig") as f:
            return f.read()
    return os.environ.get("AZMON_CONFIG") or None


def load(get_token):
    """The current configuration, or None when none is configured (tag mode). Cached for a short time; an unreadable
    or invalid configuration keeps the last good one (and raises if there never was one)."""
    refresh = float(os.environ.get("AZMON_CONFIG_REFRESH_SECONDS", "30"))
    if _state["fetched"] and time.time() - _state["fetched"] < refresh:
        return _state["config"]
    try:
        raw = _read(get_token)
        config = parse(raw) if raw else None
    except Exception as e:
        if _state["fetched"]:
            logging.error("cannot use the configuration, keeping the previous one: %s", str(e)[:300])
            _state["fetched"] = time.time()
            return _state["config"]
        raise
    if raw != _state["raw"]:
        logging.info("configuration %s", "loaded" if _state["raw"] is None else "changed")
    _state.update(fetched=time.time(), raw=raw, config=config)
    return config


def reset():
    _state.update(fetched=0.0, raw=None, config=None)
