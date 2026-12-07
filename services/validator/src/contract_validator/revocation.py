"""The revocation scenario (backlog item 25, decision 73, docs/revocation.md): how long each
protected endpoint takes to stop serving a consent once its revocation is confirmed.

1. Setup. Two consents of the seed's first customer are created and authorised by the walk's
   flows: the target, revoked below, and a control, never revoked. An account is chosen whose
   every endpoint serves data, and each endpoint is read once with each consent: the baseline,
   the data the consent gives before the revocation (its evidence: ids, or the fields present).
2. T0. The target is revoked by the normal flow (DELETE /consents/{id}, client credentials).
   T0 is the monotonic instant the executor has the 204 in hand: the confirmation the flow
   provides. The consent is then read (GET /consents/{id}): REJECTED, CUSTOMER_MANUALLY_REVOKED,
   or the scenario is inconclusive.
3. Observation. From T0, one thread per endpoint (6) calls the target every `interval`
   seconds until `deadline + window`, and one more calls the control on the balances every
   `max_gap / 2` (the witness: the transmitter's monthly limits, IN BCB 615, allow a consent 8
   calls of the list, the detail or the transactions, 420 of the balances). The tokens are
   fetched before T0, valid for all of it (never refreshed while observing); each call has its
   own `timeout`. A slow endpoint delays only its own next call.
4. Verdict (`evaluate`, pure: the tests give it timelines).

Each answer to the target is classified from the endpoint's contract and the body:
- `data`: a 2XX whose evidence meets the baseline's: the consent's data still served;
- `refused`: a 401 or 403 the operation declares, valid against the spec, with an error code;
  it is a `blocked` (by the revocation) when the token was valid when sent and the control
  consent got data (the witness) within `max_gap` of it: the gateway, the authorisation server
  and the transmitter's checks worked, only the consent was refused;
- anything else is `unknown`: a 2XX without the evidence, an invalid or uncoded refusal, an
  expired token, a 5XX, a 429 or 423, a timeout (408), a network error.

Times are relative to T0. A data answer proves access was open at some instant after its
request left (`sent`); a block proves it was closed before its answer came (`received`). So
per endpoint: data sent at or after the deadline, or after a block was confirmed, is a fail;
a block confirmed (received) by the deadline, with nothing but blocks after it up to the end
of the window and no gap longer than `max_gap` between conclusive answers, is a pass;
everything else is inconclusive (no block confirmed; the first block received after the
deadline with the last data sent before it, so the transition may lie either side; gaps). The
scenario fails if an endpoint fails, else is inconclusive if one is, else passes.

The block time reported is observed, not exact: the transition lies between the last data
sent and the first block received, a window about one `interval` (plus the call's latency)
wide.
"""

from __future__ import annotations

import json
import math
import os
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlencode

import httpx2

from .results import Store
from .rules import ERROR, check
from .spec import Spec, spec_for
from .walk import ACCOUNTS, CONSENTS, Walker

T0_EVENT = "DELETE /consents/{consentId} answered 204, as the executor received it (monotonic clock)"
PASS, FAIL, INCONCLUSIVE = "pass", "fail", "inconclusive"
DATA, REFUSED, BLOCKED, UNKNOWN = "data", "refused", "blocked", "unknown"
TARGET, CONTROL = "target", "control"
# The control consent's endpoint: the witness of the refusals (the highest monthly limit).
WITNESS = "accounts.balances"


@dataclass(frozen=True)
class Settings:
    """The scenario's parameters, chosen for the lab: Resolução Conjunta nº 1/2020, art. 15,
    § 3º, II, asks a data consent's revocation to be "de forma imediata", with no number; the
    deadline is the lab's tolerance for it (docs/revocation.md)."""

    deadline: float = 5.0  # seconds from T0 by which every endpoint must refuse the consent
    interval: float = 0.25  # seconds between two calls of one endpoint
    timeout: float = 2.0  # seconds one call may take (then a 408, unknown)
    window: float = 5.0  # seconds observed after the deadline, for a reopening
    # The longest gap between conclusive answers still taken as observed: a reopening shorter than
    # it can go unseen. 2 s holds on CI's four-vCPU runner, where a call took up to 1.25 s.
    max_gap: float = 2.0
    token_margin: float = 30.0  # seconds the tokens must outlive the observation by

    @property
    def end(self) -> float:
        return self.deadline + self.window

    @classmethod
    def from_env(cls, env) -> Settings:
        names = {"deadline": "REVOCATION_DEADLINE", "interval": "REVOCATION_INTERVAL",
                 "timeout": "REVOCATION_TIMEOUT", "window": "REVOCATION_WINDOW", "max_gap": "REVOCATION_MAX_GAP"}
        values = {k: float(env[v]) for k, v in names.items() if env.get(v)}
        if "interval" in values and "max_gap" not in values:
            values["max_gap"] = max(cls.max_gap, 2 * values["interval"])
        return cls(**values).checked()

    def checked(self) -> Settings:
        for name in ("deadline", "interval", "timeout", "window", "max_gap"):
            if not getattr(self, name) > 0:
                raise ValueError(f"revocation scenario: {name} must be positive")
        if self.interval >= self.deadline:
            raise ValueError("revocation scenario: the interval must be shorter than the deadline")
        if self.max_gap < self.interval:
            raise ValueError("revocation scenario: max_gap must be at least one interval")
        return self


