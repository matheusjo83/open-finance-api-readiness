"""The security layer's detection report (backlog item 19, stage 4; decision 52): per run of a
variant, what detected it, the conformance suite or our probes; the clean baselines among them;
the gate.

The unit is the run (decision 51), labelled with its variant. Its lines are the suite's
CONFORMANCE lines (security_tools run), one per flavour of the plan it took (decision 58: the
baseline both, a variant its own), and the probes' PROBES line (probes.py), in that order; a run
may have only the probes (CI's runs of the suite's gaps). A module of the payments flavour is
named `payments:<module>`.

- The suite detects a variant when a module does other than the baseline (`unexpected` against
  suite.KNOWN), not counting the modules it only interrupted (noise).
- The probes detect a variant when one of them fails.
- A baseline run is clean when no module is unexpected (noise included: the gate of the
  baseline is strict) and every probe passed.

The gate: every baseline clean; every probe made its point (no `error`); every variant detected,
except a masked one (variants.Variant.masked_by), which no detector may see either: a detection
there says the masking is gone, and the report has to be read again.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from . import probes as probes_module
from . import variants


def _named(record: dict[str, Any], modules: list[str]) -> list[str]:
    flavour = record.get("flavour") or "accounts"
    return [m if flavour == "accounts" else f"{flavour}:{m}" for m in modules]


@dataclass
class Run:
    variant: str | None
    conformances: list[dict[str, Any]] = field(default_factory=list)
    probes: list[dict[str, Any]] | None = None
    problems: list[str] = field(default_factory=list)

    @property
    def conformance(self) -> dict[str, Any] | None:
        """The suite's runs as one: modules named by flavour, conditions together."""
        if not self.conformances:
            return None
        merged: dict[str, Any] = {"unexpected": [], "noise": [], "unexpected_conditions": [], "flavours": []}
        for record in self.conformances:
            merged["unexpected"] += _named(record, record.get("unexpected", []))
            merged["noise"] += _named(record, record.get("noise", []))
            merged["unexpected_conditions"] += [c for c in record.get("unexpected_conditions", [])
                                                if c not in merged["unexpected_conditions"]]
            merged["flavours"].append(record.get("flavour") or "accounts")
        return merged

    @property
    def suite_found(self) -> list[str]:
        """The modules that detected the run's variant (unexpected, not only interrupted)."""
        if self.conformance is None:
            return []
        return sorted(set(self.conformance.get("unexpected", [])) - set(self.conformance.get("noise", [])))

    @property
    def probes_failed(self) -> list[str]:
        return [p["probe"] for p in self.probes or [] if p["outcome"] == "failed"]

    @property
    def probes_error(self) -> list[str]:
        return [p["probe"] for p in self.probes or [] if p["outcome"] == "error"]

    @property
    def detected(self) -> bool:
        return bool(self.suite_found or self.probes_failed)


def parse(lines: list[str]) -> list[Run]:
    """The runs of a log: the CONFORMANCE lines of one variant, one per flavour, and the PROBES
    line after them with the same variant are one run; either alone is a run too."""
    runs: list[Run] = []
    for line in lines:
        kind, _, payload = line.strip().partition(" ")
        if kind not in ("CONFORMANCE", "PROBES"):
            continue
        record = json.loads(payload)
        variant = record.get("variant") or None
        flavour = record.get("flavour") or "accounts"
        last = runs[-1] if runs else None
        if kind == "CONFORMANCE":
            if (last is not None and last.variant == variant and last.probes is None and last.conformances
                    and flavour not in last.conformance["flavours"]):
                last.conformances.append(record)
            else:
                runs.append(Run(variant, conformances=[record]))
        elif last is not None and last.variant == variant and last.probes is None and last.conformances:
            last.probes = record["probes"]
        else:
            runs.append(Run(variant, probes=record["probes"]))
    return runs


def verdict(run: Run) -> str:
    if run.variant is None:
        return "clean" if not (run.conformance or {}).get("unexpected") and not run.probes_failed else "not clean"
    masked = variants.VARIANTS[run.variant].masked_by
    if masked:
        return "masked, as expected" if not run.detected else "detected, though masked"
    return "detected" if run.detected else "missed"


