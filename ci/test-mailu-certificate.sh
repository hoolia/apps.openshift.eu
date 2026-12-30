#!/bin/bash
# The mail ports get a public certificate: renders the mailu and nextcloud charts and
# checks the parts the HTTP-01 challenge and a certificate reload need.
# needs built dependencies: ci/check.sh builds them
set -euo pipefail
cd "$(dirname "$0")/.."
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
ON="--set certificate.enabled=true --set certificate.issuerName=test --set certificate.http01.enabled=true"
helm template t charts/mailu -n t $ON > "$T/mailu.yaml"
helm template t charts/nextcloud -n t > "$T/nextcloud.yaml"
helm template t charts/mailu -n t > "$T/off.yaml"
python3 - "$T" <<'PY'
import sys, yaml
def load(name):
    return {(d['kind'], d['metadata']['name']): d for d in yaml.safe_load_all(open(f'{sys.argv[1]}/{name}.yaml')) if d}
SERVING = 'service.beta.openshift.io/serving-cert-secret-name'
for name in ('mailu', 'nextcloud'):
    o = load(name)
    svc = o['Service', 'mailu-front-ext']
    assert SERVING not in (svc['metadata'].get('annotations') or {}), f'{name}: internal certificate still requested'
    assert [p['targetPort'] for p in svc['spec']['ports'] if p['port'] == 80] == [8080], f'{name}: port 80'
    assert o['Certificate', 'mailu-certificates']['spec']['secretName'] == 'mailu-certificates'
    ports = [p['port'] for r in o['NetworkPolicy', 'mailu-front']['spec']['ingress'] for p in r['ports']]
    assert 8080 in ports, f'{name}: NetworkPolicy blocks the challenge'
    conf = o['ConfigMap', 'mailu-front-nginx']['data']['acme.conf']
    assert 'acme-challenge' in conf and 'return 404' in conf, f'{name}: listener'
    pod = o['Deployment', 'mailu-front']['spec']['template']['spec']
    mounts = {m['mountPath'] for m in pod['containers'][0]['volumeMounts']}
    assert {'/run/dovecot', '/etc/nginx/conf.d/acme.conf', '/start.py'} <= mounts, f'{name}: mounts {mounts}'
    # the pid file survives a container restart, so the start script removes it
    init = {c['name']: c for c in pod['initContainers']}
    assert 'rm -f /run/dovecot/master.pid' in init['patch-startup']['command'][2], f'{name}: stale pid'
off = load('off')
assert ('Certificate', 'mailu-certificates') not in off
assert all(p['port'] != 80 for p in off['Service', 'mailu-front-ext']['spec']['ports'])
PY
if helm template t charts/mailu -n t $ON --set upstream.ingress.acmePort=8080 >/dev/null 2>&1; then
  echo "FAIL http01 together with acmePort renders"; exit 1
fi
echo "PASS mailu certificate"
