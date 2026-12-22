"""Configuration-based selection (no tags): resource types, resource groups, subscriptions and metrics, editable at runtime."""
import json

import pytest

from helpers import parse
from test_poller import (KV, KV_TYPE, SUB, answer_with_every_requested_metric, definition, row)

STORAGE_TYPE = "microsoft.storage/storageaccounts"
STORAGE = f"/subscriptions/{SUB}/resourceGroups/rg-2/providers/Microsoft.Storage/storageAccounts"
OTHER_SUB = "b1b1b1b1-bbbb-cccc-dddd-e1e1e1e1e1e1"


@pytest.fixture
def estate(azure):
    azure.graph_rows = [row(f"{KV}/vault-a"), row(f"{STORAGE}/stor1", STORAGE_TYPE, location="northeurope")]
    azure.definitions = {
        KV_TYPE: [definition("ServiceApiHit", agg="Count"), definition("Availability", agg="Average")],
        STORAGE_TYPE: [definition("Transactions", agg="Total"), definition("Availability", agg="Average")],
    }
    azure.batch_response = answer_with_every_requested_metric
    return azure


def poll_with(load_poller, dynatrace, config, monkeypatch, **kw):
    poll = load_poller(dynatrace.url, **kw)
    monkeypatch.setenv("AZMON_CONFIG", json.dumps(config))
    poll(None)


def test_configuration_selects_by_type_resource_group_and_subscription(dynatrace, estate, load_poller, monkeypatch):
    poll_with(load_poller, dynatrace, {"subscriptions": [SUB, OTHER_SUB], "resourceGroups": ["RG-1", "rg-2"],
                                      "resourceTypes": [KV_TYPE, STORAGE_TYPE]}, monkeypatch)
    (graph,) = estate.graph_calls
    assert graph["subscriptions"] == [SUB, OTHER_SUB]
    assert "type in~ ('microsoft.keyvault/vaults', 'microsoft.storage/storageaccounts')" in graph["query"]
    assert "resourceGroup in~ ('rg-1', 'rg-2')" in graph["query"]
    assert "tags[" not in graph["query"]                                       # no tag involved
    assert len(dynatrace.lines) == 4                                            # 2 metrics x 2 resources


def test_everything_is_polled_when_the_configuration_names_nothing(dynatrace, estate, load_poller, monkeypatch):
    poll_with(load_poller, dynatrace, {}, monkeypatch)
    (graph,) = estate.graph_calls
    assert graph["query"] == "resources | project id, type, location, subscriptionId"
    assert "subscriptions" not in graph


def test_subscriptions_fall_back_to_the_app_setting(dynatrace, estate, load_poller, monkeypatch):
    poll_with(load_poller, dynatrace, {"resourceTypes": [KV_TYPE]}, monkeypatch, subscriptions=[SUB])
    assert estate.graph_calls[0]["subscriptions"] == [SUB]


def test_metrics_can_be_listed_globally_and_per_type(dynatrace, estate, load_poller, monkeypatch):
    poll_with(load_poller, dynatrace, {"metrics": ["availability", "Transactions", "DoesNotExist"],
                                      "metricsByType": {KV_TYPE.upper(): ["ServiceApiHit"]}}, monkeypatch)
    asked = {c["params"]["metricnamespace"]: c["params"]["metricnames"] for c in estate.batch_calls}
    assert asked == {KV_TYPE: "ServiceApiHit",                                  # per-type list wins
                     STORAGE_TYPE: "Availability,Transactions"}                 # global list: unknown names skipped, case fixed


def test_resource_id_patterns_include_and_exclude(dynatrace, estate, load_poller, monkeypatch):
    estate.graph_rows = [row(f"{KV}/vault-prod-1"), row(f"{KV}/vault-prod-2-test"), row(f"{KV}/vault-dev-1"),
                         row(f"{STORAGE}/stor1", STORAGE_TYPE, location="northeurope")]
    poll_with(load_poller, dynatrace, {"resourceTypes": [KV_TYPE], "resourceIds": ["/VAULT-PROD-"],
                                      "excludeResourceIds": ["-test$"]}, monkeypatch)
    (call,) = [c for c in estate.batch_calls if c["params"]["metricnamespace"] == KV_TYPE][:1]
    assert call["resourceids"] == [f"{KV}/vault-prod-1".lower()]               # vault-prod-2-test and vault-dev-1 are out
    assert {parse(l)["dims"]["azure.resource.name"] for l in dynatrace.lines} == {"vault-prod-1"}


