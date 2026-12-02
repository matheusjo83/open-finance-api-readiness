"""One validation run: walk the target, check every Open Finance exchange, write the results,
the exchanges and the client's PCM reports, and return a summary."""

from __future__ import annotations

import collections
import dataclasses
from dataclasses import dataclass
import json
import uuid
from datetime import datetime, timezone
from typing import Any

from .results import PartWriter, Store
from .rules import RULES, Exchange, check
from .signatures import JWT, Messages, decode
from .spec import Spec, spec_for
from .auth import consent_of
from .telemetry import Parties, PaymentsMemory, client_record
from .walk import TIMEOUT, HttpClient, Walker


def new_run_id() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]


def proxy_run_id(client: HttpClient) -> str | None:
    """The proxy's run id, so results and labels share s3://.../run=<id>/; None without a proxy."""
    try:
        response = client.request("GET", "/_proxy/run", headers={})
    except Exception:
        return None
    if response.status_code != 200 or "json" not in response.headers.get("content-type", ""):
        return None
    return response.json().get("run_id")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def result_record(run_id: str, walk_id: str, seq: int, spec: Spec, ex: Exchange,
                  messages: Messages | None = None, server_org_id: str | None = None) -> dict[str, Any]:
    if ex.status == TIMEOUT and not ex.headers:
        # The client gave up: no response to judge (decision 63).
        op = spec.operation(ex.method, ex.path)
        return {"run_id": run_id, "walk_id": walk_id, "seq": seq, "ts": _now(), "interaction_id": ex.interaction_id,
                "method": ex.method, "path": ex.path, "query": ex.query or None, "api": spec.name,
                "operation": op.id if op else None, "status": ex.status, "verdict": "skip", "rules": [],
                "findings": [], "server_org_id": server_org_id}
    op, findings = check(spec, ex, messages)
    rules = sorted({f.rule for f in findings})
    severities = {f.severity for f in findings}
    return {
        "run_id": run_id, "walk_id": walk_id, "seq": seq, "ts": _now(), "interaction_id": ex.interaction_id,
        "method": ex.method, "path": ex.path, "query": ex.query or None,
        "api": spec.name, "operation": op.id if op else None, "status": ex.status,
        "verdict": "fail" if "error" in severities else "warn" if severities else "pass",
        "rules": rules, "findings": [f.as_dict() for f in findings],
        # The institution the exchange was with (decision 66).
        "server_org_id": server_org_id,
    }


def message(body: bytes | None, content_type: str) -> str | None:
    """A signed body's payload, decoded but not checked (the results say whether it checks), as
    JSON: what the business rules read of a Payments exchange."""
    if not body or content_type.split(";")[0].strip().lower() != JWT:
        return None
    payload = decode(body.decode("ascii", "replace").strip())
    return json.dumps(payload, ensure_ascii=False) if payload is not None else None


def exchange_record(run_id: str, walk_id: str, seq: int, ex: Exchange, operation: str | None,
                    server_org_id: str | None = None) -> dict[str, Any]:
    return {
        "run_id": run_id, "walk_id": walk_id, "seq": seq, "ts": _now(), "interaction_id": ex.interaction_id,
        "method": ex.method, "path": ex.path, "query": ex.query or None, "operation": operation,
        "request_headers": {k: v for k, v in ex.request_headers.items() if k != "authorization"},
        # The consent the call is made for (the token's consent:<id>; a stand-in bearer is it).
        "consent": consent_of(ex.request_headers.get("authorization", "")[7:] or None),
        "request_body": ex.request_body.decode() if ex.request_body else None,
        "status": ex.status, "response_headers": ex.headers,
        "response_body": ex.body.decode("utf-8", errors="replace") if ex.body else None,
        "request_message": message(ex.request_body, ex.request_headers.get("content-type", "")),
        "response_message": message(ex.body, ex.content_type),
        "server_org_id": server_org_id,
    }


class RunMismatch(RuntimeError):
    """An institution's proxy writes its labels to another run than the walk's."""


