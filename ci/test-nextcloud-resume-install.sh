#!/bin/bash
# charts/nextcloud resume-install: runs the rendered script and its php against stand-ins
# for occ, the database and the installer. Needs helm, python3 with PyYAML, php and flock.
set -u
cd "$(dirname "$0")/.."
C=charts/nextcloud
command -v php >/dev/null || { echo "FAIL resume-install: php not on PATH"; exit 1; }
[ -d "$C/charts" ] || { echo "FAIL resume-install: run helm dependency build for $C first (ci/check.sh does)"; exit 1; }
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
helm template t "$C" --namespace test --api-versions security.openshift.io/v1 --api-versions route.openshift.io/v1 \
  --api-versions monitoring.coreos.com/v1 --set route.hostname=nc.example.org --set monitoring.enabled=true > "$T/r.yaml" || exit 1
python3 - "$T" <<'PY' || exit 1
import sys, yaml
t = sys.argv[1]
docs = [d for d in yaml.safe_load_all(open(t + "/r.yaml")) if d]
get = lambda k, n: next(d for d in docs if d["kind"] == k and d["metadata"]["name"] == n)
data = get("ConfigMap", "nextcloud-setup")["data"]
assert "resume-install.sh || exit 1" in data["setup.sh"], "setup.sh does not stop on a failed resume"
for f in ("resume-install.sh", "resume-install.php"):
    s = data[f].replace("/var/www/html", t + "/html").replace("/opt/nextcloud-chart", t)
    open(f"{t}/{f}", "w").write(s.replace("new PDO(", "new FakeDb(").replace("sleep(5)", "sleep(0)"))
rules = [r for g in get("PrometheusRule", "nextcloud")["spec"]["groups"] for r in g["rules"]]
assert any(r["alert"] == "NextcloudNotInstalled" for r in rules), "alert missing"
mods = yaml.safe_load(get("ConfigMap", "nextcloud-blackbox-exporter")["data"]["config.yml"])["modules"]
assert "nextcloud_installed" in mods, "probe module missing"
PY
# FakeDb: tables and the counts per table come from db.json, every DROP is logged
cat > "$T/fake.php" <<'PHP'
<?php
class FakeDb {
    private array $s;
    function __construct() { $this->s = json_decode(file_get_contents(getenv('T') . '/db.json'), true); }
    function quote($v) { return "'$v'"; }
    function exec($q) { file_put_contents(getenv('T') . '/sql.log', "$q\n", FILE_APPEND); }
    function query($q) {
        $v = $q === 'SHOW TABLES' ? array_keys($this->s) : [$this->s[preg_replace('/.* FROM (\w+) .*/', '$1', $q)]];
        return new class($v) {
            function __construct(private array $v) {}
            function fetchAll($m) { return $this->v; }
            function fetchColumn() { return $this->v[0]; }
        };
    }
}
PHP
fail=0
# case <name> <installed> <db.json> <file in data> <want exit> <want installer runs> <want drops>
case_() {
  local name=$1; rm -rf "$T/html" "$T/sql.log" "$T/install.log"; mkdir -p "$T/html/config" "$T/html/data"
  echo "$2" > "$T/state"; echo "$3" > "$T/db.json"; echo old > "$T/html/config/config.php"
  [ -n "$4" ] && mkdir "$T/html/data/$4"
  cat > "$T/html/occ" <<'PHP'
<?php if ($argv[1] === 'status') echo '{"installed":' . trim(file_get_contents(getenv('T') . '/state')) . '}';
PHP
  cat > "$T/html/console.php" <<'PHP'
<?php file_put_contents(getenv('T') . '/install.log', implode(' ', $_SERVER['argv']) . "\n", FILE_APPEND);
file_put_contents(getenv('T') . '/state', 'true'); exit(0);
PHP
  T=$T PHP_INI_SCAN_DIR= MYSQL_HOST=db MYSQL_DATABASE=nextcloud MYSQL_USER=u MYSQL_PASSWORD=p NEXTCLOUD_ADMIN_USER=admin \
    NEXTCLOUD_ADMIN_PASSWORD=pw NEXTCLOUD_TRUSTED_DOMAINS=nc.example.org sh "$T/run.sh" > "$T/out" 2>&1
  local rc=$? runs drops
  runs=$(cat "$T/install.log" 2>/dev/null | wc -l); drops=$(grep -c DROP "$T/sql.log" 2>/dev/null); drops=${drops:-0}
  if [ "$rc $runs $drops" = "$5 $6 $7" ]; then echo "ok $name"; else
    echo "FAIL $name: exit, installer runs, drops: want $5 $6 $7, got $rc $runs $drops"; sed 's/^/    /' "$T/out"; fail=1; fi
  # a refused instance keeps its config.php
  if [ "$6" = 0 ] && [ ! -e "$T/html/config/config.php" ]; then echo "FAIL $name: config.php moved"; fail=1; fi
}
sed -i "s#php $T/resume-install.php#php -d auto_prepend_file=$T/fake.php $T/resume-install.php#" "$T/resume-install.sh"
cp "$T/resume-install.sh" "$T/run.sh"
case_ installed true '{"oc_users":0}' "" 0 0 0
case_ interrupted false '{"oc_users":0,"oc_appconfig":0,"oc_filecache":0}' "" 0 1 3
case_ before-any-table false '{}' "" 0 1 0
case_ cache-directory false '{"oc_users":0}' appdata_oc1a2b3c 0 1 1
case_ other-user false '{"oc_users":1}' "" 1 0 0
case_ cron-has-run false '{"oc_users":0,"oc_appconfig":1}' "" 1 0 0
case_ user-files false '{"oc_users":0}' admin 1 0 0
case_ foreign-table false '{"wp_posts":0}' "" 1 0 0
exit $fail
