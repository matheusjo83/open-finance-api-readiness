"""python -m security_tools render <dir>: the PKI (made once, kept while it has what this
version needs), the realm, Keycloak's provider jar and the suite's plan configuration, for the
in-cluster names of infra/k8s/security.yaml.
python -m security_tools render <dir> --variant <id>: the same with one defect (variants.py).
python -m security_tools run <plan> <config> <export-dir>: the conformance suite's
run-test-plan.py over one plan, timed, labelled with $VARIANT (in the image,
infra/k8s/conformance-run.yaml).
python -m security_tools variants | gaps: the variants' ids; those of the suite's gaps, each with
`:probes` (our probes alone, probes.py).
python -m security_tools gaps --flavour accounts: only the gaps of that flavour (CI's).
python -m security_tools flavours <id>: the plan's flavours a variant (or `baseline`) runs.
python -m security_tools report <log> <out.md> [--name <name>]: the detection report of the runs
in <log> (report.py); exits 1 when its gate fails.
python -m security_tools probes: our own detectors (probes.py) against the deployed servers,
labelled with $VARIANT (infra/k8s/probes-run.yaml)."""

import argparse
import json
import os
import secrets
import subprocess
import sys
import time
from pathlib import Path

from . import directory, evidence, institutions, k8s, pki, probes, providers, realm, report, results, suite, variants

ISSUER = f"https://keycloak.{pki.NAMESPACE}.svc/realms/{realm.REALM}"
SUITE_BASE = f"https://conformance.{pki.NAMESPACE}.svc"
# The transmitter's mTLS gateway (infra/security/gateway.conf).
RESOURCE_BASE = f"https://gateway.{pki.NAMESPACE}.svc"
# A synthetic CPF with valid check digits: the test users' and the consents the suite creates.
# Not one of the transmitter's seeded customers, so the accounts list is empty (the suite only
# needs a 200).
CPF = "76109277673"


def render(out: Path, variant: str | None = None) -> None:
    """`variant`: a defect of variants.VARIANTS (the clean realm and transmitter without one)."""
    tls = out / "pki"
    manifest_file = tls / "manifest.json"
    manifest = json.loads(manifest_file.read_text()) if manifest_file.exists() else None
    if manifest is None or not pki.current(manifest):
        manifest = pki.build(tls)
    patched, transmitter_defects = variants.apply(realm.build(manifest, SUITE_BASE, CPF), variant)
    (out / "realm.json").write_text(json.dumps(patched, indent=1))
    # The other institutions' realms (decision 65): the variants are the first's only.
    every = institutions.load()
    for old in out.glob("realm-*.json"):
        old.unlink()
    for institution in every[1:]:
        (out / f"realm-{institution.slug}.json").write_text(
            json.dumps(realm.build(manifest, SUITE_BASE, CPF, institution=institution), indent=1))
    directory.build(out / "directory", manifest, every)
    # What make auth-deploy sets as the transmitter's TRANSMITTER_DEFECTS, and the run's label.
    (out / "transmitter-defects").write_text(transmitter_defects)
    (out / "variant").write_text(variant or "")
    # Kept like the PKI: Keycloak's bootstrap admin (the walk creates its customers' users with
    # it) and the password of those users. Local secrets, never committed.
    for name in ("keycloak-admin-password", "walker-user-password"):
        if not (out / name).exists():
            (out / name).write_text(secrets.token_urlsafe(24))
    providers.build(out)
    for flavour in suite.FLAVOURS:
        name = "plan.json" if flavour == "accounts" else f"plan-{flavour}.json"
        (out / name).write_text(json.dumps(
            suite.build(manifest, tls, issuer=ISSUER, suite_base=SUITE_BASE, resource_base=RESOURCE_BASE, cpf=CPF,
                        flavour=flavour), indent=1))
    (out / "plan-name.txt").write_text(suite.plan_name() + "\n")
    print(f"rendered {out}: realms {', '.join(i.realm for i in every)}, clients {', '.join(manifest['clients'])}, "
          f"{len(every)} institutions in the Directory")


