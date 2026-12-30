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
# FakeDb: the script's own queries run in SQLite, on the tables of the case
cat > "$T/fake.php" <<'PHP'
<?php
class FakeDb extends PDO {
    function __construct() {
        if (getenv('NODB')) throw new PDOException('refused');
        parent::__construct('sqlite:' . getenv('T') . '/db.sqlite');
        $this->setAttribute(PDO::ATTR_ERRMODE, PDO::ERRMODE_EXCEPTION);
    }
    function exec(string $q): int|false { return str_starts_with($q, 'SET ') ? 0 : parent::exec($q); }
    function query(string $q, ?int $m = null, mixed ...$a): PDOStatement|false {
        return parent::query($q === 'SHOW TABLES' ? "SELECT name FROM sqlite_master WHERE type = 'table'" : $q);
    }
}
PHP
cat > "$T/occ" <<'PHP'
<?php $t = getenv('T'); $d = json_decode(file_get_contents("$t/domains"), true);
if ($argv[1] === 'status') echo '{"installed":' . trim(file_get_contents("$t/state")) . '}';
if ($argv[1] === 'config:system:get') echo json_encode($d);
if ($argv[1] === 'config:system:set') { $d[(int) $argv[3]] = substr($argv[4], 8); file_put_contents("$t/domains", json_encode($d)); }
PHP
cat > "$T/console.php" <<'PHP'
<?php $t = getenv('T'); file_put_contents("$t/install.log", "run\n", FILE_APPEND);
if (getenv('INSTALLFAILS')) exit(1);
file_put_contents("$t/state", 'true'); exit(0);
PHP
sed -i "s#php $T/resume-install.php#php -d auto_prepend_file=$T/fake.php $T/resume-install.php#" "$T/resume-install.sh"
FRESH="CREATE TABLE oc_users(uid); INSERT INTO oc_users VALUES('admin');
CREATE TABLE oc_accounts(uid); CREATE TABLE oc_preferences(appid);
CREATE TABLE oc_appconfig(appid, configkey); INSERT INTO oc_appconfig VALUES('core','installedat');
CREATE TABLE oc_filecache(path); CREATE TABLE oc_share(id); CREATE TABLE oc_cards(id); CREATE TABLE oc_calendarobjects(id);"
fail=0
bad() { echo "FAIL $1"; sed 's/^/    /' "$T/out"; fail=1; }
prepare() { # <installed> <sql> <file in data>
  rm -rf "$T/html" "$T/db.sqlite" "$T/install.log"; mkdir -p "$T/html/config" "$T/html/data"
  cp "$T/occ" "$T/console.php" "$T/html/"; echo old > "$T/html/config/config.php"
  echo "$1" > "$T/state"; echo '["localhost"]' > "$T/domains"
  T=$T SQL=$2 php -r '$d = new PDO("sqlite:" . getenv("T") . "/db.sqlite"); $d->setAttribute(PDO::ATTR_ERRMODE, PDO::ERRMODE_EXCEPTION); if (getenv("SQL") !== "") $d->exec(getenv("SQL"));' || exit 1
  [ -z "$3" ] || mkdir "$T/html/data/$3"
  # as the image leaves it: not writable for the user the hook runs as
  : > "$T/html/nextcloud-init-sync.lock"; chmod 0444 "$T/html/nextcloud-init-sync.lock"
}
run() { # [VAR=value...]
  env T="$T" MYSQL_HOST=db MYSQL_DATABASE=nextcloud MYSQL_USER=u MYSQL_PASSWORD=p NEXTCLOUD_ADMIN_USER=admin \
    NEXTCLOUD_ADMIN_PASSWORD=pw "NEXTCLOUD_TRUSTED_DOMAINS=nc.example.org *" "$@" sh "$T/resume-install.sh" > "$T/out" 2>&1
}
tables() { T=$T php -r '$d = new PDO("sqlite:" . getenv("T") . "/db.sqlite"); echo $d->query("SELECT COUNT(*) FROM sqlite_master WHERE type = \"table\"")->fetchColumn();'; }
runs() { cat "$T/install.log" 2>/dev/null | wc -l | tr -d ' '; }
# check <name> <want exit> <want installer runs> <want tables left> <exit>
check() {
  local got="$5 $(runs) $(tables)"
  [ "$got" = "$2 $3 $4" ] || { bad "$1: exit, installer runs, tables: want $2 $3 $4, got $got"; return; }
  if [ "$3" = 0 ] && [ ! -e "$T/html/config/config.php" ]; then bad "$1: config.php moved"; return; fi
  echo "ok $1"
}
domains() { [ "$(cat "$T/domains")" = "$2" ] && echo "ok $1" || bad "$1: domains $(cat "$T/domains"), want $2"; }

prepare true "$FRESH" admin; run; check installed 0 0 8 $?
domains "installed: missing domains added, no file names" '["localhost","nc.example.org","*"]'
echo '{"0":"localhost","1":"mine.example.org","8":"nc.example.org"}' > "$T/domains"; run
domains "installed: own entries and index 9 stay" '{"0":"localhost","1":"mine.example.org","8":"nc.example.org","10":"*"}'
prepare false "$FRESH" ""; run; check interrupted 0 1 0 $?
domains "interrupted: domains set" '["localhost","nc.example.org","*"]'
prepare false "" ""; run; check before-any-table 0 1 0 $?
prepare false "CREATE TABLE oc_migrations(app);" ""; run; check partial-schema 0 1 0 $?
prepare false "$FRESH" appdata_oc1a2b3c; run; check cache-directory 0 1 0 $?
prepare false "$FRESH" ""; run INSTALLFAILS=1; check installer-fails 1 1 0 $?
run; check second-try 0 2 0 $?
prepare false "$FRESH" ""; run NODB=1; check no-database 1 0 8 $?
prepare false "$FRESH" ""; run MYSQL_HOST=; check no-mysql-settings 0 0 8 $?
used() { prepare false "$FRESH $2" "${3:-}"; run; check "used: $1" 1 0 "${4:-8}" $?; }
used other-user "INSERT INTO oc_users VALUES('alice');"
used sso-account "INSERT INTO oc_accounts VALUES('alice');"
used login "INSERT INTO oc_preferences VALUES('login');"
used cron-has-run "INSERT INTO oc_appconfig VALUES('core','lastcron');"
used stored-file "INSERT INTO oc_filecache VALUES('files/a.txt');"
used share "INSERT INTO oc_share VALUES(1);"
used contact "INSERT INTO oc_cards VALUES(1);"
used calendar "INSERT INTO oc_calendarobjects VALUES(1);"
used user-directory "" admin
used foreign-table "CREATE TABLE wp_posts(id);" "" 9
prepare false "CREATE TABLE oc_x_users(uid); CREATE TABLE oc_x_appconfig(appid);" ""; run; check "used: other-prefix" 1 0 2 $?
used other-prefix-next-to-ours "CREATE TABLE oc_x_appconfig(appid);" "" 9
# a resume killed while it dropped the tables: Nextcloud's own *_users tables are left
prepare false "CREATE TABLE oc_known_users(id); CREATE TABLE oc_ex_apps_users(id); CREATE TABLE oc_users(uid);" ""
run; check interrupted-drop 0 1 0 $?
prepare false "$FRESH" ""; rm -f "$T/html/nextcloud-init-sync.lock"; run; check no-lock-file 0 1 0 $?
prepare false "$FRESH" ""; chmod 0644 "$T/html/nextcloud-init-sync.lock"; run; check writable-lock 0 1 0 $?
[ $fail = 0 ] && echo "PASS nextcloud resume install"
exit $fail