@dataclass(frozen=True)
class Endpoint:
    route: str
    path: str  # under ACCOUNTS, {account} for the account's id
    query: str = ""
    # The evidence of a body: what the consent's data looks like (ids, or the fields served).
    evidence: Callable[[Any], frozenset[str]] = lambda body: frozenset()

    def url(self, account: str) -> str:
        return f"{ACCOUNTS}{self.path.format(account=account)}" + (f"?{self.query}" if self.query else "")


def _ids(name: str) -> Callable[[Any], frozenset[str]]:
    def evidence(body: Any) -> frozenset[str]:
        data = body.get("data") if isinstance(body, dict) else None
        if not isinstance(data, list):
            return frozenset()
        return frozenset(str(d[name]) for d in data if isinstance(d, dict) and d.get(name))
    return evidence


def _fields(body: Any) -> frozenset[str]:
    data = body.get("data") if isinstance(body, dict) else None
    return frozenset(k for k, v in data.items() if v not in (None, "", {}, [])) if isinstance(data, dict) else frozenset()


def endpoints(today) -> list[Endpoint]:
    """The Accounts operations a consent with the accounts permissions reaches (Accounts 2.4.2):
    the same consent and token for all."""
    year = urlencode({"fromBookingDate": (today - timedelta(days=365)).isoformat(), "toBookingDate": today.isoformat()})
    week = urlencode({"fromBookingDate": (today - timedelta(days=6)).isoformat(), "toBookingDate": today.isoformat()})
    return [
        Endpoint("accounts.list", "/accounts", evidence=_ids("accountId")),
        Endpoint("accounts.detail", "/accounts/{account}", evidence=_fields),
        Endpoint("accounts.balances", "/accounts/{account}/balances", evidence=_fields),
        Endpoint("accounts.overdraft-limits", "/accounts/{account}/overdraft-limits", evidence=_fields),
        Endpoint("accounts.transactions", "/accounts/{account}/transactions", year, _ids("transactionId")),
        Endpoint("accounts.transactions-current", "/accounts/{account}/transactions-current", week, _ids("transactionId")),
    ]


@dataclass
class Attempt:
    """One call during the observation. Times in seconds from T0; no token, no body."""

    route: str
    consent: str  # TARGET or CONTROL
    seq: int
    sent: float
    received: float
    status: int | None  # None: no answer (a network error)
    outcome: str  # DATA, REFUSED or UNKNOWN (BLOCKED is decided by evaluate)
    detail: str = ""
    interaction_id: str | None = None


def classify(spec: Spec | None, ex, document: Any, baseline: frozenset[str], evidence, token_valid: bool) -> tuple[str, str]:
    """An answer of the observation as DATA, REFUSED or UNKNOWN, with a short reason."""
    if not token_valid:
        return UNKNOWN, "the token had expired when the call was sent"
    if ex.status == 408 and not ex.headers:
        return UNKNOWN, "client timeout"
    if 200 <= ex.status < 300:
        found = evidence(document) & baseline
        if found:
            return DATA, f"{len(found)} item(s) of the baseline's evidence served"
        return UNKNOWN, "2XX without the baseline's evidence"
    if ex.status in (401, 403):
        if spec is None:
            return UNKNOWN, "no spec for the path"
        _, findings = check(spec, ex)
        errors = sorted({f.rule for f in findings if f.severity == ERROR})
        if errors:
            return UNKNOWN, f"{ex.status} breaking the contract ({', '.join(errors)})"
        codes = [e.get("code") for e in (document or {}).get("errors", []) if isinstance(e, dict)] \
            if isinstance(document, dict) else []
        if not codes:
            return UNKNOWN, f"{ex.status} without an error code"
        return REFUSED, f"{ex.status} {','.join(str(c) for c in codes)}"
    return UNKNOWN, f"status {ex.status}"


