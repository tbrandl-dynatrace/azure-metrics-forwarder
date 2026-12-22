import logging, os, re, datetime as dt, requests, azure.functions as func

import azmon
import poll_config

app = func.FunctionApp()

DT_URL = os.environ["DT_ENVIRONMENT"].rstrip("/") + "/api/v2/metrics/ingest"
HEADERS = {"Authorization": f"Api-Token {os.environ['DT_TOKEN']}",
           "Content-Type": "text/plain; charset=utf-8"}
DEFAULT_TAG = "dynatrace-nearrealtime"
KEY_SUFFIX = os.environ.get("METRIC_KEY_SUFFIX", ".nearrealtime")   # appended to every metric key; keeps these series apart from the native metrics

RID = re.compile(r"^/subscriptions/(?P<sub>[^/]+)/resourcegroups/(?P<rg>[^/]+)/providers/(?P<ns>[^/]+)/(?P<rest>.+)$", re.I)


def parse_resource_id(rid: str):
    m = RID.match(rid)
    if not m:
        return None
    segs = m["rest"].split("/")                  # e.g. servers/s1/databases/db1
    types = segs[0::2]                           # resource type names: servers, databases
    ns = m["ns"].lower()                         # microsoft.sql
    return {
        "subscription": m["sub"].lower(),
        "resource_group": m["rg"].lower(),
        "namespace": ns,
        "type_path": [t.lower() for t in types],
        "arm_type": f'{ns}/{"/".join(t.lower() for t in types)}',
        "name": segs[-1],
    }


def metric_key(p, metric_name: str) -> str:
    # cloud.azure.<provider_namespace>.<resource_type...>.<MetricName>
    ns = p["namespace"].replace(".", "_")                       # microsoft.sql -> microsoft_sql
    name = re.sub(r"[^A-Za-z0-9_]", "", metric_name)            # "Percentage CPU" -> "PercentageCPU"
    return ".".join(["cloud.azure", ns, *p["type_path"], name]) + KEY_SUFFIX


def dim_key(k: str) -> str:
    k = re.sub(r"[^a-z0-9_.-]", "_", k.lower())
    return k if re.match(r"[a-z]", k) else "d_" + k


def esc(v) -> str:
    return str(v).replace("\\", "\\\\").replace('"', '\\"')


