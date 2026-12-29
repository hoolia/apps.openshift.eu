"""Prometheus exporter for GitLab API data: merge requests, branch protection, pipelines, waiting jobs, review verdicts.

Reads the GitLab API with a read-only token (Reporter, read_api) and serves the
metrics of its last collection on /metrics. Python standard library only.
"""

import json
import os
import threading
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TIMEOUT = 30
AI_CHECKS = ("ai-review/claude", "ai-review/codex")
GATE = "confidence-gate"
# the gate scores a head within minutes of both AI verdicts; dormant merge requests are left alone
UNSCORED_AFTER = timedelta(hours=2)
# the hub reviews a new head within minutes; an hour without both verdicts is a stuck review
VERDICT_AFTER = timedelta(hours=1)
UNAVAILABLE = "VERDICT: unavailable"
# the gate names the checks of its own that gave no result, before the next comma
BROKEN = re.compile(r"gate-broken: ([^,]+)")
DORMANT = timedelta(days=14)
# how long a merge request keeps its last known state while GitLab does not answer
KEEP = timedelta(hours=1)
# URLError and HTTPError are OSError
ERRORS = (OSError, ValueError, KeyError)
FINAL = ("success", "failed", "canceled")
WAITING = ("pending", "waiting_for_resource")


def parse_time(value):
    return datetime.fromisoformat(value) if value else None


class Api:
    def __init__(self, url, token):
        if urllib.parse.urlsplit(url).scheme not in ("http", "https"):
            raise ValueError(f"GITLAB_URL must be http or https: {url}")
        self.url = url.rstrip("/") + "/api/v4"
        self.token = token

    def _request(self, path, query):
        url = self.url + path + ("?" + urllib.parse.urlencode(query, doseq=True) if query else "")
        request = urllib.request.Request(url, headers={"PRIVATE-TOKEN": self.token})
        # the scheme is checked in __init__
        return urllib.request.urlopen(request, timeout=TIMEOUT)  # nosec B310

    def get(self, path, **query):
        with self._request(path, query) as response:
            return json.loads(response.read()), response.headers.get("X-Next-Page")

    def total(self, path, **query):
        """X-Total of a paginated endpoint, read from a one-item request; None when the header is absent."""
        with self._request(path, dict(query, per_page=1)) as response:
            total = response.headers.get("X-Total")
        return int(total) if total else None

    def pages(self, path, **query):
        page, items = "1", []
        while page:
            body, page = self.get(path, per_page=100, page=page, **query)
            items += body
        return items


def _escape(value):
    return str(value).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


class Metrics:
    """Prometheus text format, one HELP and TYPE per metric."""

    def __init__(self):
        self.series = {}

    def add(self, name, help_text, labels, value):
        self.series.setdefault(name, (help_text, []))[1].append((labels, value))

    def text(self):
        out = []
        for name, (help_text, rows) in sorted(self.series.items()):
            out += [f"# HELP {name} {help_text}", f"# TYPE {name} gauge"]
            for labels, value in rows:
                pairs = ",".join(f'{k}="{_escape(v)}"' for k, v in sorted(labels.items()))
                out.append(f"{name}{{{pairs}}} {value}")
        return "\n".join(out) + "\n"


def merges(api, pid, labels, metrics, cutoff):
    for mr in api.pages(f"/projects/{pid}/merge_requests", state="merged", updated_after=cutoff.isoformat()):
        merged_at = parse_time(mr.get("merged_at"))
        if merged_at is None or merged_at < cutoff:
            continue
        author = (mr.get("author") or {}).get("username", "")
        merger = (mr.get("merged_by") or mr.get("merge_user") or {}).get("username", "")
        metrics.add("gitlab_merges", "Merge time of a merge request merged in the lookback window, by author and merger",
                    dict(labels, branch=mr.get("target_branch", ""), iid=mr["iid"], author=author, merger=merger,
                         self_merged=str(author == merger).lower()), int(merged_at.timestamp()))


def merge_request_totals(api, pid, labels, metrics):
    created = api.total(f"/projects/{pid}/merge_requests", state="all")
    if created is not None:
        metrics.add("gitlab_merge_requests_total", "All-time number of merge requests created in the project",
                    labels, created)
    merged = api.total(f"/projects/{pid}/merge_requests", state="merged")
    if merged is not None:
        metrics.add("gitlab_merges_total", "All-time number of merge requests merged in the project", labels, merged)


# sources the pipelines endpoint reports; a run with another source is not in the totals
SOURCES = ("push", "merge_request_event", "schedule", "web", "api", "trigger", "external",
           "pipeline", "external_pull_request_event")


def pipeline_totals(api, pid, labels, metrics):
    for source in SOURCES:
        runs = api.total(f"/projects/{pid}/pipelines", source=source)
        if runs:
            metrics.add("gitlab_pipelines_total", "All-time number of pipeline runs triggered by the source",
                        dict(labels, source=source), runs)