# --- the verdict -------------------------------------------------------------------------------

@dataclass
class EndpointResult:
    route: str
    verdict: str
    reasons: list[str] = field(default_factory=list)
    last_data: dict | None = None  # the last target answer that served data
    first_block: dict | None = None  # the first target answer that confirmed the block
    observed_block_seconds: float | None = None  # first_block's `received`: observed, not exact
    resolution_seconds: float | None = None  # first_block.received - the last data sent before it (or 0)
    counts: dict[str, int] = field(default_factory=dict)


def _brief(a: Attempt) -> dict:
    return {"seq": a.seq, "sent": round(a.sent, 3), "received": round(a.received, 3), "status": a.status,
            "outcome": a.outcome, "detail": a.detail}


def confirm_blocks(target: list[Attempt], control: list[Attempt], max_gap: float) -> list[Attempt]:
    """A target's refusal is a block when the control got data (the witness) within `max_gap`
    of it; otherwise it stays unknown. Returns the target's attempts, decided."""
    control = [a for a in control if a.consent == CONTROL and a.outcome == DATA]
    out = []
    for a in sorted((a for a in target if a.consent == TARGET), key=lambda a: a.sent):
        if a.outcome == REFUSED:
            witness = any(abs(c.sent - a.sent) <= max_gap for c in control)
            a = Attempt(**{**asdict(a), "outcome": BLOCKED if witness else UNKNOWN,
                           "detail": a.detail if witness else a.detail + "; the control consent got no data near it"})
        out.append(a)
    return out


def evaluate_endpoint(route: str, attempts: list[Attempt], s: Settings) -> EndpointResult:
    target = confirm_blocks([a for a in attempts if a.route == route], [a for a in attempts if a.consent == CONTROL],
                            s.max_gap)
    counts: dict[str, int] = {}
    for a in target:
        counts[a.outcome] = counts.get(a.outcome, 0) + 1
    data = [a for a in target if a.outcome == DATA]
    blocks = [a for a in target if a.outcome == BLOCKED]
    first_block = min(blocks, key=lambda a: a.received) if blocks else None
    last_data = max(data, key=lambda a: a.sent) if data else None
    result = EndpointResult(route, PASS, counts=counts, last_data=_brief(last_data) if last_data else None,
                            first_block=_brief(first_block) if first_block else None)
    if first_block is not None:
        # The transition lies between the last data sent before the block and the block received.
        before = [a.sent for a in data if a.sent < first_block.received]
        result.observed_block_seconds = round(first_block.received, 3)
        result.resolution_seconds = round(first_block.received - max(before, default=0.0), 3)

    late = [a for a in data if a.sent >= s.deadline]
    if late:
        result.verdict = FAIL
        result.reasons.append(f"data served to a call sent {late[0].sent:.3f} s after T0, at or past the "
                              f"{s.deadline:g} s deadline (#{late[0].seq}, status {late[0].status})")
    if first_block is not None:
        reopened = [a for a in data if a.sent > first_block.received]
        if reopened:
            result.verdict = FAIL
            result.reasons.append(f"access reopened: data served to a call sent {reopened[0].sent:.3f} s after T0, "
                                  f"after the block confirmed at {first_block.received:.3f} s (#{reopened[0].seq})")
    if result.verdict == FAIL:
        return result

    if first_block is None:
        result.verdict = INCONCLUSIVE
        unknown = [a for a in target if a.outcome == UNKNOWN]
        last = f"; last data sent at {last_data.sent:.3f} s" if last_data else ""
        result.reasons.append(f"no block confirmed in {len(target)} call(s){last}"
                              + (f"; {len(unknown)} unknown, e.g. {unknown[0].detail}" if unknown else ""))
        return result
    if first_block.received > s.deadline:
        result.verdict = INCONCLUSIVE
        before = f"the last data was sent at {last_data.sent:.3f} s" if last_data else "no answer before it was conclusive"
        result.reasons.append(f"the first block was confirmed at {first_block.received:.3f} s, after the "
                              f"{s.deadline:g} s deadline, and {before}: the transition may lie on either side")
        return result
    # From the block to the end of the window: conclusive answers no further apart than max_gap.
    after = [a for a in target if a.outcome in (DATA, BLOCKED) and a.sent >= first_block.sent]
    marks = [first_block.received] + [a.sent for a in after if a is not first_block] + [s.end]
    gaps = [(x, y) for x, y in zip(marks, marks[1:]) if y - x > s.max_gap]
    if gaps:
        result.verdict = INCONCLUSIVE
        x, y = max(gaps, key=lambda g: g[1] - g[0])
        result.reasons.append(f"observation gap of {y - x:.3f} s ({x:.3f}-{y:.3f} s after T0), longer than "
                              f"max_gap {s.max_gap:g} s: a reopening could hide in it")
    return result


