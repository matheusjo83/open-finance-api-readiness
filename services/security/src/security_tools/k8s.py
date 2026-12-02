"""The Kubernetes objects of the transmitting institutions beyond the first and of the
Directory's stand-in (backlog item 22, decision 65), rendered from the first's manifests with the
names changed (`python -m security_tools institutions <dir>`; make institutions-deploy).

For each other institution: its transmitter (infra/k8s/transmitter.yaml: its realm, its client,
its gateway as the payments' audience, its dataset's seed), its defect proxy (proxy.yaml: its
transmitter upstream, its seed and its profile's rates), its mTLS gateway (auth.yaml's gateway
and infra/security/gateway.conf: its transmitter and proxy) and their Secrets (the PKI's files
under the names the images read). The first institution's objects stay make transmitter-deploy,
proxy-deploy and auth-deploy's.

The Directory: participants.json and the keystore of the institutions deployed, served by nginx
at http://directory.ofb.svc (/participants, /<organisationId>/application.jwks).

Everything is written under <dir>/k8s/ (the PKI's keys in Secrets: local files, never committed).
"""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path

from . import directory, institutions as inst

ROOT = Path(__file__).resolve().parents[4]
K8S = ROOT / "infra/k8s"
GATEWAY_CONF = ROOT / "infra/security/gateway.conf"


def _documents(path: Path) -> list[str]:
    return [d for d in path.read_text().split("\n---\n") if "kind:" in d]


def _named(docs: list[str], name: str) -> list[str]:
    return [d for d in docs if f"\n  name: {name}\n" in d]


def _replace(text: str, pairs: list[tuple[str, str]]) -> str:
    for old, new in pairs:
        if old not in text:
            raise ValueError(f"the template no longer has {old!r}")
        text = text.replace(old, new)
    return text


def _secret(name: str, namespace: str, files: dict[str, bytes]) -> str:
    data = "\n".join(f"  {key}: {base64.b64encode(value).decode()}" for key, value in sorted(files.items()))
    return f"apiVersion: v1\nkind: Secret\nmetadata:\n  name: {name}\n  namespace: {namespace}\ntype: Opaque\ndata:\n{data}\n"


def _config_map(name: str, namespace: str, files: dict[str, str]) -> str:
    data = "\n".join(f"  {key}: {json.dumps(value)}" for key, value in sorted(files.items()))
    return f"apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: {name}\n  namespace: {namespace}\ndata:\n{data}\n"


def _hash(*parts: bytes) -> str:
    return hashlib.sha256(b"".join(parts)).hexdigest()[:12]


def institution(i: inst.Institution, pki_dir: Path, manifest: dict, rates: dict, image_ids: dict[str, str]) -> str:
    """The objects of one institution beyond the first, as one multi-document YAML."""
    entry = manifest["institutions"][i.slug]
    read = lambda name: (pki_dir / name).read_bytes()  # noqa: E731
    credentials = {"ca.pem": read("ca.pem"), "transmitter.pem": read(entry["cert"]), "transmitter.key": read(entry["key"]),
                   "transmitter.jwks.json": read(entry["jwks"]), "transmitter-signing.jwks.json": read(entry["signing"]),
                   "directory.json": read(manifest["directory"])}
    gateway_tls = {"tls.crt": read(entry["gateway"]["cert"]), "tls.key": read(entry["gateway"]["key"]), "ca.pem": read("ca.pem")}
    conf = _replace(GATEWAY_CONF.read_text(), [
        ("proxy_pass http://transmitter.ofb.svc;", f"proxy_pass http://{i.transmitter}.ofb.svc;"),
        ("http://proxy.ofb.svc.cluster.local;", f"http://{i.proxy}.ofb.svc.cluster.local;")])
    docs = [_secret(f"transmitter-security{i.suffix}", "ofb", credentials),
            _secret(f"proxy-security{i.suffix}", "ofb", {"transmitter-signing.jwks.json": credentials["transmitter-signing.jwks.json"]}),
            _secret(f"gateway-tls{i.suffix}", "security", gateway_tls),
            _config_map(f"gateway-nginx{i.suffix}", "security", {"nginx.conf": conf})]
    for doc in _documents(K8S / "transmitter.yaml"):
        docs.append(_replace(doc, [
            ("name: transmitter\n", f"name: {i.transmitter}\n"), ("app: transmitter }", f"app: {i.transmitter} }}"),
        ] + ([("ofar/image-id: unset", f'ofar/image-id: "{image_ids["transmitter"]}-{_hash(*credentials.values())}"'),
              ("{ name: TRANSMITTER_SEED, value: \"42\" }", f'{{ name: TRANSMITTER_SEED, value: "{i.data_seed}" }}'),
              ("realms/ofb\" }", f'realms/{i.realm}" }}'), ("value: ofar-transmitter }", f"value: {i.client_id} }}"),
              ("https://gateway.security.svc,https://gateway.security.svc:8443",
               f"https://{i.gateway}.security.svc,https://{i.gateway}.security.svc:8443"),
              ("secretName: transmitter-security,", f"secretName: transmitter-security{i.suffix},")]
             if "kind: Deployment" in doc else [])))
    for doc in _documents(K8S / "proxy.yaml"):
        docs.append(_replace(doc, [("name: proxy\n", f"name: {i.proxy}\n"), ("app: proxy }", f"app: {i.proxy} }}")] + (
            [("ofar/image-id: unset", f'ofar/image-id: "{image_ids["proxy"]}"'),
             ('"http://transmitter.ofb.svc"', f'"http://{i.transmitter}.ofb.svc"'),
             ('{ name: DEFECT_SEED, value: "218" }', f'{{ name: DEFECT_SEED, value: "{i.seed}" }}'),
             ('{ name: DEFECT_RATES, value: "" }', f"{{ name: DEFECT_RATES, value: {json.dumps(json.dumps(rates) if rates else '')} }}"),
             ("secretName: proxy-security,", f"secretName: proxy-security{i.suffix},")]
            if "kind: Deployment" in doc else [])))
    for doc in _named(_documents(K8S / "auth.yaml"), "gateway"):
        docs.append(_replace(doc, [("name: gateway\n", f"name: {i.gateway}\n"), ("app: gateway }", f"app: {i.gateway} }}")] + (
            [("ofar/config-id: unset", f'ofar/config-id: "{_hash(conf.encode(), *gateway_tls.values())}"'),
             ("secretName: gateway-tls }", f"secretName: gateway-tls{i.suffix} }}"),
             ("name: gateway-nginx }", f"name: gateway-nginx{i.suffix} }}")]
            if "kind: Deployment" in doc else [])))
    return "\n---\n".join(d.strip("\n") for d in docs) + "\n"