def run(plan: str, config: Path, export: Path, variant: str | None = None, flavour: str = "accounts") -> int:
    """Runs the plan, then writes and prints every module's outcome. The clean baseline (no
    `variant`) exits 0 when the plan ran and no module did other than suite.KNOWN expects (the
    runner's own exit code is ignored: it fails on any failure, expected or not). A variant's run
    is labelled with it and exits 0 when the plan ran: its `unexpected` modules are what detected
    it (none: a gap of the suite, not a failure of the run)."""
    export.mkdir(parents=True, exist_ok=True)
    scripts = Path(os.environ.get("OIDF_SCRIPTS", "/app/oidf"))
    start = time.monotonic()
    uploader = evidence.Uploader(os.environ["CONFORMANCE_SERVER"])
    uploader.start()
    runner = subprocess.Popen([sys.executable, str(scripts / "run-test-plan.py"), "--export-dir", str(export),
                               "--verbose", plan, str(config)], cwd=scripts, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True)
    output = []
    for line in runner.stdout:
        print(line, end="")
        output.append(line)
    code = runner.wait()
    uploader.stop()
    seconds = round(time.monotonic() - start, 1)
    plan_id = results.plan_id("".join(output))
    records = results.collect(os.environ["CONFORMANCE_SERVER"], plan_id) if plan_id else []
    records = results.judge(records, suite.known(flavour))
    label = {**variants.label(variant), "flavour": flavour}
    (export / "results.json").write_text(json.dumps({"label": label, "modules": records, "evidence": uploader.uploads},
                                                    indent=1))
    for r in records:
        print("MODULE " + json.dumps({"module": r["module"], "outcome": r["outcome"], "status": r["status"],
                                      "result": r["result"],
                                      "failures": sorted({f["condition"] for f in r["failures"]}),
                                      "warnings": sorted({w["condition"] for w in r["warnings"]})}))
    summary = results.summary(records, suite.known(flavour))
    print("CONFORMANCE " + json.dumps({"plan": plan, "plan_id": plan_id, "runner_exit": code, **label,
                                       "detected": bool(set(summary["unexpected"]) - set(summary["noise"]))
                                                   if variant else None,
                                       "seconds": seconds, **summary,
                                       "evidence_uploaded": sorted(u["module"] for u in uploader.uploads)}))
    if variant:
        return 0 if records else 1
    # The baseline gate: every module ran, and none did other than KNOWN says.
    return 0 if records and not summary["unexpected"] else 1


def main() -> None:
    parser = argparse.ArgumentParser(prog="security_tools")
    sub = parser.add_subparsers(dest="command", required=True)
    institutions_parser = sub.add_parser("institutions", help="the other institutions' and the Directory's objects")
    institutions_parser.add_argument("out", type=Path)
    institutions_parser.add_argument("--which", choices=["ci", "all"], default="ci")
    institutions_parser.add_argument("--transmitter-image-id", default="unset")
    institutions_parser.add_argument("--proxy-image-id", default="unset")
    render_parser = sub.add_parser("render")
    render_parser.add_argument("out", type=Path)
    render_parser.add_argument("--variant", choices=sorted(variants.VARIANTS), default=None)
    sub.add_parser("variants")
    sub.add_parser("probes")
    gaps_parser = sub.add_parser("gaps")
    gaps_parser.add_argument("--flavour", choices=suite.FLAVOURS, default=None)
    flavours_parser = sub.add_parser("flavours")
    flavours_parser.add_argument("id")
    report_parser = sub.add_parser("report")
    report_parser.add_argument("log", type=Path)
    report_parser.add_argument("out", type=Path)
    report_parser.add_argument("--name", default=None)
    run_parser = sub.add_parser("run")
    run_parser.add_argument("plan")
    run_parser.add_argument("config", type=Path)
    run_parser.add_argument("export", type=Path)
    args = parser.parse_args()
    if args.command == "institutions":
        deployed = k8s.render(args.out, args.which, {"transmitter": args.transmitter_image_id, "proxy": args.proxy_image_id})
        print(f"rendered {args.out / 'k8s'}: institutions {', '.join(i.slug for i in deployed)} and the Directory")
        return
    if args.command == "render":
        render(args.out, args.variant)
    elif args.command == "variants":
        print(" ".join(variants.VARIANTS))
    elif args.command == "report":
        runs = report.parse(args.log.read_text().splitlines())
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(report.markdown(runs, args.name or args.log.stem))
        print(args.out.read_text(), end="")
        judged = report.judge(runs)
        print("SECURITY-REPORT " + json.dumps(judged))
        sys.exit(0 if judged["gate"] else 1)
    elif args.command == "flavours":
        print(" ".join(suite.FLAVOURS if args.id == "baseline" else variants.VARIANTS[args.id].flavours))
    elif args.command == "gaps":
        print(" ".join(f"{p.gap}:probes" for p in probes.PROBES.values()
                       if args.flavour is None or args.flavour in variants.VARIANTS[p.gap].flavours))
    elif args.command == "probes":
        sys.exit(probes.main(os.environ.get("VARIANT") or None))
    elif args.command == "run":
        sys.exit(run(args.plan, args.config, args.export, os.environ.get("VARIANT") or None,
                     os.environ.get("FLAVOUR") or "accounts"))


if __name__ == "__main__":
    main()