def evaluate(routes: list[str], attempts: list[Attempt], s: Settings) -> dict:
    results = [evaluate_endpoint(r, attempts, s) for r in routes]
    verdicts = {r.verdict for r in results}
    verdict = FAIL if FAIL in verdicts else INCONCLUSIVE if INCONCLUSIVE in verdicts else PASS
    confirmed = [r.observed_block_seconds for r in results if r.observed_block_seconds is not None]
    return {"verdict": verdict, "endpoints": [asdict(r) for r in results],
            "worst_observed_block_seconds": max(confirmed) if confirmed else None}


# --- the run -----------------------------------------------------------------------------------

class SetupError(RuntimeError):
    """The scenario could not reach T0 as designed: an inconclusive run, with its reason."""


@dataclass
class Observation:
    route: str
    consent: str
    url: str
    token: str
    token_expires: float | None  # monotonic instant; None: never
    baseline: frozenset[str]
    evidence: Callable[[Any], frozenset[str]]
    period: float = 0.0  # seconds between calls


class Scenario:
    def __init__(self, walker: Walker, specs: list[Spec], settings: Settings = Settings(),
                 clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep) -> None:
        self.walker, self.specs, self.s = walker, specs, settings
        self.clock, self.sleep = clock, sleep
        self.attempts: list[Attempt] = []
        self.lock = threading.Lock()
        self.calls = 0

    # setup

    def consent(self, cpf: str) -> str:
        consent = None
        for ex, consent in self.walker.authorised_consent(cpf):
            self.calls += 1
            if consent is None:
                raise SetupError(f"consent creation answered {ex.status}")
        if consent is None:
            raise SetupError("no consent created")
        return consent

    def token(self, consent: str, cpf: str) -> tuple[str, float | None]:
        need = self.s.end + self.s.timeout + self.s.token_margin
        token = self.walker.auth.consent_token(consent, cpf, min_seconds=need)
        left = self.walker.auth.seconds_left(consent)
        if left is not None and left < need:
            raise SetupError(f"the consent's token lives {left:.0f} s, the observation needs {need:.0f} s: "
                             "shorten the deadline or the window")
        return token, None if left is None else self.clock() + left

    def read(self, url: str, token: str) -> tuple[Any, Any]:
        ex, document = self.walker.call("GET", url, token)
        self.calls += 1
        return ex, document

    def baseline(self, cpf: str, consents: dict[str, str], tokens: dict[str, str]) -> tuple[str, list[Observation]]:
        """The account and, per endpoint and consent, the evidence served before the revocation."""
        ex, listing = self.read(f"{ACCOUNTS}/accounts", tokens[TARGET])
        accounts = [d.get("accountId") for d in (listing or {}).get("data", []) if isinstance(d, dict)] \
            if ex.status == 200 and isinstance(listing, dict) else []
        if not accounts:
            raise SetupError(f"the accounts list answered {ex.status} with no account before the revocation")
        problems = []
        for account in accounts:
            observations, missing = [], []
            for endpoint in endpoints(self.walker.today()):
                for role in (TARGET, CONTROL) if endpoint.route == WITNESS else (TARGET,):
                    url = endpoint.url(account)
                    ex, document = self.read(url, tokens[role])
                    found = endpoint.evidence(document) if ex.status == 200 else frozenset()
                    if not found:
                        missing.append(f"{endpoint.route} ({role}: {ex.status})")
                        break
                    period = self.s.interval if role == TARGET else max(self.s.interval, self.s.max_gap / 2)
                    observations.append(Observation(endpoint.route, role, url, tokens[role], None, found,
                                                    endpoint.evidence, period))
                if missing:
                    break
            if not missing:
                return account, observations
            problems.append(missing[0])
        raise SetupError("no account serves every endpoint before the revocation: " + "; ".join(problems[:3]))

    def revoke(self, consent: str) -> float:
        """DELETE: T0 is when the 204 is in hand."""
        ex, _ = self.walker.call("DELETE", f"{CONSENTS}/consents/{consent}", self.walker.auth.client_token())
        t0 = self.clock()
        self.calls += 1
        if ex.status != 204:
            raise SetupError(f"the revocation answered {ex.status}, not 204")
        return t0

    def confirmed(self, consent: str) -> dict:
        ex, document = self.walker.call("GET", f"{CONSENTS}/consents/{consent}", self.walker.auth.client_token())
        self.calls += 1
        data = document.get("data") if isinstance(document, dict) else None
        status = data.get("status") if isinstance(data, dict) else None
        reason = ((data or {}).get("rejection") or {}).get("reason", {}).get("code") if isinstance(data, dict) else None
        return {"http_status": ex.status, "status": status, "rejection_code": reason,
                "ok": ex.status == 200 and status == "REJECTED" and reason == "CUSTOMER_MANUALLY_REVOKED"}

    # observation

    def observe(self, obs: Observation, box: dict[str, float], start: threading.Event) -> None:
        spec = spec_for(self.specs, obs.url.split("?")[0])
        start.wait()
        if "t0" not in box:  # the revocation failed: nothing to observe
            return
        t0 = box["t0"]
        k, seq = 0, 0
        while True:
            slot = t0 + k * obs.period
            if slot - t0 > self.s.end:
                return
            wait = slot - self.clock()
            if wait > 0:
                self.sleep(wait)
            seq += 1
            sent = self.clock()
            token_valid = obs.token_expires is None or sent + self.s.timeout < obs.token_expires
            try:
                ex, document = self.walker.call("GET", obs.url, obs.token)
            except httpx2.HTTPError as exc:
                received = self.clock()
                attempt = Attempt(obs.route, obs.consent, seq, sent - t0, received - t0, None, UNKNOWN,
                                  f"network error: {type(exc).__name__}")
            else:
                received = self.clock()
                outcome, detail = classify(spec, ex, document, obs.baseline, obs.evidence, token_valid)
                attempt = Attempt(obs.route, obs.consent, seq, sent - t0, received - t0, ex.status, outcome, detail,
                                  ex.interaction_id)
            with self.lock:
                self.attempts.append(attempt)
            # The next slot after this answer: a slow call skips the slots it overran.
            k = max(k + 1, math.floor((received - t0) / obs.period) + 1)

    def run(self, cpf: str) -> dict:
        report: dict[str, Any] = {"settings": asdict(self.s), "t0_event": T0_EVENT}
        try:
            consents = {TARGET: self.consent(cpf), CONTROL: self.consent(cpf)}
            tokens, expires = {}, {}
            for role, consent in consents.items():
                tokens[role], expires[role] = self.token(consent, cpf)
            account, observations = self.baseline(cpf, consents, tokens)
            for obs in observations:
                obs.token_expires = expires[obs.consent]
            report.update({"consent": consents[TARGET], "control_consent": consents[CONTROL],
                           "endpoints_observed": sorted({o.route for o in observations})})
            start = threading.Event()
            box: dict[str, float] = {}
            # Started before the revocation, waiting: each makes its first call as soon as T0 is set.
            threads = [threading.Thread(target=self.observe, args=(o, box, start), daemon=True) for o in observations]
            for t in threads:
                t.start()
            try:
                box["t0"] = self.revoke(consents[TARGET])
                report["t0_utc"] = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
            finally:
                start.set()
            report["revocation_read"] = self.confirmed(consents[TARGET])
            for t in threads:
                t.join(self.s.end + self.s.timeout + 30)
        except SetupError as exc:
            report.update({"verdict": INCONCLUSIVE, "reasons": [f"setup: {exc}"], "endpoints": [],
                           "worst_observed_block_seconds": None, "calls": self.calls})
            return report
        routes = [e.route for e in endpoints(self.walker.today())]
        report.update(evaluate(routes, self.attempts, self.s))
        reasons = [f"{e['route']}: {r}" for e in report["endpoints"] for r in e["reasons"]]
        if not report["revocation_read"]["ok"]:
            read = report["revocation_read"]
            reasons.insert(0, f"the consent read after T0 is {read['status']} ({read['rejection_code']}, "
                              f"HTTP {read['http_status']}), not REJECTED by CUSTOMER_MANUALLY_REVOKED: "
                              "the refusals cannot be put down to the revocation")
            if report["verdict"] == PASS:
                report["verdict"] = INCONCLUSIVE
        report["reasons"] = reasons
        report["calls"] = self.calls + len(self.attempts)
        report["observation_calls"] = len(self.attempts)
        return report