def protection(api, pid, labels, metrics, default):
    protected = api.pages(f"/projects/{pid}/protected_branches")
    for branch in protected:
        push = [a.get("access_level", 0) for a in branch.get("push_access_levels") or []]
        b = dict(labels, branch=branch["name"])
        metrics.add("gitlab_protected_branch_allow_force_push", "1 when force push is allowed on a protected branch",
                    b, int(bool(branch.get("allow_force_push"))))
        metrics.add("gitlab_protected_branch_push_access_level",
                    "Lowest role allowed to push to a protected branch: 0 no one, 30 Developer, 40 Maintainer",
                    b, min(push) if push else 0)
    if default:
        metrics.add("gitlab_default_branch_protected", "1 when the default branch is protected",
                    dict(labels, branch=default), int(any(b["name"] == default for b in protected)))


def default_branch_pipeline(api, pid, labels, metrics, default):
    pipelines, _ = api.get(f"/projects/{pid}/pipelines", ref=default, per_page=20)
    finished = [p for p in pipelines if p.get("status") in FINAL and p.get("source") != "schedule"]
    if not finished:
        return
    last, b = finished[0], dict(labels, branch=default)
    metrics.add("gitlab_default_branch_pipeline_failed", "1 when the latest finished pipeline of the default branch failed",
                b, int(last["status"] == "failed"))
    metrics.add("gitlab_default_branch_pipeline_timestamp_seconds", "Update time of that pipeline",
                b, int(parse_time(last["updated_at"]).timestamp()))


def failed_in_row(runs):
    failed = 0
    for run in (r for r in runs if r.get("status") in FINAL):
        if run["status"] != "failed":
            break
        failed += 1
    return failed


def schedules(api, pid, labels, metrics):
    for schedule in api.pages(f"/projects/{pid}/pipeline_schedules"):
        s = dict(labels, schedule=schedule["id"], description=schedule.get("description", ""), ref=schedule.get("ref", ""))
        metrics.add("gitlab_pipeline_schedule_active", "1 when a pipeline schedule is active", s, int(bool(schedule.get("active"))))
        runs, _ = api.get(f"/projects/{pid}/pipeline_schedules/{schedule['id']}/pipelines", sort="desc", per_page=10)
        metrics.add("gitlab_pipeline_schedule_failed_in_row", "Consecutive failed pipelines of a schedule, newest first",
                    s, failed_in_row(runs))


def waits_for_gate(statuses, now):
    names = {s["name"]: s for s in statuses}
    ai = [names[n] for n in AI_CHECKS if n in names and names[n].get("status") in FINAL]
    if len(ai) < len(AI_CHECKS) or GATE in names:
        return False
    done = max(parse_time(s.get("finished_at") or s.get("created_at")) for s in ai)
    return now - done > UNSCORED_AFTER


def lacks_verdict(api, pid, sha, statuses, now):
    """A head that has gone VERDICT_AFTER without both AI verdicts, or with an unavailable one."""
    names = {s["name"]: s for s in statuses}
    ai = [names[n] for n in AI_CHECKS if n in names and names[n].get("status") in FINAL]
    if any((s.get("description") or "").startswith(UNAVAILABLE) for s in ai):
        return True
    if len(ai) == len(AI_CHECKS):
        return False
    since = head_since(api, pid, sha, statuses)
    return since is not None and now - since > VERDICT_AFTER


def head_since(api, pid, sha, statuses):
    """When the head arrived: its first status, else its commit time."""
    times = [parse_time(s.get("created_at")) for s in statuses if s.get("created_at")]
    if times:
        return min(times)
    commit, _ = api.get(f"/projects/{pid}/repository/commits/{sha}")
    return parse_time(commit.get("committed_date") or commit.get("created_at"))


def broken_checks(statuses):
    """The checks the newest confidence-gate status of a head names as broken."""
    gate = max((s for s in statuses if s["name"] == GATE), key=lambda s: s.get("id") or 0, default={})
    found = BROKEN.search(gate.get("description") or "")
    return set(found.group(1).split()) if found else set()


def open_heads(api, pid, now, last):
    """({(iid, sha): (read at, draft, statuses)}, first error) of the open merge requests.

    A failed read keeps what was read there up to KEEP ago.
    """
    known = {head: kept for head, kept in last.get(pid, {}).items() if now - kept[0] <= KEEP}
    try:
        mrs = api.pages(f"/projects/{pid}/merge_requests", state="opened")
    except ERRORS as error:
        return known, error
    heads, failed = {}, None
    for mr in mrs:
        if now - (parse_time(mr.get("updated_at")) or now) > DORMANT:
            continue
        head = (mr["iid"], mr["sha"])
        try:
            statuses, _ = api.get(f"/projects/{pid}/repository/commits/{mr['sha']}/statuses", all="true", per_page=100)
            heads[head] = (now, bool(mr.get("draft")), statuses)
        except ERRORS as error:
            failed = failed or error
            if head in known:
                heads[head] = known[head]
    return heads, failed


