#!/bin/bash
# Render assertions for charts/wordpress
set -u
cd "$(dirname "$0")/.."
C=charts/wordpress
fail=0
render() { helm template www "$C" --namespace test --api-versions route.openshift.io/v1 "$@" 2>&1; }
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
def pod(): return obj("Deployment", "www")["spec"]["template"]["spec"]
def ctr(): return pod()["containers"][0]
def env(): return {e["name"]: e.get("value", e.get("valueFrom")) for e in ctr()["env"]}
def mounts(): return {m["mountPath"]: m for m in ctr()["volumeMounts"]}
sys.exit(0 if eval(sys.argv[1]) else 1)
' "$2" || { echo "FAIL $1: $2"; fail=1; }
}

OUT=$(render)
# names that hold data never change between versions
check default "obj('PersistentVolumeClaim', 'www-html')['metadata']['annotations']['helm.sh/resource-policy'] == 'keep'"
check default "obj('MariaDB', 'www-db')['spec']['database'] == 'wordpress' and obj('MariaDB')['spec']['image'] == 'docker.io/mariadb:11.4.10'"
check default "obj('Deployment', 'www')['spec']['selector'] == {'matchLabels': {'app.kubernetes.io/name': 'wordpress', 'app.kubernetes.io/instance': 'www'}}"
check default "obj('Deployment', 'www')['spec']['strategy']['type'] == 'Recreate'"
check default "ctr()['image'] == 'docker.io/library/wordpress:6.9.1-php8.4-apache'"
check default "ctr()['securityContext']['runAsNonRoot'] and ctr()['securityContext']['capabilities']['drop'] == ['ALL'] and 'runAsUser' not in ctr()['securityContext']"
check default "pod()['automountServiceAccountToken'] is False"
check default "ctr()['ports'] == [{'name': 'http', 'containerPort': 8080, 'protocol': 'TCP'}]"
check default "obj('ConfigMap', 'www-apache')['data']['ports.conf'].strip() == 'Listen 8080' and '<VirtualHost *:8080>' in obj('ConfigMap', 'www-apache')['data']['000-default.conf']"
check default "mounts()['/etc/apache2/ports.conf']['subPath'] == 'ports.conf' and mounts()['/var/www/html']['name'] == 'html'"
check default "env()['WORDPRESS_DB_HOST'] == 'www-db' and env()['WORDPRESS_DB_PASSWORD'] == {'secretKeyRef': {'name': 'www-db', 'key': 'password'}}"
check default "obj('Secret', 'www-db')['type'] == 'Opaque' and set(obj('Secret', 'www-db')['data']) == {'password', 'root-password'}"
check default "not objs('Backup') and not objs('ExternalSecret')"
# the Route carries the label a Matomo of the project selects, and is named like the release
check default "obj('Route', 'www')['metadata']['labels']['app.kubernetes.io/name'] == 'wordpress' and obj('Route')['spec']['path'] == '/' and 'host' not in obj('Route')['spec']"
check default "obj('Route')['metadata']['annotations'] == {'cert-manager.io/issuer-kind': 'ClusterIssuer', 'cert-manager.io/issuer-name': 'letsencrypt'}"
# tracking: the published settings are read optionally, the tracker is placed only with them
check matomo "ctr()['envFrom'] == [{'configMapRef': {'name': 'matomo-site-www', 'optional': True}}]"
check matomo "env()['MATOMO_DISABLE_COOKIES'] == 'true'"
check matomo "mounts()['/opt/matomo']['readOnly'] and 'setSiteId' in obj('ConfigMap', 'www-matomo')['data']['matomo-tracking.php']"
check matomo "'rm -f \"\$p/matomo-tracking.php\"' in ctr()['command'][2] and ctr()['command'][2].rstrip().endswith('exec docker-entrypoint.sh apache2-foreground')"
OUT=$(render --set matomo.enabled=false)
check matomoOff "'envFrom' not in ctr() and not obj('ConfigMap', 'www-matomo') and '/opt/matomo' not in mounts()"
OUT=$(render --set matomo.configMap=site-a --set matomo.disableCookies=false)
check matomoValues "ctr()['envFrom'][0]['configMapRef']['name'] == 'site-a' and env()['MATOMO_DISABLE_COOKIES'] == 'false'"

OUT=$(render --set secrets.existingSecret=mine)
check existingSecret "not objs('Secret') and env()['WORDPRESS_DB_PASSWORD']['secretKeyRef']['name'] == 'mine'"
OUT=$(render --set secrets.type=externalSecret --set secrets.externalSecret.storeName=s)
check externalSecret "obj('ExternalSecret', 'www-db')['spec']['target']['name'] == 'www-db' and not objs('Secret')"
OUT=$(render --set database.backup.enabled=true --set route.hostname=a.example.org --set route.labels.shard=public)
check backup "obj('Backup', 'www-db-backup')['spec']['schedule']['cron'] == '0 2 * * *'"
check route "obj('Route')['spec']['host'] == 'a.example.org' and obj('Route')['metadata']['labels']['shard'] == 'public'"

# a change of the Apache configuration or the tracker restarts the pod
A=$(render | grep -E 'checksum/(apache|matomo):')
[ "$(echo "$A" | wc -l)" = 2 ] || { echo "FAIL checksum: pod template lacks the checksums"; fail=1; }

# two releases in one project do not collide
OUT=$(helm template blog "$C" --namespace test --api-versions route.openshift.io/v1 2>&1)
check names "obj('Deployment', 'blog') and obj('MariaDB', 'blog-db') and obj('Route', 'blog') and not obj('Deployment', 'www')"

[ $fail = 0 ] && echo "PASS wordpress" || exit 1
