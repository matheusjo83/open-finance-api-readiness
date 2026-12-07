# Revocation scenario

How long each protected endpoint takes to stop serving a consent once its revocation is
confirmed, and a failed run when it takes longer than the scenario allows (backlog item 25,
decision 73). The code is `services/validator/src/contract_validator/revocation.py`; the proxy's
timed class is `services/proxy/src/defect_proxy/revocation_lag.py`.

## What it does

The scenario plays the receiving institution, as the walk does, through the first institution's
mTLS gateway and defect proxy, with the walk's client (`ofar-walker`) and the real FAPI-BR flows
([validator.md](validator.md)).

1. **Setup.** Two consents of the seed's first customer, with the Accounts permissions, are
   created and authorised: the **target**, which is revoked, and a **control**, which never is.
   Both tokens are fetched now and must outlive the whole observation by 30 s (the scenario
   refuses to start otherwise). They are never refreshed while observing, so an expired token
   cannot pass for a revocation.
2. **Baseline.** An account is chosen whose every endpoint serves data, and each of the six
   Accounts operations is read once with the target (and the balances with the control). What
   each serves is the endpoint's **evidence**: the ids of a list (`accountId`,
   `transactionId`), the fields present in a single resource.
3. **T0.** The target is revoked by the normal flow: `DELETE /consents/{consentId}` with a
   client credentials token. **T0 is the instant, on the executor's monotonic clock, at which
   the executor has the 204 in hand**: the confirmation that flow provides. The consent is then
   read once (`GET /consents/{consentId}`). It must be `REJECTED`, with
   `CUSTOMER_MANUALLY_REVOKED`, or the run is inconclusive: the refusals could not be put down
   to the revocation.
4. **Observation.** Every thread was started before the DELETE and waits for T0. From T0 there is
   one thread per endpoint, so a slow endpoint delays only its own next call. Each thread calls
   the target every `interval` until `deadline + window`. One more thread calls the control on
   the balances every `max_gap / 2`: the **witness**. Every call is recorded with its times from
   T0 (sent, received), its HTTP status and its classification.

| Endpoint (Accounts 2.4.2) | Evidence |
|---|---|
| `GET /accounts` | the `accountId`s of the baseline |
| `GET /accounts/{accountId}` | the fields served |
| `GET /accounts/{accountId}/balances` | the fields served |
| `GET /accounts/{accountId}/overdraft-limits` | the fields served |
| `GET /accounts/{accountId}/transactions` (last 12 months) | the `transactionId`s of the baseline |
| `GET /accounts/{accountId}/transactions-current` (last 7 days) | the `transactionId`s of the baseline |

The control watches the balances only. The transmitter's monthly limits (IN BCB 615) allow a
consent 8 calls to the list, the detail and the transactions, but 420 to the balances. A control
on every endpoint would itself be refused with a 423 after its eighth call.

## Classifying an answer

From the endpoint's contract and the body, never from the status alone:

