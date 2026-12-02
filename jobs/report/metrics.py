"""Detection metrics (docs/report.md): what each layer found, against the proxy's labels.

The unit is the exchange (interaction_id), and for the payment status reports the payment
(`payment-status:<paymentId>`, v3.1.0). A label marks a unit positive for its defect class; each
class belongs to one layer and is measured against that layer:

- contract layer: flagged when the contract verdict is fail or warn;
- business layer: flagged with at least one finding; inconclusive when none, but a rule could
  not decide;
- reporting layer: the same, with the `reporting.` rules over the payments (decision 61).

Each unit belongs to an institution (`server_org_id`, decision 67): the metrics per layer are
also computed per institution, and the gate holds in each.

Per class: detected, inconclusive, missed, recall (strict: inconclusive counts as missed;
conditional: over the conclusive positives). Per rule: precision against the classes the rule
targets. Per layer: precision against any defect of that layer. Proportions come with a 95 %
Wilson interval. The aggregates are computed in Spark; the metrics, the gate and the Markdown in
the driver (a handful of rows).
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from typing import Any

from pyspark.sql import DataFrame
from pyspark.sql import functions as F

CONTRACT_CLASSES = ["missing-required-field", "invalid-format", "missing-interaction-id", "undeclared-field",
                    "bad-signature", "wrong-claims", "unsigned-response"]
BUSINESS_CLASSES = ["inconsistent-balance", "broken-pagination", "consent-not-enforced", "transaction-outside-window",
                    "broken-extension-history", "extension-not-reflected", "permission-rule-ignored",
                    "wrong-permission-error", "permissions-not-trimmed", "pending-resource-served",
                    "multiple-approval-ignored", "idempotency-ignored", "idempotency-conflict-accepted",
                    "payment-diverges-accepted", "pending-approval-paid", "consent-not-consumed", "status-regression",
                    "cancellation-wrongly-accepted", "settlement-not-reflected"]
REPORTING_CLASSES = ["status-report-missing", "payment-type-mismatch", "final-status-mismatch", "reason-missing",
                     "schd-missing", "status-report-late", "status-report-discarded", "invalid-reason-code"]
CONTRACT_PREFIXES = ("schema.", "interaction-id.", "strict.", "signature.")
REPORTING_PREFIX = "reporting."
REPORTING_ROUTE = "payment-status"
LAYERS = ("contract", "business", "reporting")
ALL_CLASSES = CONTRACT_CLASSES + BUSINESS_CLASSES + REPORTING_CLASSES
LAYER_OF = {**{c: "contract" for c in CONTRACT_CLASSES}, **{c: "business" for c in BUSINESS_CLASSES},
            **{c: "reporting" for c in REPORTING_CLASSES}}
# The classes each rule is meant to find (precision per rule). The schema rules for status,
# content type and operation aim at no class in particular: any contract defect counts.
TARGETS = {
    "schema.body": ["missing-required-field", "invalid-format"],
    "schema.header": ["missing-interaction-id"],
    "schema.status": CONTRACT_CLASSES, "schema.content-type": CONTRACT_CLASSES, "schema.operation": CONTRACT_CLASSES,
    "interaction-id.echo": ["missing-interaction-id"],
    "strict.undeclared-field": ["undeclared-field"],
    # A pending account served with made-up data breaks its balance too, when its history is read.
    "balance.matches-transactions": ["inconsistent-balance", "pending-resource-served"],
    "pagination.duplicate-item": ["broken-pagination"],
    "pagination.missing-next": ["broken-pagination"],
    "pagination.total-records": ["broken-pagination"],
    "consent.enforced": ["consent-not-enforced"],
    "transactions.within-window": ["transaction-outside-window"],
    "extensions.history-consistent": ["broken-extension-history"],
    "consent.extension-reflected": ["extension-not-reflected"],
    "consent.permission-groups": ["permission-rule-ignored", "wrong-permission-error"],
    "consent.permissions-granted": ["permissions-not-trimmed"],
    "accounts.listed": ["pending-resource-served"],
    "consent.renewal-approvals": ["multiple-approval-ignored"],
    # The Payments API (decision 57). A message served as JSON where a signed one is declared
    # breaks the content type too; a key's conflict accepted is a payment diverging from its consent.
    "signature.present": ["unsigned-response"],
    "signature.valid": ["bad-signature"],
    "signature.claims": ["wrong-claims"],
    "payment.idempotent-repeat": ["idempotency-ignored"],
    "payment.idempotency-conflict": ["idempotency-conflict-accepted"],
    "payment.matches-consent": ["payment-diverges-accepted", "idempotency-conflict-accepted"],
    "payment.consent-authorised": ["pending-approval-paid"],
    "payment.consent-consumed": ["consent-not-consumed"],
    "payment.status-order": ["status-regression"],
    "payment.cancellation-allowed": ["cancellation-wrongly-accepted"],
    "payment.settlement-reflected": ["settlement-not-reflected"],
    # The payment status reports (decision 61): one rule per class.
    **{f"{REPORTING_PREFIX}{c}": [c] for c in REPORTING_CLASSES},
}
CLEAN = "clean"
UNKNOWN = "unknown"  # the institution of a v3 run's unit
Z = 1.959964  # 95 %


def wilson(successes: int, total: int) -> tuple[float | None, float | None, float | None]:
    """(estimate, low, high) of a proportion; all None without observations."""
    if total == 0:
        return None, None, None
    p = successes / total
    centre = p + Z * Z / (2 * total)
    margin = Z * math.sqrt(p * (1 - p) / total + Z * Z / (4 * total * total))
    scale = 1 + Z * Z / total
    low = 0.0 if successes == 0 else max(0.0, (centre - margin) / scale)
    high = 1.0 if successes == total else min(1.0, (centre + margin) / scale)
    return p, low, high


def _said(checks: DataFrame, layer: str) -> DataFrame:
    """Per unit, what a layer's rules said: flagged, inconclusive, the rules that found."""
    return checks.groupBy("interaction_id").agg(
        F.max(F.col("outcome") == "finding").alias(f"{layer}_flagged"),
        F.max(F.col("outcome") == "inconclusive").alias(f"{layer}_inconclusive"),
        F.array_sort(F.array_distinct(F.collect_list(F.when(F.col("outcome") == "finding", F.col("rule")))))
        .alias(f"{layer}_rules"))


