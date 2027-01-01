#!/bin/bash
# Render assertions for the setup Jobs of charts/mautic: a Job's pod template is immutable,
# so a new chart version must not change a Job that keeps its name
set -eu
cd "$(dirname "$0")/.."
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
cp -r charts/mautic "$T/next"
sed -i 's/^version: .*/version: 99.0.0/' "$T/next/Chart.yaml"
render() { helm template t "$1" --namespace test -f charts/mautic/ci/test-values.yaml \
  --api-versions security.openshift.io/v1 --api-versions route.openshift.io/v1 "${@:2}"; }
render charts/mautic > "$T/now.yaml"
render "$T/next" > "$T/next.yaml"
render charts/mautic --set sso.keycloak.realm=other > "$T/realm.yaml"
python3 - "$T" <<'PY'
import sys, yaml
def jobs(name):
    docs = yaml.safe_load_all(open(f"{sys.argv[1]}/{name}.yaml"))
    return {d["metadata"]["name"]: d for d in docs if d and d["kind"] == "Job"}
now, nxt, realm = jobs("now"), jobs("next"), jobs("realm")
def one(found, part): return [n for n in found if part in n]
fail = []
def check(label, ok):
    if not ok: fail.append(label)
check("three setup Jobs", all(len(one(now, p)) == 1 for p in ("-saml-metadata-", "-oauth-keys-", "-saml-sp-cert-")))
check("a new chart version keeps every Job as it is", {n: d["spec"] for n, d in now.items()} == {n: d["spec"] for n, d in nxt.items()})
check("a changed spec gets a new name", one(now, "-saml-metadata-") != one(realm, "-saml-metadata-"))
check("an unchanged Job keeps its name", one(now, "-oauth-keys-") == one(realm, "-oauth-keys-"))
check("no Helm hook", not any("helm.sh/hook" in (d["metadata"].get("annotations") or {}) for d in now.values()))
check("names fit a label", all(len(n) <= 63 for n in now))
for f in fail: print("FAIL", f)
print("RESULT", "FAIL" if fail else "PASS")
sys.exit(bool(fail))
PY