def test_resource_id_patterns_work_across_types(dynatrace, estate, load_poller, monkeypatch):
    poll_with(load_poller, dynatrace, {"resourceIds": [r"/resourcegroups/rg-2/"]}, monkeypatch)
    assert {c["params"]["metricnamespace"] for c in estate.batch_calls} == {STORAGE_TYPE}


def test_exclude_only(dynatrace, estate, load_poller, monkeypatch):
    poll_with(load_poller, dynatrace, {"excludeResourceIds": ["storage"]}, monkeypatch)
    assert {c["params"]["metricnamespace"] for c in estate.batch_calls} == {KV_TYPE}


def test_invalid_regular_expressions_are_rejected(dynatrace, estate, load_poller, monkeypatch):
    with pytest.raises(ValueError, match="regular expression"):
        poll_with(load_poller, dynatrace, {"resourceIds": ["(unclosed"]}, monkeypatch)
    assert estate.graph_calls == []


def test_star_means_all(dynatrace, estate, load_poller, monkeypatch):
    poll_with(load_poller, dynatrace, {"resourceTypes": "*", "resourceGroups": ["*"], "metrics": "*"}, monkeypatch)
    assert estate.graph_calls[0]["query"] == "resources | project id, type, location, subscriptionId"
    assert len(dynatrace.lines) == 4


def test_unsafe_names_are_rejected(dynatrace, estate, load_poller, monkeypatch):
    with pytest.raises(ValueError):
        poll_with(load_poller, dynatrace, {"resourceGroups": ["x'] | take 1 //\\"]}, monkeypatch)
    assert estate.graph_calls == []


def test_quotes_in_names_are_escaped(dynatrace, estate, load_poller, monkeypatch):
    poll_with(load_poller, dynatrace, {"resourceGroups": ["o'brien"]}, monkeypatch)
    assert "('o''brien')" in estate.graph_calls[0]["query"]


@pytest.mark.parametrize("bad", [{"resourceGroup": ["rg"]}, [], {"metrics": [1]}, {"metricsByType": ["x"]}])
def test_invalid_configurations_are_rejected(dynatrace, estate, load_poller, monkeypatch, bad):
    with pytest.raises(ValueError):
        poll_with(load_poller, dynatrace, bad, monkeypatch)
    assert estate.graph_calls == []


def test_configuration_file(dynatrace, estate, load_poller, monkeypatch, tmp_path):
    f = tmp_path / "config.json"
    f.write_text('﻿{"resourceTypes": ["%s"]}' % KV_TYPE, encoding="utf-8")
    poll = load_poller(dynatrace.url)
    monkeypatch.setenv("AZMON_CONFIG_FILE", str(f))
    poll(None)
    assert KV_TYPE in estate.graph_calls[0]["query"]


# --- the configuration blob, edited at runtime ----------------------------------------------------------------------

def test_configuration_is_read_from_a_blob_with_the_managed_identity(dynatrace, estate, load_poller, monkeypatch):
    estate.blob = json.dumps({"resourceTypes": [KV_TYPE]})
    poll = load_poller(dynatrace.url)
    monkeypatch.setenv("AZMON_CONFIG_URL", estate.url + "/config/config.json")
    poll(None)
    (call,) = estate.blob_calls
    assert call["Authorization"] == "Bearer fake-token-for-storage.azure.com"
    assert call["x-ms-version"]
    assert KV_TYPE in estate.graph_calls[0]["query"]


def test_a_sas_url_needs_no_token(dynatrace, estate, load_poller, monkeypatch):
    estate.blob = "{}"
    poll = load_poller(dynatrace.url)
    monkeypatch.setenv("AZMON_CONFIG_URL", estate.url + "/config/config.json?sv=2022&sig=abc")
    poll(None)
    assert "Authorization" not in estate.blob_calls[0]


def test_an_edit_takes_effect_on_the_next_poll(dynatrace, estate, load_poller, monkeypatch):
    estate.blob = json.dumps({"resourceTypes": [KV_TYPE]})
    poll = load_poller(dynatrace.url)
    monkeypatch.setenv("AZMON_CONFIG_URL", estate.url + "/config/config.json")
    monkeypatch.setenv("AZMON_CONFIG_REFRESH_SECONDS", "0")
    poll(None)
    estate.blob = json.dumps({"resourceTypes": [STORAGE_TYPE], "metrics": ["Transactions"]})      # edited in the portal
    poll(None)
    queries = [g["query"] for g in estate.graph_calls]
    assert KV_TYPE in queries[0] and STORAGE_TYPE in queries[1]
    assert estate.batch_calls[-1]["params"]["metricnames"] == "Transactions"


