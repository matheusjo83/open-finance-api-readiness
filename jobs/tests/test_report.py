"""The detection report over exported runs: the metrics, the gate, the Markdown, and a report
over several runs at once."""

from functools import reduce

import pytest

from metrics import ALL_CLASSES, REPORTING_CLASSES, aggregates, compute, gate, markdown, per_exchange, wilson


_reports = {}


def report(runs, *names):
    """(aggregates, metrics) over the named runs; aggregates are copied, so tests may edit them."""
    if names not in _reports:
        _reports[names] = _report(runs, *names)
    agg, metrics = _reports[names]
    return {**agg, "by_label": {k: dict(v) for k, v in agg["by_label"].items()}}, metrics


def _report(runs, *names):
    parts = [runs(n) for n in names]
    union = lambda dfs: reduce(lambda a, b: a.unionByName(b), dfs)  # noqa: E731
    rows = per_exchange(union([p.tables["exchanges"] for p in parts]), union([p.tables["contract_results"] for p in parts]),
                        union([p.tables["business_checks"] for p in parts]), union([p.labels for p in parts]))
    agg = aggregates(rows)
    return agg, compute(agg)


def by(rows, key):
    return {r[key]: r for r in rows}


def test_wilson():
    assert wilson(0, 0) == (None, None, None)
    p, low, high = wilson(1, 2)
    assert p == 0.5 and 0.09 < low < 0.1 and 0.9 < high < 0.91
    p, low, high = wilson(10, 10)
    assert p == 1 and high == 1 and 0.72 < low < 0.73


def test_default_run_holds_the_invariants(runs):
    agg, metrics = report(runs, "default")
    assert gate(metrics) == []
    layers = by(metrics["by_layer"], "layer")
    assert layers["contract"]["precision"] == 1 and layers["contract"]["recall_strict"] == 1
    assert layers["business"]["precision"] == 1 and layers["business"]["recall_conditional"] == 1
    classes = by(metrics["by_class"], "defect_class")
    assert sum(classes[c]["positives"] for c in ALL_CLASSES) == sum(
        v["n"] for k, v in agg["by_label"].items() if k != "clean")
    for c in classes.values():
        assert c["detected"] + c["inconclusive"] + c["missed"] == c["positives"]


def test_payments_run_holds_the_invariants(runs):
    """The payment classes, each found by its rule: precision 1 per rule but matches-consent, which
    also finds a key's conflict accepted (a payment diverging from its consent)."""
    _, metrics = report(runs, "payments")
    assert gate(metrics) == []
    rules = by(metrics["by_rule"], "rule")
    fired = [r for r in rules.values() if r["rule"].startswith("payment.") and r["flagged"]]
    assert len(fired) == 8 and all(r["precision"] == 1 for r in fired)


def test_payment_status_run_holds_the_invariants(runs):
    """The status reports' classes, each found by its rule, the payments as the unit."""
    agg, metrics = report(runs, "payment-status")
    assert gate(metrics) == []
    assert agg["payments"] == runs("payment-status").tables["payment_status"].count()
    layer = by(metrics["by_layer"], "layer")["reporting"]
    assert layer["precision"] == 1 and layer["recall_strict"] == 1
    classes = by(metrics["by_class"], "defect_class")
    assert all(classes[c]["positives"] > 0 and classes[c]["detected"] == classes[c]["positives"] for c in REPORTING_CLASSES)
    rules = by(metrics["by_rule"], "rule")
    assert all(rules[f"reporting.{c}"]["precision"] == 1 for c in REPORTING_CLASSES)


def test_rule_precision_and_matrix(runs):
    _, metrics = report(runs, "default")
    rules = by(metrics["by_rule"], "rule")
    assert rules["strict.undeclared-field"]["flagged"] > 0 and rules["strict.undeclared-field"]["precision"] == 1
    # schema.body only ever fires on its two classes.
    assert rules["schema.body"]["precision"] == 1
    cells = {(c["label"], c["rule"]): c["exchanges"] for c in metrics["matrix"]}
    assert not any(label == "clean" for label, _ in cells)
    assert any(label == "missing-interaction-id" and rule == "interaction-id.echo" for label, rule in cells)


def test_gate_catches_a_false_positive(runs):
    agg, _ = report(runs, "default")
    agg["by_label"]["clean"] = {**agg["by_label"]["clean"], "business_flagged": 1}
    problems = gate(compute(agg))
    assert problems and "business precision" in problems[0]


def test_gate_catches_a_miss(runs):
    agg, _ = report(runs, "default")
    row = agg["by_label"]["undeclared-field"]
    agg["by_label"]["undeclared-field"] = {**row, "contract_flagged": row["contract_flagged"] - 1}
    assert any("undeclared-field: 1 missed" in p for p in gate(compute(agg)))


def test_several_runs_add_up(runs):
    one, _ = report(runs, "default")
    both, metrics = report(runs, "default", "clean")
    assert both["runs"] == ["clean", "default"] and both["exchanges"] == one["exchanges"] + runs("clean").exchanges.count()
    assert gate(metrics) == []


@pytest.mark.parametrize("name", ["clean", "default"])
def test_markdown(runs, name):
    agg, metrics = report(runs, name)
    text = markdown(name, agg, metrics, gate(metrics))
    assert text.startswith(f"# Detection report: {name}")
    for section in ("## By layer", "## By defect class", "## By rule", "## Who found what", "## Gate"):
        assert section in text
    assert "All invariants hold" in text or name == "clean"


def test_each_institution_is_measured_apart(runs):
    """Decision 67: two institutions in one report (the default run as A, the clean run as B):
    each measured apart, adding up to the whole; a clean institution flags nothing, and the gate
    names an institution where it does."""
    from pyspark.sql import functions as F

    def at(df, org):
        return df.withColumn("server_org_id", F.lit(org))

    a, b = runs("default"), runs("clean")
    rows = per_exchange(at(a.tables["exchanges"], "A").unionByName(at(b.tables["exchanges"], "B")),
                        a.tables["contract_results"].unionByName(b.tables["contract_results"]),
                        a.tables["business_checks"].unionByName(b.tables["business_checks"]),
                        at(a.labels, "A").unionByName(at(b.labels, "B"), allowMissingColumns=True))
    agg = aggregates(rows)
    metrics = compute(agg)
    assert gate(metrics) == []
    by = {(r["institution"], r["layer"]): r for r in metrics["by_institution"]}
    assert {org for org, _ in by} == {"A", "B"}
    for layer in metrics["by_layer"]:
        for key in ("positives", "detected", "flagged"):
            assert by["A", layer["layer"]][key] + by["B", layer["layer"]][key] == layer[key]
    assert all(by["B", l][k] == 0 for l in ("contract", "business", "reporting") for k in ("positives", "flagged"))
    assert by["A", "contract"]["positives"] > 0 and "## By institution" in markdown("x", agg, metrics, [])
    # One clean unit of B flagged by the business layer.
    agg["by_institution"]["B"]["clean"] = {**agg["by_institution"]["B"]["clean"], "business_flagged": 1}
    assert any(p.startswith("institution B: no defect, 1 units flagged") for p in gate(compute(agg)))