def judge(runs: list[Run]) -> dict[str, Any]:
    failures = []
    if not any(r.variant is None for r in runs):
        failures.append("no baseline run")
    for n, r in enumerate(runs, 1):
        name = r.variant or "baseline"
        if r.probes is None:
            failures.append(f"run {n} ({name}): no probes")
        if r.variant is None and r.probes is not None and {p["probe"] for p in r.probes} != set(probes_module.PROBES):
            failures.append(f"run {n} (baseline): not every probe ran")
        if r.probes_error:
            failures.append(f"run {n} ({name}): probes without a result: {', '.join(r.probes_error)}")
        v = verdict(r)
        if v in ("not clean", "missed", "detected, though masked"):
            failures.append(f"run {n} ({name}): {v}")
    observable = [r for r in runs if r.variant and not variants.VARIANTS[r.variant].masked_by]
    with_suite = [r for r in observable if r.conformance is not None]
    baselines = [r for r in runs if r.variant is None]
    return {
        "gate": not failures, "failures": failures, "runs": len(runs), "baselines": len(baselines),
        "baselines_clean": sum(verdict(r) == "clean" for r in baselines),
        "variants": sorted({r.variant for r in runs if r.variant}),
        "observable_runs": len(observable),
        "detected": sum(r.detected for r in observable),
        # Over the runs where the suite ran: what each detector found alone, and together.
        "with_suite": len(with_suite),
        "suite_alone": sum(bool(r.suite_found) for r in with_suite),
        "probes_alone": sum(bool(r.probes_failed) for r in with_suite),
        "together": sum(r.detected for r in with_suite),
    }


def _suite_cell(run: Run) -> str:
    if run.conformance is None:
        return "not run"
    found = run.suite_found
    noise = run.conformance.get("noise", [])
    interrupted = f" (+{len(noise)} interrupted)" if noise else ""
    if run.variant is None:
        unexpected = run.conformance.get("unexpected", [])
        flavours = " and ".join(run.conformance["flavours"])
        return (f"{len(unexpected)} unexpected" if unexpected else "clean") + f" ({flavours})" + interrupted
    flavours = run.conformance["flavours"]
    shown = f" ({' and '.join(flavours)})" if flavours != ["accounts"] else ""
    if not found:
        return "no" + shown + interrupted
    conditions = ", ".join(f"`{c}`" for c in run.conformance.get("unexpected_conditions", []))
    return f"yes{shown}, {len(found)} module{'s' if len(found) > 1 else ''}{interrupted}: {conditions}"


def _probes_cell(run: Run) -> str:
    if run.probes is None:
        return "not run"
    failed = run.probes_failed
    cell = ", ".join(f"**`{p}`**" for p in failed) if failed else ("all passed" if run.variant is None else "no")
    if run.probes_error:
        cell += f"; no result: {', '.join(run.probes_error)}"
    return cell


def markdown(runs: list[Run], name: str) -> str:
    j = judge(runs)
    out = [f"# Security detection report: {name}", "",
           f"Gate: **{'ok' if j['gate'] else 'failed'}**. {j['runs']} runs: {j['baselines']} of the clean baseline "
           f"({j['baselines_clean']} clean), {j['runs'] - j['baselines']} of {len(j['variants'])} variants.", ""]
    if j["failures"]:
        out += [*(f"- {f}" for f in j["failures"]), ""]
    out += [f"Observable variants detected: {j['detected']} of {j['observable_runs']} runs."]
    if j["with_suite"]:
        out += [f"Where the suite ran ({j['with_suite']} runs of observable variants): the suite alone "
                f"{j['suite_alone']}, our probes alone {j['probes_alone']}, together {j['together']}."]
    out += ["", "## Variants", "",
            "| Variant | Layer | Requirement | Suite | Our probes | Verdict |", "|---|---|---|---|---|---|"]
    for r in runs:
        if r.variant is None:
            continue
        v = variants.VARIANTS[r.variant]
        shown = verdict(r)
        shown = shown if shown in ("detected", "masked, as expected") else f"**{shown}**"
        out.append(f"| `{v.id}` | {v.layer} | {v.requirement} | {_suite_cell(r)} | {_probes_cell(r)} | {shown} |")
    masked = sorted({r.variant for r in runs if r.variant and variants.VARIANTS[r.variant].masked_by})
    for m in masked:
        out += ["", f"`{m}` is masked by {variants.VARIANTS[m].masked_by}."]
    out += ["", "## Baselines", "", "| Run | Suite | Our probes | Verdict |", "|---|---|---|---|"]
    for n, r in enumerate(runs, 1):
        if r.variant is None:
            out.append(f"| {n} | {_suite_cell(r)} | {_probes_cell(r)} | {verdict(r)} |")
    out += ["", "## Probes", "", "| Probe | Requirement | Detector of | Failed on |", "|---|---|---|---|"]
    for p in probes_module.PROBES.values():
        failed_on = sorted({r.variant or "baseline" for r in runs if p.id in r.probes_failed})
        out.append(f"| `{p.id}` | {p.requirement} | `{p.gap}` | {', '.join(f'`{f}`' for f in failed_on) or 'none'} |")
    return "\n".join(out) + "\n"