| Class | When |
|---|---|
| `data` | A 2XX whose evidence meets the baseline's: the consent's data still served |
| `blocked` | A 401 or 403 the operation declares, valid against the pinned spec (the contract layer's `schema.*` rules), with an error code, sent while the token was valid, **and** the control got data within `max_gap` of it |
| `unknown` | Anything else: a 2XX without the evidence, a refusal that breaks the contract or has no code, a refusal the control does not witness, a token past its expiry, a 5XX, a 423 or 429, a timeout (408), a network error |

The witness separates a block by the revocation from a generic failure. If the gateway, the
authorisation server or the transmitter's token checks were failing, the control would be refused
too. A refusal of an expired token is never counted, because the token's expiry is known.

## The verdict

A `data` answer proves access was open at some instant after its request left (`sent`). A
`blocked` answer proves it was closed before its answer came (`received`). Per endpoint:

- **fail** when data is served to a call sent at or after the deadline, or sent after the first
  block was confirmed (access reopened);
- **pass** when the first block is received by the deadline and, from then to the end of the
  window, there are only blocks, no two conclusive answers further apart than `max_gap`;
- **inconclusive** otherwise:
  - no block was confirmed (only errors, or refusals the control did not witness);
  - the first block came after the deadline while the last data was sent before it, so the
    transition may lie on either side;
  - a gap after the block in which a reopening could hide.

The scenario **fails** if one endpoint fails; else it is **inconclusive** if one is; else it
**passes**. The report also gives the **worst observed block time** over the endpoints that
confirmed a block.

### Precision of the measure

The block time reported is **observed**, not exact. The transition lies between the last data
sent before the block and the first block received. The report gives that window as
`resolution_seconds`: about one interval plus one call's latency. In the cluster a call through
the gateway takes about 0.27 s (mTLS, and an introspection of the token at Keycloak on every
call). With a 0.25 s interval the calls follow each other at about 0.3 s, and the resolution is
about 0.5 s. On CI's four-vCPU runner, with the detection report's Spark job running beside the
scenario, a call took 0.6 to 1.25 s. A shorter interval does not help once it is below the call's
latency. `max_gap` (2 s) is the other side of the measure: a reopening shorter than it can go
unseen. With 1 s, the first CI run was inconclusive for gaps of 1.0 to 1.25 s. To judge a
deadline of D seconds, take an interval well below D. A transition within one resolution of D
can come out inconclusive, as it should.

## Parameters

They are **lab parameters, chosen for this laboratory, not a regulatory number**. The official
source is Resolução Conjunta nº 1/2020 (BCB/CMN; consolidated text v10, read on 2026-12-07 at
normativos.bcb.gov.br), art. 15:

- § 3º: the revocation must be carried out "em até um dia" for a payment initiation service
  (art. 5º, II, "a"), and "de forma imediata, para os demais casos": data sharing, which this
  scenario measures;
- § 4º: its effect must be told at once ("imediatamente") to the other institutions involved.

So the rule is "immediate", with no number of seconds. The 5 s deadline is the lab's tolerance
for "immediate", which covers the latency of a call through the gateway and a few calls of
observation. It is not a figure of the regulation, and a stricter or looser value is a choice of
whoever runs the scenario. The Payments API's one-day case is out of scope: the scenario observes
the Accounts endpoints of a data consent.

| Variable | Default | |
|---|---|---|
| `REVOCATION_DEADLINE` | `5` | Seconds from T0 by which every endpoint must refuse the consent |
| `REVOCATION_INTERVAL` | `0.25` | Seconds between two calls of one endpoint |
| `REVOCATION_TIMEOUT` | `2` | Seconds one call may take (then a 408, `unknown`) |
| `REVOCATION_WINDOW` | `5` | Seconds observed after the deadline, for a reopening |
| `REVOCATION_MAX_GAP` | `2` (or 2 intervals, if more, when only the interval is set) | The longest gap between conclusive answers still taken as observed: a reopening shorter than it can go unseen |

The defaults are in `infra/k8s/revocation.yaml`; `make revocation REVOCATION_DEADLINE=10`
overrides one for a run. A configuration the tokens cannot cover (the access token lives 360 s),
an interval not shorter than the deadline, or a `max_gap` below the interval is refused.

## Running it

```bash
make revocation                       # the scenario, the transmitter as it is
make revocation REVOCATION_DEADLINE=2 REVOCATION_INTERVAL=0.1
make revocation REVOCATION_LAG=7      # the proxy serves the revoked consent for 7 s: fail
make revocation REVOCATION_LAG='{"lag": 1, "reopen_at": 7, "reopen_for": 1}'   # reopening: fail
```

It needs the platform, the authorisation server and the proxy (`make up`). `make revocation`
(`ofar_ops revocation`) does three things:

- It puts the first proxy in the **scenario's mode** (`POST /_proxy/scenario`): its drawn
  classes are off (`consent-not-enforced` would otherwise serve a revoked consent at its rate,
  on behalf of the transmitter), the timed class `revocation-lag` is set as asked (empty: off),
  and its labels go to a run of their own, `<run>-revocation`.
- It runs the Job `revocation-scenario`.
- It puts the proxy back (`DELETE /_proxy/scenario`), even when the Job fails.

The proxy is not restarted, so the walk's run stays the proxy's run and `make reports` still
collects it. The Job exits 0 on pass, 1 on fail and 2 on inconclusive. make and the Airflow
task fail unless the verdict is pass. The log names the verdict
(`REVOCATION PASS`, `REVOCATION FAIL`, `REVOCATION INCONCLUSIVE`), each endpoint's line, and a
`why:` line per reason.

In CI the scenario is the task `revocation` of `ci_pipeline`, after the walk and its checks and
before the limits load (which restarts the transmitter its consents live in). The `revocation`
DAG runs it on demand with the params `lag` and `settings`.

`revocation-lag` is the proxy's way to make the lab fail on purpose. The transmitter refuses a
revoked consent at once, so without the class every run passes. For `lag` seconds after the 204,
a refused (401) Accounts request of the revoked consent is answered with the last 2XX the proxy
served for the same request (its own interaction id echoed). With `reopen_at` and `reopen_for`,
it does the same again in that later window. Its labels say `revocation-lag`, `lagging` or
`reopened`.

## Output

Everything goes to `s3://lakehouse/revocation/run=<run>-revocation/`; `make reports` adds it to CI's
`reports` artifact (and the Job's log as `logs/revocation.log`):

- `report.json`, one JSON object:
  - the settings, the T0 event, the consents (ids only) and the read after T0;
  - the verdict, the worst observed block time and the reasons;
  - per endpoint: its verdict, its reasons, the last answer that served data and the first
    that confirmed the block (sent, received, status, class), the observed block time, its
    resolution and the counts per class;
  - the proxy's `revocation_lag`, when set.
- `attempts.jsonl`: every observation call, with route, consent role, sequence, sent and
  received (seconds from T0), status, class, reason and interaction id.

No token, credential or body is written. The evidence of a `data` answer is only counted.

## Measured

On kind (2026-12-07), through the gateway and the proxy, with the defaults:

| Run | Verdict | Per endpoint |
|---|---|---|
| The transmitter as it is | pass | every endpoint blocked at the first call, 0.27–0.28 s after T0 (the call's latency); worst 0.28 s; 236 calls, 34 s with make |
| `REVOCATION_LAG=4.9` | pass | data until 4.50 s, block received at 4.95 s (resolution 0.45 s) |
| `REVOCATION_LAG=5` | inconclusive | data sent at 4.75 s, first block received at 5.25 s: either side of the deadline |
| `REVOCATION_LAG=7` | fail | data served to calls sent at 5.00 s and after; block at 7.22 s |
| `{"lag": 1, "reopen_at": 7, "reopen_for": 1}` | fail | blocked at 1.23 s, reopened at 7.00 s (after the deadline too) |

## Tests

`make validator-test` (`tests/test_revocation.py`) covers two things:

- **The verdict over timelines the tests write, with no wait:**
  - an immediate block, and a block within the deadline: pass;
  - data after the deadline, and data still served at the end: fail;
  - a reopening within and after the deadline: fail;
  - a transition straddling the deadline, errors only, refusals the control does not witness,
    and a gap after the block: inconclusive;
  - the classification of answers, and the settings.
- **The whole scenario in process, over the real transmitter and the proxy:** with short
  parameters (deadline 0.8 s, interval 0.05 s), each about 1.5 s:
  - immediate block: pass;
  - lag within the deadline: pass;
  - lag past the deadline: fail;
  - reopening: fail;
  - an outage of the target's Accounts calls (503) across the deadline: inconclusive;
  - and a report with no token and no body.

`make proxy-test` (`tests/test_revocation_lag.py`) checks the timed class by a clock the test
moves, and the scenario's mode and back. `make orchestration-test` checks the task's place in
`ci_pipeline` and that `ofar_ops revocation` puts the proxy back when the Job fails.