@dataclass
class Target:
    """One institution's walk (decision 66): its walker (the Open Finance APIs, through its
    gateway) and its defect proxy (`internal`: the run id, GET /mock/seed, the flush)."""

    walker: Walker
    internal: HttpClient
    name: str | None = None


def _walk(target: Target, specs: list[Spec], store: Store, run_id: str, parties: Parties) -> dict[str, Any]:
    walker = target.walker
    # The receiver, reported as the clientOrgId: the run's own on the stand-in path (sent on
    # every call), the organisation of the walk's certificate through the gateway.
    parties = dataclasses.replace(parties, client_org_id=walker.auth.receiver(run_id))
    walk_id = uuid.uuid4().hex[:8]
    results = PartWriter(store, f"contract/run={run_id}/", walk_id)
    exchanges = PartWriter(store, f"exchanges/run={run_id}/", walk_id)
    reports = PartWriter(store, f"pcm/client/run={run_id}/", walk_id)
    verdicts, by_rule = collections.Counter(), collections.Counter()
    memory = PaymentsMemory()
    seq = 0
    for ex in walker.walk():
        spec = spec_for(specs, ex.path)
        if spec is None:
            continue
        # The server is the transmitter's organisation, as the seed lists it (the proxy's too).
        organisation = walker.organisation
        if organisation and parties.server_org_id != organisation:
            parties = dataclasses.replace(parties, server_org_id=organisation)
        seq += 1
        record = result_record(run_id, walk_id, seq, spec, ex, walker.messages, organisation)
        results.add(record)
        exchanges.add(exchange_record(run_id, walk_id, seq, ex, record["operation"], organisation))
        telemetry = client_record(run_id, walk_id, spec, ex, parties, memory)
        if telemetry is not None:
            reports.add(telemetry)
        verdicts[record["verdict"]] += 1
        by_rule.update(record["rules"])
    results.flush()
    exchanges.flush()
    reports.flush()
    return {"institution": target.name, "walk_id": walk_id, "server_org_id": walker.organisation,
            "exchanges": results.written, "pcm_reports": reports.written, "verdicts": verdicts, "by_rule": by_rule}


def run_institutions(targets: list[Target], specs: list[Spec], store: Store, run_id: str | None = None,
                     parties: Parties = Parties()) -> dict[str, Any]:
    """One run, a walk per institution (decision 66). The run id is the first proxy's (or the one
    given, or a new one); every other proxy must write its labels to the same run."""
    run_id = proxy_run_id(targets[0].internal) or run_id or new_run_id()
    for target in targets[1:]:
        theirs = proxy_run_id(target.internal)
        if theirs is not None and theirs != run_id:
            raise RunMismatch(f"{target.name}: its proxy writes to run {theirs}, the walk to {run_id}")
    walks = [_walk(target, specs, store, run_id, parties) for target in targets]
    verdicts = sum((w["verdicts"] for w in walks), collections.Counter())
    by_rule = sum((w["by_rule"] for w in walks), collections.Counter())
    return {
        "run_id": run_id, "walk_id": walks[0]["walk_id"], "exchanges": sum(w["exchanges"] for w in walks),
        "results": f"contract/run={run_id}/", "exchange_log": f"exchanges/run={run_id}/",
        "pcm_reports": sum(w["pcm_reports"] for w in walks), "telemetry": f"pcm/client/run={run_id}/",
        "verdicts": dict(sorted(verdicts.items())),
        "by_rule": {rule: by_rule[rule] for rule in RULES if by_rule[rule]},
        "walks": [{k: w[k] for k in ("institution", "walk_id", "server_org_id", "exchanges", "pcm_reports")}
                  | {"verdicts": dict(sorted(w["verdicts"].items()))} for w in walks],
    }


def run(client: HttpClient, specs: list[Spec], store: Store, run_id: str | None = None,
        walker: Walker | None = None, parties: Parties = Parties()) -> dict[str, Any]:
    """One institution: `client` is its proxy (and its APIs, on the stand-in path)."""
    return run_institutions([Target(walker or Walker(client), client)], specs, store, run_id, parties)