def unscored(api, pid, labels, metrics, now, last):
    heads, failed = open_heads(api, pid, now, last)
    last[pid] = heads
    if failed and not heads:
        raise failed
    ready = [statuses for _, draft, statuses in heads.values() if not draft]
    metrics.add("gitlab_merge_requests_unscored",
                "Open merge requests with both AI verdicts for over 2 hours and no confidence-gate status",
                labels, sum(waits_for_gate(statuses, now) for statuses in ready))
    broken = [check for statuses in ready for check in broken_checks(statuses)]
    for check in sorted(set(broken)):
        metrics.add("gitlab_merge_requests_gate_broken",
                    "Open merge requests whose confidence-gate status names this check as broken",
                    dict(labels, check=check), broken.count(check))
    # a project counts as reviewed once any open head carries an AI status; others have no hub
    reviewed = any(s["name"] in AI_CHECKS for _, _, statuses in heads.values() for s in statuses)
    stuck = sum(lacks_verdict(api, pid, sha, statuses, now) for (_, sha), (_, _, statuses) in heads.items()) if reviewed else 0
    metrics.add("gitlab_merge_requests_without_verdict",
                "Open merge requests whose head has gone 1 hour without both AI verdicts, or has an unavailable one",
                labels, stuck)
    if failed:
        raise failed


def waiting_jobs(api, pid, labels, metrics, now):
    jobs = api.pages(f"/projects/{pid}/jobs", **{"scope[]": list(WAITING)})
    for status in WAITING:
        metrics.add("gitlab_jobs_waiting", "CI jobs that wait for a runner or a resource group",
                    dict(labels, status=status), sum(1 for j in jobs if j.get("status") == status))
    ages = [j["queued_duration"] if isinstance(j.get("queued_duration"), (int, float))
            else (now - parse_time(j["created_at"])).total_seconds() for j in jobs if j.get("created_at")]  # fmt: skip
    metrics.add("gitlab_jobs_oldest_waiting_seconds", "Seconds the oldest waiting CI job has waited, 0 when none",
                labels, int(max(ages, default=0)))


def collect_project(api, project, base, metrics, now, merge_days, last):
    """Every part of one project; returns the errors, so that a failed read loses its own part only."""
    pid, repository = project["id"], project["path_with_namespace"]
    labels = dict(base, tenant=repository.split("/", 1)[0], repository=repository)
    default = project.get("default_branch")
    parts = [(unscored, now, last), (merges, now - timedelta(days=merge_days)), (merge_request_totals,),
             (protection, default), (pipeline_totals,), (schedules,), (waiting_jobs, now)]  # fmt: skip
    if default:
        parts.append((default_branch_pipeline, default))
    errors = []
    for part, *args in parts:
        try:
            part(api, pid, labels, metrics, *args)
        except ERRORS as error:
            errors.append(f"{part.__name__}: {error}")
    return errors


def collect(api, instance, merge_days, now=None, last=None):
    """One collection as Prometheus text; last carries the merge request states to the next one."""
    now, last = now or datetime.now(UTC), {} if last is None else last
    metrics, base, failed = Metrics(), {"gitlab_instance": instance}, 0
    projects = api.pages("/projects", membership="true", archived="false", simple="true")
    for project in projects:
        errors = collect_project(api, project, base, metrics, now, merge_days, last)
        failed += bool(errors)
        for error in errors:
            print(f"{project.get('path_with_namespace')}: {error}", flush=True)
    metrics.add("gitlab_api_exporter_projects", "Projects the token reads", base, len(projects))
    metrics.add("gitlab_api_exporter_project_errors", "Projects with a failed read in the last run", base, failed)
    metrics.add("gitlab_api_exporter_last_success_timestamp_seconds", "End of the last completed collection",
                base, int(time.time()))  # fmt: skip
    return metrics.text()


class State:
    text = "# no collection yet\n"


def serve(port):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = State.text.encode() if self.path == "/metrics" else b"ok\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            # every scrape would print a line; the collection logs its own errors
            return

    ThreadingHTTPServer(("", port), Handler).serve_forever()


def main():
    url = os.environ.get("GITLAB_URL", "https://code.grn.cloud")
    api = Api(url, os.environ["GITLAB_TOKEN"])
    instance = os.environ.get("GITLAB_INSTANCE") or urllib.parse.urlsplit(url).hostname
    interval, days = int(os.environ.get("INTERVAL_SECONDS", "300")), int(os.environ.get("MERGE_DAYS", "30"))
    threading.Thread(target=serve, args=(int(os.environ.get("PORT", "9169")),), daemon=True).start()
    last = {}
    while True:
        started = time.monotonic()
        try:
            State.text = collect(api, instance, days, last=last)
        except (OSError, ValueError) as error:
            # the last good collection stays served; its timestamp shows the age
            print(f"collection failed: {error}", flush=True)
        time.sleep(max(30, interval - (time.monotonic() - started)))


if __name__ == "__main__":
    main()
