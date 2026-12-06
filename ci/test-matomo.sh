#!/bin/bash
# Render assertions for charts/matomo
set -u
cd "$(dirname "$0")/.."
C=charts/matomo
fail=0
render() { helm template t "$C" --namespace test --api-versions route.openshift.io/v1 "$@" 2>&1; }
# check <label> <python expression>; obj(kind, name) returns one rendered object
check() {
  echo "$OUT" | python3 -c '
import sys, yaml
docs = [d for d in yaml.safe_load_all(sys.stdin) if isinstance(d, dict) and d.get("kind")]
def objs(kind): return [d for d in docs if d["kind"] == kind]
def obj(kind, name=None):
    for d in objs(kind):
        if name is None or d["metadata"]["name"] == name: return d
    return {}
def pod(): return obj("Deployment", "matomo")["spec"]["template"]["spec"]
def ctr(name):
    for c in pod()["containers"]:
        if c["name"] == name: return c
    return {}
def ref(name, var):
    return [e["valueFrom"]["secretKeyRef"] for e in ctr(name)["env"] if e["name"] == var]
sys.exit(0 if eval(sys.argv[1]) else 1)
' "$2" || { echo "FAIL $1: $2"; fail=1; }
}

OUT=$(render)
# names that hold data never change between versions
check default "obj('PersistentVolumeClaim', 'matomo-config') and obj('MariaDB', 'matomo-db')"
check default "obj('PersistentVolumeClaim', 'matomo-config')['metadata']['annotations']['helm.sh/resource-policy'] == 'keep'"
check default "obj('Deployment', 'matomo')['spec']['selector'] == {'matchLabels': {'app.kubernetes.io/name': 'matomo'}}"
check default "obj('Deployment', 'matomo')['spec']['strategy']['type'] == 'Recreate'"
check default "ctr('matomo')['image'] == 'docker.io/library/matomo:5.14.2-fpm-alpine'"
check default "ctr('nginx')['image'] == 'docker.io/nginxinc/nginx-unprivileged:1.31.7-alpine'"
check default "obj('MariaDB')['spec']['image'] == 'docker.io/mariadb:11.4.10'"
check default "all(c['securityContext']['runAsNonRoot'] and c['securityContext']['capabilities']['drop'] == ['ALL'] for c in pod()['containers'])"
# the code copy keeps an installed config and rebuilds matomo.js
check default "'[ -e matomo.php ] || cp -R /usr/src/matomo/. /var/www/html/' in ctr('matomo')['command'][2]"
check default "'custom-matomo-js:update' in ctr('matomo')['command'][2]"
check default "ref('matomo', 'MATOMO_DATABASE_PASSWORD') == [{'name': 'matomo-db', 'key': 'password'}]"
check default "obj('Secret', 'matomo-db')['type'] == 'Opaque' and set(obj('Secret', 'matomo-db')['data']) == {'password', 'root-password'}"
check default "not objs('Backup') and not objs('ExternalSecret')"
check default "'host' not in obj('Route', 'matomo')['spec'] and obj('Route')['spec']['path'] == '/'"
check default "obj('Route')['metadata']['annotations'] == {'cert-manager.io/issuer-kind': 'ClusterIssuer', 'cert-manager.io/issuer-name': 'letsencrypt'}"

OUT=$(render --set secrets.existingSecret=mine)
check existingSecret "not objs('Secret') and not objs('ExternalSecret')"
check existingSecret "ref('matomo', 'MATOMO_DATABASE_PASSWORD') == [{'name': 'mine', 'key': 'password'}]"
check existingSecret "obj('MariaDB')['spec']['rootPasswordSecretKeyRef']['name'] == 'mine'"

OUT=$(render --set secrets.type=externalSecret --set secrets.externalSecret.storeName=s)
check externalSecret "obj('ExternalSecret', 'matomo-db')['spec']['target']['name'] == 'matomo-db'"
check externalSecret "not objs('Secret')"

OUT=$(render --set database.backup.enabled=true --set route.hostname=a.example.org \
  --set route.labels.shard=public --set-string podLabels.mesh=false)
check backup "obj('Backup', 'matomo-db-backup')['spec']['schedule']['cron'] == '0 2 * * *'"
check backup "obj('Backup')['spec']['storage']['persistentVolumeClaim']['resources']['requests']['storage'] == '5Gi'"
check backup "obj('Backup')['metadata']['annotations']['argocd.argoproj.io/ignore-healthcheck'] == 'true'"
check route "obj('Route')['spec']['host'] == 'a.example.org' and obj('Route')['metadata']['labels']['shard'] == 'public'"
check podLabels "obj('Deployment')['spec']['template']['metadata']['labels'] == {'app.kubernetes.io/name': 'matomo', 'mesh': 'false'}"

# Marketplace plugins survive a restart: plugins/ is a volume in both containers
OUT=$(render)
check plugins "obj('PersistentVolumeClaim', 'matomo-plugins')['spec']['resources']['requests']['storage'] == '1Gi'"
check plugins "all({'name': 'plugins', 'mountPath': '/var/www/html/plugins'}.items() <= m.items() for c in obj('Deployment')['spec']['template']['spec']['containers'] for m in c['volumeMounts'] if m['name'] == 'plugins')"
check plugins "sum(m['name'] == 'plugins' for c in obj('Deployment')['spec']['template']['spec']['containers'] for m in c['volumeMounts']) == 2"

# a change of the nginx configuration restarts the pod
A=$(render | grep 'checksum/nginx:')
B=$(render --set 'nginx.realIpFrom={192.0.2.0/24}' | grep 'checksum/nginx:')
[ -n "$A" ] && [ "$A" != "$B" ] || { echo "FAIL checksum: nginx config change keeps the pod template"; fail=1; }
OUT=$(render --set 'nginx.realIpFrom={192.0.2.0/24}')
check nginx "'set_real_ip_from 192.0.2.0/24;' in obj('ConfigMap', 'matomo-nginx')['data']['default.conf']"

# the access log holds no visitor data: tracking is not logged, other requests
# are logged without query string, referer, X-Forwarded-For or visitor address
OUT=$(render)
conf="obj('ConfigMap', 'matomo-nginx')['data']['default.conf']"
block() { echo "$conf.split('location = $1 {', 1)[1].split('}', 1)[0]"; }
for u in /matomo.php /piwik.php /js/index.php /plugins/HeatmapSessionRecording/configs.php; do
  check nolog "'access_log off;' in $(block "$u") and 'fastcgi_pass 127.0.0.1:9000;' in $(block "$u") and 'SCRIPT_FILENAME \$document_root\$fastcgi_script_name' in $(block "$u")"
done
for u in /matomo.js /piwik.js /js/piwik.js; do
  check nolog "'access_log off;' in $(block "$u") and 'expires 1h;' in $(block "$u")"
done
check logformat "[l for l in $conf.splitlines() if l.startswith('log_format matomo ')] and all(v not in [l for l in $conf.splitlines() if l.startswith('log_format matomo ')][0] for v in ('\$request ', '\$request_uri', '\$args', '\$query_string', '\$http_x_forwarded_for', '\$http_referer', '\$remote_addr'))"
check logformat "'access_log /dev/stdout matomo;' in $conf and 'log_not_found off;' in $conf"
# the UI keeps its regex location with php-fpm
check ui "'location ~ ^/(index|matomo|piwik|js/index|plugins/HeatmapSessionRecording/configs)\\\\.php\$ {' in $conf"

[ $fail = 0 ] && echo "PASS matomo" || exit 1