def _org(df: DataFrame):
    """The institution of a row: its server_org_id (decision 66), null in v3's runs."""
    return F.col("server_org_id") if "server_org_id" in df.columns else F.lit(None).cast("string")


def per_exchange(exchanges: DataFrame, contract: DataFrame, checks: DataFrame, labels: DataFrame) -> DataFrame:
    """One row per unit (an exchange, or a payment of the status reports): its label and what each
    layer said."""
    reporting = F.col("rule").startswith(REPORTING_PREFIX)
    business, status = _said(checks.where(~reporting), "business"), _said(checks.where(reporting), "reporting")
    verdicts = contract.select("interaction_id", F.col("verdict").alias("contract_verdict"),
                               F.col("rules").alias("contract_rules"))
    # Every payment the proxy reported on is labelled, clean or not: the payments are the units.
    payments = (labels.where(F.col("route") == REPORTING_ROUTE)
                .select("run_id", "interaction_id", F.lit(REPORTING_ROUTE).alias("operation"),
                        F.lit(None).cast("int").alias("status"), _org(labels).alias("unit_org")))
    empty = F.array().cast("array<string>")

    def flag(layer: str) -> list:
        flagged = F.coalesce(f"{layer}_flagged", F.lit(False))
        return [flagged.alias(f"{layer}_flagged"),
                (F.coalesce(f"{layer}_inconclusive", F.lit(False)) & ~flagged).alias(f"{layer}_inconclusive")]
    return (exchanges.select("run_id", "interaction_id", "operation", "status", _org(exchanges).alias("unit_org"))
            .unionByName(payments)
            .join(labels.select("interaction_id", "defect_class", "defect_layer", _org(labels).alias("label_org")),
                  "interaction_id", "left")
            .join(verdicts, "interaction_id", "left").join(business, "interaction_id", "left")
            .join(status, "interaction_id", "left")
            .select("run_id", "interaction_id", "operation", "status",
                    F.coalesce("unit_org", "label_org", F.lit(UNKNOWN)).alias("institution"),
                    F.coalesce("defect_class", F.lit(CLEAN)).alias("label"),
                    F.col("defect_layer"),
                    F.coalesce(F.col("contract_verdict").isin("fail", "warn"), F.lit(False)).alias("contract_flagged"),
                    *flag("business"), *flag("reporting"),
                    F.coalesce("contract_rules", empty).alias("contract_rules"),
                    F.coalesce("business_rules", empty).alias("business_rules"),
                    F.coalesce("reporting_rules", empty).alias("reporting_rules")))