def test_the_configuration_is_cached_between_polls(dynatrace, estate, load_poller, monkeypatch):
    estate.blob = "{}"
    poll = load_poller(dynatrace.url)
    monkeypatch.setenv("AZMON_CONFIG_URL", estate.url + "/config/config.json")
    poll(None)
    poll(None)
    assert len(estate.blob_calls) == 1


def test_a_broken_edit_keeps_the_last_good_configuration(dynatrace, estate, load_poller, monkeypatch):
    estate.blob = json.dumps({"resourceTypes": [KV_TYPE]})
    poll = load_poller(dynatrace.url)
    monkeypatch.setenv("AZMON_CONFIG_URL", estate.url + "/config/config.json")
    monkeypatch.setenv("AZMON_CONFIG_REFRESH_SECONDS", "0")
    poll(None)
    estate.blob = '{"resourceTypes": ['                                       # half-typed JSON
    poll(None)
    estate.blob = None                                                          # blob deleted / storage unreachable
    poll(None)
    assert KV_TYPE in estate.graph_calls[0]["query"]                           # (the resource list itself is cached)
    assert len(dynatrace.requests) == 3                                         # all three polls went through


def test_without_a_usable_configuration_at_start_nothing_is_polled(dynatrace, estate, load_poller, monkeypatch):
    estate.blob = None
    poll = load_poller(dynatrace.url)
    monkeypatch.setenv("AZMON_CONFIG_URL", estate.url + "/config/config.json")
    with pytest.raises(Exception):
        poll(None)                                     # does not silently fall back to polling everything / by tag
    assert estate.graph_calls == [] and dynatrace.requests == []


# --- cost allocation per subscription ---------------------------------------------------------------------------------

OTHER_KV = f"/subscriptions/{OTHER_SUB}/resourceGroups/rg-9/providers/Microsoft.KeyVault/vaults"


def two_subscriptions(estate):
    estate.graph_rows = [row(f"{KV}/vault-a"), row(f"{OTHER_KV}/vault-z", sub=OTHER_SUB)]
    estate.definitions = {KV_TYPE: [definition("Availability", agg="Average")]}


def cost_dims(dynatrace):
    return {parse(l)["dims"]["azure.resource.name"]:
            {k: v for k, v in parse(l)["dims"].items() if k.startswith("dt.cost.")} for l in dynatrace.lines}


def test_cost_allocation_per_subscription(dynatrace, estate, load_poller, monkeypatch):
    two_subscriptions(estate)
    poll_with(load_poller, dynatrace, {"resourceTypes": [KV_TYPE], "costAllocation": {
        SUB.upper(): {"product": "webshop", "costcenter": "CC-1"},
        OTHER_SUB: {"costcenter": "CC-2"}}}, monkeypatch)
    assert cost_dims(dynatrace) == {"vault-a": {"dt.cost.product": "webshop", "dt.cost.costcenter": "CC-1"},
                                    "vault-z": {"dt.cost.costcenter": "CC-2"}}


def test_cost_allocation_default_and_override(dynatrace, estate, load_poller, monkeypatch):
    two_subscriptions(estate)
    poll_with(load_poller, dynatrace, {"resourceTypes": [KV_TYPE], "costAllocation": {
        "*": {"product": "shared", "costcenter": "CC-0"}, SUB: {"costcenter": "CC-1"}}}, monkeypatch)
    assert cost_dims(dynatrace) == {"vault-a": {"dt.cost.product": "shared", "dt.cost.costcenter": "CC-1"},
                                    "vault-z": {"dt.cost.product": "shared", "dt.cost.costcenter": "CC-0"}}


def test_no_cost_allocation_means_no_cost_dimensions(dynatrace, estate, load_poller, monkeypatch):
    two_subscriptions(estate)
    poll_with(load_poller, dynatrace, {"resourceTypes": [KV_TYPE]}, monkeypatch)
    assert cost_dims(dynatrace) == {"vault-a": {}, "vault-z": {}}


@pytest.mark.parametrize("bad", [{SUB: {"team": "x"}}, {SUB: {}}, {SUB: {"product": ""}}, {SUB: "webshop"}, ["x"]])
def test_invalid_cost_allocation_is_rejected(dynatrace, estate, load_poller, monkeypatch, bad):
    with pytest.raises(ValueError):
        poll_with(load_poller, dynatrace, {"costAllocation": bad}, monkeypatch)
    assert estate.graph_calls == []