NGINX_IMAGE = ("registry.gitlab.com/openid/conformance-suite/nginx:release-v5.3.5"
               "@sha256:fd5ae05bf2a8f246f600b16a198dd670051bbad44f0b59d903da6e294e02707d")
DIRECTORY_CONF = """events {}
http {
    access_log /dev/stdout;
    error_log  /dev/stderr;
    server {
        listen 8080;
        default_type "application/json; charset=utf-8";
        location = /participants { alias /data/participants.json; }
        location ~ ^/([0-9a-f-]+)/application\\.jwks$ { alias /data/$1.jwks; }
        location = /healthz { return 200 '{"status":"ok"}'; }
        location / { return 404 '{"errors":[{"code":"NAO_ENCONTRADO","title":"Not found","detail":"Not found"}]}'; }
    }
}
"""


def directory_objects(out: Path, manifest: dict, deployed: list[inst.Institution]) -> str:
    """The Directory's stand-in for the institutions deployed: its files in a ConfigMap, nginx."""
    directory.build(out, manifest, deployed)
    files = {"participants.json": (out / "participants.json").read_text()}
    for org in sorted(p.name for p in out.iterdir() if p.is_dir()):
        files[f"{org}.jwks"] = (out / org / "application.jwks").read_text()
    config_id = _hash(*(v.encode() for v in files.values()), DIRECTORY_CONF.encode())
    deployment = f"""apiVersion: apps/v1
kind: Deployment
metadata:
  name: directory
  namespace: ofb
  labels: {{ app: directory }}
spec:
  replicas: 1
  selector:
    matchLabels: {{ app: directory }}
  template:
    metadata:
      labels: {{ app: directory }}
      annotations:
        ofar/config-id: "{config_id}"
    spec:
      containers:
        - name: nginx
          image: {NGINX_IMAGE}
          ports:
            - {{ name: http, containerPort: 8080 }}
          env:
            - {{ name: NGINX_ENVSUBST_OUTPUT_DIR, value: /etc/nginx }}
          readinessProbe:
            httpGet: {{ path: /healthz, port: http }}
            periodSeconds: 2
          resources:
            requests: {{ cpu: 5m, memory: 8Mi }}
            limits: {{ memory: 32Mi }}
          volumeMounts:
            - {{ name: data, mountPath: /data, readOnly: true }}
            - {{ name: conf, mountPath: /etc/nginx/templates/nginx.conf.template, subPath: nginx.conf, readOnly: true }}
      volumes:
        - name: data
          configMap: {{ name: directory-data }}
        - name: conf
          configMap: {{ name: directory-nginx }}
---
apiVersion: v1
kind: Service
metadata:
  name: directory
  namespace: ofb
spec:
  selector: {{ app: directory }}
  ports:
    - {{ name: http, port: 80, targetPort: http }}
"""
    return "\n---\n".join([_config_map("directory-data", "ofb", files),
                           _config_map("directory-nginx", "ofb", {"nginx.conf": DIRECTORY_CONF}), deployment.strip("\n")]) + "\n"


def render(out: Path, which: str, image_ids: dict[str, str]) -> list[inst.Institution]:
    """`which`: `ci` (the institutions CI deploys) or `all`. Writes <out>/k8s/."""
    pki_dir = out / "pki"
    manifest = json.loads((pki_dir / "manifest.json").read_text())
    deployed = inst.load(ci_only=which == "ci")
    profiles = inst.profiles()
    target = out / "k8s"
    target.mkdir(parents=True, exist_ok=True)
    for old in target.glob("*.yaml"):
        old.unlink()
    for i in deployed[1:]:
        (target / f"institution-{i.slug}.yaml").write_text(institution(i, pki_dir, manifest, profiles[i.profile], image_ids))
    (target / "directory.yaml").write_text(directory_objects(out / f"directory-{which}", manifest, deployed))
    return deployed