COUNTS = ["contract_flagged", "business_flagged", "business_inconclusive", "reporting_flagged", "reporting_inconclusive"]


def aggregates(rows: DataFrame) -> dict[str, Any]:
    """The counts the metrics need, collected to the driver."""
    counts = [F.count("*").alias("n"), *(F.sum(F.col(c).cast("int")).alias(c) for c in COUNTS)]
    grouped = rows.groupBy("institution", "label").agg(*counts).collect()
    by_institution: dict[str, dict[str, dict]] = {}
    by_label: dict[str, dict] = {}
    for r in grouped:
        row = r.asDict()
        by_institution.setdefault(row.pop("institution"), {})[r["label"]] = row
        total = by_label.setdefault(r["label"], {"label": r["label"], "n": 0, **{c: 0 for c in COUNTS}})
        for c in ["n", *COUNTS]:
            total[c] += row[c] or 0
    fired = (rows.select("label", F.explode(F.concat("contract_rules", "business_rules", "reporting_rules")).alias("rule"))
             .groupBy("label", "rule").count().collect())
    matrix: dict[str, dict[str, int]] = {}
    for r in fired:
        matrix.setdefault(r["label"], {})[r["rule"]] = r["count"]
    payments = rows.where(F.col("operation") == REPORTING_ROUTE).count()
    return {"by_label": by_label, "by_institution": by_institution, "matrix": matrix,
            "exchanges": rows.count() - payments, "payments": payments,
            "runs": sorted(r["run_id"] for r in rows.select("run_id").distinct().collect())}


def _classes(by_label: dict[str, dict]) -> list[dict[str, Any]]:
    classes = []
    for cls in ALL_CLASSES:
        layer = LAYER_OF[cls]
        row = by_label.get(cls, {})
        n = row.get("n", 0) or 0
        detected = (row.get(f"{layer}_flagged") or 0)
        inconclusive = 0 if layer == "contract" else min(row.get(f"{layer}_inconclusive") or 0, n - detected)
        strict, s_lo, s_hi = wilson(detected, n)
        cond, c_lo, c_hi = wilson(detected, n - inconclusive)
        classes.append({"defect_class": cls, "layer": layer, "positives": n, "detected": detected,
                        "inconclusive": inconclusive, "missed": n - detected - inconclusive,
                        "recall_strict": strict, "recall_strict_low": s_lo, "recall_strict_high": s_hi,
                        "recall_conditional": cond, "recall_conditional_low": c_lo, "recall_conditional_high": c_hi})
    return classes


