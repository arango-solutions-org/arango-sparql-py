"""The reference alerts name metrics the service exports: PRD §9.7, §8.6 T10.

A rule over a metric, label or label value that does not exist never fires, and
nothing says so. These tests read ``ops/prometheus/alerts.yaml`` against a real
:class:`~arango_sparql.service.metrics.ServiceMetrics` registry, and pin the
LLM budget the T10 alert compares spend with.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from arango_sparql.service import app
from arango_sparql.service.metrics import METRICS, SCHEMA_OUTCOMES, ServiceMetrics, llm_hourly_budget_usd

pytestmark = pytest.mark.security

ROOT = Path(__file__).resolve().parents[2]
RULES = yaml.safe_load((ROOT / "ops/prometheus/alerts.yaml").read_text())["groups"][0]["rules"]
BY_NAME = {rule["alert"]: rule for rule in RULES}
# A metric name, with its selector when it has one.
_SELECTOR = re.compile(r"\b(arango_sparql_\w+)(?:\{([^}]*)\})?")


def _exported() -> dict[str, set[str]]:
    """Every sample name the service exports → its labels."""
    m = ServiceMetrics(namespace="arango_sparql", tenant_label=False)
    m.observe(route="/translate", status_code=200, seconds=0.01, tenant=None)
    m.observe_error(route="/translate", code="E_X")
    m.observe_llm_call(provider="p", model="m", outcome="ok", cost_usd=1.0)
    m.observe_warning("W_X")
    m.aql_size.labels("BGP").observe(1)
    out: dict[str, set[str]] = {}
    for family in m.registry.collect():
        for sample in family.samples:
            out.setdefault(sample.name, set()).update(sample.labels)
    return out


def _named(text: str) -> list[tuple[str, dict[str, str]]]:
    return [(name, dict(re.findall(r'(\w+)="([^"]*)"', sel or ""))) for name, sel in _SELECTOR.findall(text)]


@pytest.mark.parametrize("rule", RULES, ids=lambda r: r["alert"])
def test_a_rule_names_only_exported_metrics_and_labels(rule: dict[str, Any]) -> None:
    exported = _exported()
    text = rule["expr"] + " " + " ".join(rule["annotations"].values())
    routes = {getattr(r, "path", None) for r in app.router.routes}
    for name, labels in _named(text):
        # Prose may name a histogram without its _bucket suffix; an expression may not.
        prose_histogram = name not in rule["expr"] and f"{name}_bucket" in exported
        assert name in exported or prose_histogram, f"{name} is not exported"
        assert set(labels) <= exported.get(name, set()), f"{name} has no label {set(labels)}"
        if "route" in labels:
            assert labels["route"] in routes
        if "outcome" in labels:
            assert labels["outcome"] in SCHEMA_OUTCOMES


def test_the_rules_are_the_prds() -> None:
    prd = (ROOT / "docs/architecture/PRD.md").read_text()
    section = prd.split("### 9.7 Dashboards & alerts", 1)[1].split("\n---", 1)[0]
    listed = dict(re.findall(r"^\| `(Sparql\w+)` \| (\w+) \|", section, re.MULTILINE))
    assert {name: rule["labels"]["severity"] for name, rule in BY_NAME.items()} == listed


def test_the_cost_alert_compares_spend_with_the_configured_budget() -> None:
    names = [name for name, _ in _named(BY_NAME["SparqlLLMCostBudget"]["expr"])]
    assert names == ["arango_sparql_llm_cost_usd_total", "arango_sparql_llm_hourly_budget_usd"]
    exported = METRICS.registry.get_sample_value(f"{METRICS.namespace}_llm_hourly_budget_usd")
    assert exported == llm_hourly_budget_usd()


@pytest.mark.parametrize(("raw", "expected"), [("", 5.0), ("12.50", 12.5), ("0", 0.0)])
def test_the_budget_reads_its_variable(monkeypatch: pytest.MonkeyPatch, raw: str, expected: float) -> None:
    monkeypatch.setenv("LLM_HOURLY_BUDGET_USD", raw)
    assert llm_hourly_budget_usd() == expected


@pytest.mark.parametrize("raw", ["-1", "five", "nan", "inf"])
def test_a_bad_budget_cannot_switch_the_alert_off(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, raw: str
) -> None:
    monkeypatch.setenv("LLM_HOURLY_BUDGET_USD", raw)
    with caplog.at_level(logging.WARNING, logger="arango_sparql.service.metrics"):
        assert llm_hourly_budget_usd() == 5.0
    assert any("LLM_HOURLY_BUDGET_USD" in r.getMessage() for r in caplog.records)