def to_line(raw: dict):
    r = {k.lower(): v for k, v in raw.items()}
    if any(r.get(k) in (None, "") for k in ("resourceid", "metricname", "time")):
        return None                                             # not a metric record

    def num(name):
        v = r.get(name)
        return None if v in (None, "") else float(v)

    # Azure only returns the aggregations that make sense for a metric: a Total-aggregated metric (ByteCount,
    # PacketCount, ...) often comes with just "total", so every value is optional and the missing ones are derived.
    count, total, avg, mn, mx = num("count"), num("total"), num("average"), num("minimum"), num("maximum")
    kind = r.get("kind")
    if count is not None and count <= 0:
        return None                                             # no samples in that minute
    if kind == "count" and total is None or kind == "samples" and count is None:
        return None
    if kind not in ("count", "samples"):
        if avg is None:
            avg = total / count if total is not None and count else (mn if mn is not None else mx)
        if avg is None and total is not None:
            avg = total                                         # only a total: a single sample
        if avg is None:
            return None                                         # no value at all in this data point
        count = count if count and count > 0 else 1.0
        mn, mx = (avg if mn is None else mn), (avg if mx is None else mx)
        mn, mx = min(mn, mx, avg), max(mn, mx, avg)             # always min <= average <= max, or Dynatrace rejects the line
        total = avg * count if total is None else total
    p = parse_resource_id(r["resourceid"])
    if not p:
        return None

    dims = {                                                    # Dynatrace Azure semantic attributes
        "cloud.provider": "azure",
        "azure.subscription": p["subscription"],
        "azure.resource.group": p["resource_group"],
        "azure.resource.id": r["resourceid"].lower(),           # diag settings send the ID upper-cased
        "azure.resource.name": p["name"],
        "azure.resource.type": p["arm_type"],
    }
    location = r.get("location")                                # the resource's region, from Azure Resource Graph
    if location:
        dims["azure.location"] = re.sub(r"[^a-z0-9]", "", str(location).lower())
    dims.update(r.get("extradimensions") or {})                 # e.g. dt.cost.product / dt.cost.costcenter per subscription
    dimension = r.get("dimension")                              # DCR export only; diag settings have no dimensions
    for k, v in (dimension if isinstance(dimension, dict) else {}).items():
        if v not in (None, ""):
            dims[dim_key(k)] = v

    ts = dt.datetime.strptime(r["time"][:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=dt.timezone.utc)
    dim_s = ",".join(f'{dim_key(k)}="{esc(v)}"' for k, v in dims.items())
    key = f'{metric_key(p, r["metricname"])},{dim_s}'
    if r.get("kind") in ("count", "samples"):
        # Azure aggregates this metric as a Total (or counts its samples) per minute, i.e. a counter: send the minute's
        # increase as a counter delta
        delta = total if kind == "count" else count
        return f'{key} count,delta={delta} {int(ts.timestamp() * 1000)}'
    if count != int(count):
        # Dynatrace needs an integer sample count; some metrics (e.g. SaturationShoebox) report fractional ones.
        # Keep the mean: one sample whose value is the average.
        total, count = avg, 1
    return (f'{key} gauge,min={mn},max={mx},sum={total},count={int(count)} {int(ts.timestamp() * 1000)}')


def has_data(r: dict) -> bool:
    """Does the record carry any value for its minute? (Azure sends empty data points for minutes without activity.)"""
    count = r.get("count")
    if count not in (None, "") and float(count) <= 0:
        return False
    return any(r.get(k) not in (None, "") for k in ("count", "total", "average", "minimum", "maximum"))


NEWLINE = chr(10)


def describe_rejection(resp, batch):
    """The ingest error with the rejected lines quoted (the API reports them by 1-based line number)."""
    try:
        invalid = resp.json()["error"]["invalidLines"]
        return NEWLINE.join(f'{x.get("error")} -> {batch[x["line"] - 1]}' for x in invalid)
    except Exception:
        return resp.text[:1500]


def post_lines(lines):
    for i in range(0, len(lines), 1000):                        # API limit: 1000 lines per request
        resp = requests.post(DT_URL, headers=HEADERS, data=NEWLINE.join(lines[i:i + 1000]), timeout=30)
        if not resp.ok:                                         # let the trigger retry the batch, but say why
            raise requests.HTTPError(f"{resp.status_code} from Dynatrace ingest: {describe_rejection(resp, lines[i:i + 1000])}",
                                     response=resp)


# Poll the Azure Monitor metrics API every minute for the minute that is AZMON_DELAY_MINUTES (default 2) old and
# forward it. What to poll: the configuration (poll_config.py: subscriptions, resource groups, resource types, metrics;
# editable while running), or without one the resources carrying the tag AZMON_TAG (default "dynatrace-nearrealtime").
@app.timer_trigger(schedule="0 * * * * *", arg_name="timer", run_on_startup=False, use_monitor=False)
def poll(timer: func.TimerRequest) -> None:
    start, end = azmon.target_window(delay_minutes=int(os.environ.get("AZMON_DELAY_MINUTES", "2")))
    subscriptions = [s.strip() for s in os.environ.get("AZMON_SUBSCRIPTIONS", "").split(",") if s.strip()] or None
    options = dict(split_dimensions=os.environ.get("AZMON_DIMENSIONS", "all").strip().lower() not in ("none", "off", "false", "no", "0"),
                   top=int(os.environ.get("AZMON_TOP", azmon.DEFAULT_TOP)),
                   parallelism=int(os.environ.get("AZMON_PARALLELISM", "8")))
    config = poll_config.load(azmon.get_token)
    if config:
        records = azmon.fetch_configured(config, subscriptions, start, end, **options)
    else:
        records = azmon.fetch_tagged(os.environ.get("AZMON_TAG") or DEFAULT_TAG, subscriptions, start, end, **options)
    lines, dropped = [], {}
    for r in records:
        if config:
            p = parse_resource_id(r["resourceId"])
            r["extraDimensions"] = poll_config.cost_dimensions(config, p and p["subscription"])
        line = to_line(r)
        if line:
            lines.append(line)
        elif has_data(r):                                       # no data for a minute is normal, but data we can't use isn't
            dropped[r.get("metricName")] = dropped.get(r.get("metricName"), 0) + 1
    if dropped:
        logging.warning("data points not forwarded (unusable values): %s", ", ".join(f"{m} x{n}" for m, n in sorted(dropped.items(), key=str)))
    logging.info("polled %s: forwarding %d data points", start.strftime("%H:%M"), len(lines))
    post_lines(lines)