def _layers(by_label: dict[str, dict], classes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    layers = []
    for layer in LAYERS:
        flagged = sum((row.get(f"{layer}_flagged") or 0) for row in by_label.values())
        true = sum((row.get(f"{layer}_flagged") or 0) for label, row in by_label.items() if LAYER_OF.get(label) == layer)
        own = [c for c in classes if c["layer"] == layer]
        positives, detected = sum(c["positives"] for c in own), sum(c["detected"] for c in own)
        inconclusive = sum(c["inconclusive"] for c in own)
        p, p_lo, p_hi = wilson(true, flagged)
        r, r_lo, r_hi = wilson(detected, positives)
        rc, rc_lo, rc_hi = wilson(detected, positives - inconclusive)
        layers.append({"layer": layer, "flagged": flagged, "true_positives": true, "precision": p,
                       "precision_low": p_lo, "precision_high": p_hi, "positives": positives, "detected": detected,
                       "inconclusive": inconclusive, "recall_strict": r, "recall_strict_low": r_lo,
                       "recall_strict_high": r_hi, "recall_conditional": rc, "recall_conditional_low": rc_lo,
                       "recall_conditional_high": rc_hi})
    return layers


def compute(agg: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    by_label, matrix = agg["by_label"], agg["matrix"]
    classes = _classes(by_label)
    rules = []
    for rule, targets in TARGETS.items():
        flagged = sum(counts.get(rule, 0) for counts in matrix.values())
        true = sum(matrix.get(c, {}).get(rule, 0) for c in targets)
        p, lo, hi = wilson(true, flagged)
        rules.append({"rule": rule, "layer": "contract" if rule.startswith(CONTRACT_PREFIXES)
                      else "reporting" if rule.startswith(REPORTING_PREFIX) else "business",
                      "targets": ",".join(targets), "flagged": flagged, "true_positives": true,
                      "precision": p, "precision_low": lo, "precision_high": hi})

    layers = _layers(by_label, classes)
    # Per institution (decision 67): each one's layers, with the units it has.
    institutions = [{"institution": org, **row}
                    for org, rows in sorted((agg.get("by_institution") or {}).items())
                    for row in _layers(rows, _classes(rows))]

    cells = [{"label": label, "rule": rule, "exchanges": n}
             for label, counts in sorted(matrix.items()) for rule, n in sorted(counts.items())]
    return {"by_class": classes, "by_rule": rules, "by_layer": layers, "by_institution": institutions, "matrix": cells}


def gate(metrics: dict[str, list[dict[str, Any]]]) -> list[str]:
    """The invariants the catalogue guarantees; a non-empty list fails the job (--gate)."""
    problems = []
    for layer in metrics["by_layer"]:
        if layer["flagged"] and layer["precision"] != 1:
            problems.append(f"{layer['layer']} precision {layer['precision']:.3f} "
                            f"({layer['flagged'] - layer['true_positives']} false positives)")
    for c in metrics["by_class"]:
        if c["recall_conditional"] is not None and c["recall_conditional"] != 1:
            problems.append(f"{c['defect_class']}: {c['missed']} missed of {c['positives'] - c['inconclusive']} conclusive")
        if c["layer"] == "contract" and c["inconclusive"]:
            problems.append(f"{c['defect_class']}: contract checks cannot be inconclusive")
    if not any(c["detected"] for c in metrics["by_class"]):
        problems.append("no defect detected at all")
    # In each institution too (decision 67): one without any defect has nothing flagged (a clean
    # institution), and each layer's precision and conditional recall are 1 there as well.
    for org in sorted({r["institution"] for r in metrics.get("by_institution", [])}):
        rows = [r for r in metrics["by_institution"] if r["institution"] == org]
        if not any(r["positives"] for r in rows) and any(r["flagged"] for r in rows):
            problems.append(f"institution {org}: no defect, {sum(r['flagged'] for r in rows)} units flagged")
        for r in rows:
            if r["flagged"] and r["precision"] != 1:
                problems.append(f"institution {org}: {r['layer']} precision {r['precision']:.3f}")
            if r["recall_conditional"] is not None and r["recall_conditional"] != 1:
                problems.append(f"institution {org}: {r['layer']} conditional recall {r['recall_conditional']:.3f}")
    return problems


def _pct(value: float | None, low: float | None = None, high: float | None = None) -> str:
    if value is None:
        return "—"
    text = f"{value:.0%}" if value in (0, 1) else f"{value:.1%}"
    return text if low is None else f"{text} [{low:.0%}–{high:.0%}]"


def markdown(name: str, agg: dict[str, Any], metrics: dict[str, list[dict[str, Any]]], problems: Iterable[str]) -> str:
    lines = [f"# Detection report: {name}", "",
             f"Runs: {', '.join(f'`{r}`' for r in agg['runs'])}. Exchanges: {agg['exchanges']}. "
             f"Payments (the unit of the status reports): {agg.get('payments', 0)}. Intervals: 95 % Wilson.", "", "## By layer", "",
             "| Layer | Precision | Recall (strict) | Recall (conditional) | Detected | Inconclusive | Positives |",
             "|---|---|---|---|---|---|---|"]
    for r in metrics["by_layer"]:
        lines.append(f"| {r['layer']} | {_pct(r['precision'], r['precision_low'], r['precision_high'])} "
                     f"| {_pct(r['recall_strict'], r['recall_strict_low'], r['recall_strict_high'])} "
                     f"| {_pct(r['recall_conditional'], r['recall_conditional_low'], r['recall_conditional_high'])} "
                     f"| {r['detected']} | {r['inconclusive']} | {r['positives']} |")
    if len(metrics.get("by_institution", [])) > len(LAYERS):
        lines += ["", "## By institution", "",
                  "| Institution | Layer | Flagged | Precision | Recall (conditional) | Detected | Inconclusive | Positives |",
                  "|---|---|---|---|---|---|---|---|"]
        for r in metrics["by_institution"]:
            lines.append(f"| `{r['institution']}` | {r['layer']} | {r['flagged']} "
                         f"| {_pct(r['precision'], r['precision_low'], r['precision_high'])} "
                         f"| {_pct(r['recall_conditional'], r['recall_conditional_low'], r['recall_conditional_high'])} "
                         f"| {r['detected']} | {r['inconclusive']} | {r['positives']} |")
    lines += ["", "## By defect class", "",
              "| Class | Layer | Positives | Detected | Inconclusive | Missed | Recall (strict) | Recall (conditional) |",
              "|---|---|---|---|---|---|---|---|"]
    for c in metrics["by_class"]:
        lines.append(f"| `{c['defect_class']}` | {c['layer']} | {c['positives']} | {c['detected']} | {c['inconclusive']} "
                     f"| {c['missed']} | {_pct(c['recall_strict'], c['recall_strict_low'], c['recall_strict_high'])} "
                     f"| {_pct(c['recall_conditional'], c['recall_conditional_low'], c['recall_conditional_high'])} |")
    lines += ["", "## By rule", "", "| Rule | Layer | Flagged | Hits on its targets | Precision |", "|---|---|---|---|---|"]
    for r in metrics["by_rule"]:
        if r["flagged"]:
            lines.append(f"| `{r['rule']}` | {r['layer']} | {r['flagged']} | {r['true_positives']} "
                         f"| {_pct(r['precision'], r['precision_low'], r['precision_high'])} |")
    rules = sorted({cell["rule"] for cell in metrics["matrix"]})
    lines += ["", "## Who found what", "", "Units per label (rows) and rule that fired (columns).", "",
              "| Label | " + " | ".join(f"`{r}`" for r in rules) + " |", "|---|" + "---|" * len(rules)]
    counts = {(c["label"], c["rule"]): c["exchanges"] for c in metrics["matrix"]}
    for label in [CLEAN] + ALL_CLASSES:
        if label in agg["by_label"]:
            lines.append(f"| `{label}` | " + " | ".join(str(counts.get((label, r), "")) for r in rules) + " |")
    problems = list(problems)
    lines += ["", "## Gate", ""] + ([f"- {p}" for p in problems] if problems else
                                    ["All invariants hold: precision 1 in every layer, conditional recall 1 in every "
                                     "class, no inconclusive contract check, in every institution."])
    return "\n".join(lines) + "\n"