def write(store: Store, run_id: str, report: dict, attempts: list[Attempt]) -> str:
    """s3://<bucket>/revocation/run=<run_id>/: the report and every observation call (no token,
    no body)."""
    prefix = f"revocation/run={run_id}/"
    store.put(prefix + "report.json", json.dumps({"run_id": run_id, **report}).encode())
    lines = "".join(json.dumps({"run_id": run_id, **asdict(a)}) + "\n"
                    for a in sorted(attempts, key=lambda a: (a.route, a.consent, a.seq)))
    store.put(prefix + "attempts.jsonl", lines.encode())
    return prefix


def summary(report: dict) -> dict:
    """The one line make and the DAG print: the verdict, per endpoint, and why."""
    return {"verdict": report["verdict"], "worst_observed_block_seconds": report.get("worst_observed_block_seconds"),
            "deadline": report["settings"]["deadline"], "interval": report["settings"]["interval"],
            "endpoints": {e["route"]: [e["verdict"], e["observed_block_seconds"], e["resolution_seconds"]]
                          for e in report.get("endpoints", [])},
            "reasons": report.get("reasons", []), "calls": report.get("calls")}


EXIT = {PASS: 0, FAIL: 1, INCONCLUSIVE: 2}


def main() -> int:
    """python -m contract_validator.revocation: the first institution (TARGET, ISSUER,
    INTERNAL), as make revocation's Job runs it. Exit 0 pass, 1 fail, 2 inconclusive."""
    from pathlib import Path

    from .auth import Keycloak
    from .results import S3Store
    from .spec import load_specs
    from .validate import new_run_id, proxy_run_id

    env = os.environ
    settings = Settings.from_env(env)
    specs = load_specs(Path(env.get("SPECS_DIR", "/app/specs")))
    store = S3Store(bucket=env.get("RESULTS_BUCKET", "lakehouse"), endpoint=env["S3_ENDPOINT"],
                    access_key=env["S3_ACCESS_KEY_ID"], secret_key=env["S3_SECRET_ACCESS_KEY"],
                    region=env.get("AWS_REGION", "us-east-1"))
    with httpx2.Client(base_url=env.get("INTERNAL", "http://proxy.ofb.svc"), timeout=15.0) as internal:
        if env.get("AUTH") == "keycloak":
            auth = Keycloak(issuer=env["ISSUER"], client_id=env["CLIENT_ID"], directory=Path(env.get("SECURITY_DIR", "/security")))
            client = httpx2.Client(base_url=env["TARGET"], verify=auth.context(), timeout=settings.timeout)
        else:
            auth, client = None, httpx2.Client(base_url=env.get("INTERNAL", "http://proxy.ofb.svc"), timeout=settings.timeout)
        run_id = env.get("RUN_ID") or proxy_run_id(internal) or new_run_id()
        walker = Walker(client, auth=auth, internal=internal)
        if auth is not None:
            auth.receiver(run_id)
        else:
            walker.auth.receiver(run_id)
        seed = walker.seed()
        walker.auth.prepare(seed)
        scenario = Scenario(walker, specs, settings)
        report = scenario.run(seed["customers"][0]["cpf"])
        try:  # the proxy's timed class, if set (make revocation LAG=...)
            report["revocation_lag"] = internal.get("/_proxy/run").json().get("revocation_lag")
        except (httpx2.HTTPError, ValueError):
            report["revocation_lag"] = None
        prefix = write(store, run_id, report, scenario.attempts)
        try:
            internal.request("POST", "/_proxy/flush", headers={})
        except httpx2.HTTPError:
            pass
        client.close()
    print("REVOCATION", json.dumps({"run_id": run_id, "prefix": prefix, **summary(report)}), flush=True)
    for e in report.get("endpoints", []):
        print(f"  {e['route']:32} {e['verdict']:12} block {e['observed_block_seconds']} s "
              f"(+/- {e['resolution_seconds']} s)  {e['counts']}", flush=True)
    for reason in report.get("reasons", []):
        print(f"  why: {reason}", flush=True)
    print(f"REVOCATION {report['verdict'].upper()}", flush=True)
    return EXIT[report["verdict"]]


if __name__ == "__main__":
    raise SystemExit(main())
