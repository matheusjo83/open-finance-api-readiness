"""make institutions-smoke (decision 65), run in the proxy's pod: every transmitting institution as
the Directory's stand-in lists it. For each one: its keystore serves its signing key, its realm's
discovery document names it as issuer, and its gateway answers an Accounts call through its
proxy and transmitter (401 without a token, unless the proxy drew a defect on it: any JSON
answer below 500 shows the chain is there).
TLS is not verified here (the pod has no copy of our CA): reachability only; the walk checks it.
Right after a rollout a Service may not route to its new pods yet (the proxy answers 500 when it
cannot reach its transmitter): each call is tried again for up to 90 seconds.
"""

import json
import ssl
import time
import sys
import urllib.error
import urllib.request

DIRECTORY = "http://directory.ofb.svc"
UNVERIFIED = ssl._create_unverified_context()


def get(url: str) -> tuple[int, dict | None, dict]:
    request = urllib.request.Request(url, headers={"x-fapi-interaction-id": "6b0ae1c4-1f9e-4c2b-9d1e-0a1b2c3d4e5f"})
    try:
        with urllib.request.urlopen(request, timeout=15, context=UNVERIFIED) as r:
            return r.status, json.load(r), dict(r.headers)
    except urllib.error.HTTPError as e:
        body = e.read()
        try:
            return e.code, json.loads(body), dict(e.headers)
        except ValueError:
            return e.code, None, dict(e.headers)


def settled(url: str, ok, seconds: int = 90) -> tuple[int, dict | None, dict]:
    """get(url) until ok(status, body), or the last answer after `seconds`."""
    deadline = time.monotonic() + seconds
    while True:
        try:
            answer = get(url)
        except (urllib.error.URLError, ConnectionError, TimeoutError) as e:
            answer = (0, None, {"error": str(e)})
        if ok(*answer[:2]) or time.monotonic() > deadline:
            return answer
        time.sleep(2)


status, participants, _ = settled(f"{DIRECTORY}/participants", lambda st, body: st == 200)
assert status == 200 and isinstance(participants, list), (status, participants)
transmitters = [p for p in participants if p["AuthorisationServers"]]
assert len(transmitters) >= 2, f"{len(transmitters)} institutions in the Directory"
for org in participants:
    status, keystore, _ = get(f"{DIRECTORY}/{org['OrganisationId']}/application.jwks")
    assert status == 200 and keystore["keys"] and all("d" not in k for k in keystore["keys"]), org["OrganisationName"]
summary = []
for org in transmitters:
    (server,) = org["AuthorisationServers"]
    status, discovery, _ = settled(server["OpenIDDiscoveryDocument"], lambda st, body: st == 200)
    assert status == 200 and discovery["issuer"] == server["Issuer"], (org["OrganisationName"], status, discovery)
    accounts = next(r for r in server["ApiResources"] if r["ApiFamilyType"] == "accounts")
    url = next(e["ApiEndpoint"] for e in accounts["ApiDiscoveryEndpoints"] if e["ApiEndpoint"].endswith("/accounts"))
    status, body, headers = settled(url, lambda st, body: 0 < st < 500 and isinstance(body, dict))
    assert status < 500 and isinstance(body, dict), (org["OrganisationName"], url, status, body)
    summary.append({"organisation": org["OrganisationName"], "issuer": server["Issuer"], "accounts": url, "status": status})
print("INSTITUTIONS " + json.dumps({"institutions": len(transmitters), "participants": len(participants),
                                    "checked": summary}), flush=True)
sys.exit(0)
