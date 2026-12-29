import importlib.util
import pathlib
import unittest
import urllib.error
from datetime import UTC, datetime, timedelta

SPEC = importlib.util.spec_from_file_location(
    "exporter", pathlib.Path(__file__).parent.parent / "charts/gitlab/files/gitlab-api-exporter.py")
exporter = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(exporter)

NOW = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)
PROJECT = {"id": 20, "path_with_namespace": "group/project", "default_branch": "main"}


class FakeApi:
    def __init__(self, routes, broken=()):
        self.routes, self.broken = routes, broken

    def get(self, path, **query):
        if path in self.broken:
            raise urllib.error.URLError("down")
        return self.routes.get(path, []), None

    def pages(self, path, **query):
        if path == "/projects/20/merge_requests" and path not in self.broken:
            return self.routes.get(path + ":" + query["state"], [])
        return self.get(path)[0]

    def total(self, path, **query):
        if path in self.broken:
            raise urllib.error.URLError("down")
        key = path + ":total:" + str(query.get("state") or query.get("source") or "")
        return self.routes.get(key)


def mr(iid, author, merger, merged_at="2026-10-31T10:00:00Z"):
    return {"iid": iid, "target_branch": "main", "merged_at": merged_at, "author": {"username": author},
            "merged_by": {"username": merger}}


def routes(**extra):
    base = {
        "/projects": [PROJECT],
        "/projects/20/merge_requests:merged": [mr(1, "a", "a"), mr(2, "a", "b"), mr(3, "a", "b", "2026-09-01T00:00:00Z")],
        "/projects/20/protected_branches": [{"name": "main", "allow_force_push": False,
                                             "push_access_levels": [{"access_level": 0}]}],
        "/projects/20/pipelines": [{"status": "running", "source": "push", "updated_at": "2026-11-01T11:00:00Z"},
                                   {"status": "failed", "source": "schedule", "updated_at": "2026-11-01T10:00:00Z"},
                                   {"status": "success", "source": "push", "updated_at": "2026-11-01T09:00:00Z"}],
        "/projects/20/pipeline_schedules": [{"id": 1, "description": "Confidence gate scan", "ref": "main", "active": True}],
        "/projects/20/pipeline_schedules/1/pipelines": [{"status": "running"}, {"status": "failed"}, {"status": "failed"},
                                                        {"status": "success"}],
    }  # fmt: skip
    base.update(extra)
    return base


def lines(text, name):
    return [ln for ln in text.splitlines() if ln.startswith(name + "{")]


class Collect(unittest.TestCase):
    def test_every_merge_in_the_window_carries_author_merger_and_self_merged(self):
        text = exporter.collect(FakeApi(routes()), "gitlab.example.org", 30, NOW)
        merges = lines(text, "gitlab_merges")
        self.assertEqual(len(merges), 2)
        self.assertIn('author="a",branch="main",gitlab_instance="gitlab.example.org",iid="2",merger="b",'
                      'repository="group/project",self_merged="false",tenant="group"', merges[1])  # fmt: skip
        self.assertIn('self_merged="true"', merges[0])

    def test_protection_and_the_default_branch_pipeline(self):
        text = exporter.collect(FakeApi(routes()), "gitlab.example.org", 30, NOW)
        self.assertTrue(lines(text, "gitlab_protected_branch_push_access_level")[0].endswith(" 0"))
        self.assertTrue(lines(text, "gitlab_default_branch_protected")[0].endswith(" 1"))
        # the running and the scheduled pipeline do not count
        self.assertTrue(lines(text, "gitlab_default_branch_pipeline_failed")[0].endswith(" 0"))

    def test_consecutive_failed_schedule_runs_are_counted(self):
        text = exporter.collect(FakeApi(routes()), "gitlab.example.org", 30, NOW)
        self.assertTrue(lines(text, "gitlab_pipeline_schedule_failed_in_row")[0].endswith(" 2"))

    def test_merge_request_and_pipeline_totals(self):
        api = FakeApi(routes(**{
            "/projects/20/merge_requests:total:all": 9, "/projects/20/merge_requests:total:merged": 4,
            "/projects/20/pipelines:total:push": 40, "/projects/20/pipelines:total:schedule": 3,
        }))  # fmt: skip
        text = exporter.collect(api, "gitlab.example.org", 30, NOW)
        self.assertTrue(lines(text, "gitlab_merge_requests_total")[0].endswith(" 9"))
        self.assertTrue(lines(text, "gitlab_merges_total")[0].endswith(" 4"))
        self.assertEqual(len(lines(text, "gitlab_pipelines_total")), 2)
        self.assertIn('source="push"', lines(text, "gitlab_pipelines_total")[0])

    def test_no_failed_read_drops_the_broken_checks(self):
        gate = [{"id": 1, "name": "confidence-gate", "status": "success", "description": "score 60/75, gate-broken: check-a"}]
        good = routes(**{"/projects/20/merge_requests:opened": [{"iid": n, "sha": f"s{n}", "updated_at": "2026-11-01T11:00:00Z"}
                                                                for n in (1, 2)],
                         "/projects/20/repository/commits/s1/statuses": gate,
                         "/projects/20/repository/commits/s2/statuses": gate})  # fmt: skip

        def broken(api, now=NOW, last=None):
            text = exporter.collect(api, "gitlab.example.org", 30, now, last)
            return ([ln.rsplit(" ", 1)[1] for ln in lines(text, "gitlab_merge_requests_gate_broken")],
                    lines(text, "gitlab_api_exporter_project_errors")[0].rsplit(" ", 1)[1])  # fmt: skip

        last = {}
        self.assertEqual(broken(FakeApi(good), last=last), (["2"], "0"))
        for path in ("merge_requests", "protected_branches", "pipelines", "pipeline_schedules", "jobs",
                     "repository/commits/s1/statuses"):  # fmt: skip
            with self.subTest(path):
                api = FakeApi(good, broken=(f"/projects/20/{path}",))
                self.assertEqual(broken(api, NOW + timedelta(minutes=5), dict(last)), (["2"], "1"))
        # the first collection has nothing to keep: the other merge request still counts
        api = FakeApi(good, broken=("/projects/20/repository/commits/s1/statuses",))
        self.assertEqual(broken(api), (["1"], "1"))
        # an old state is not kept for ever
        api = FakeApi(good, broken=("/projects/20/merge_requests",))
        self.assertEqual(broken(api, NOW + timedelta(hours=2), dict(last)), ([], "1"))

    def test_a_project_without_totals_headers_emits_no_counter_series(self):
        text = exporter.collect(FakeApi(routes()), "gitlab.example.org", 30, NOW)
        self.assertEqual(lines(text, "gitlab_merge_requests_total"), [])
        self.assertEqual(lines(text, "gitlab_pipelines_total"), [])

    def test_a_merge_request_with_both_verdicts_and_no_gate_status_is_unscored(self):
        open_mr = {"iid": 9, "sha": "s1", "updated_at": "2026-11-01T08:00:00Z"}
        statuses = [{"name": n, "status": "success", "finished_at": "2026-11-01T08:00:00Z"} for n in exporter.AI_CHECKS]
        api = FakeApi(routes(**{"/projects/20/merge_requests:opened": [open_mr],
                                "/projects/20/repository/commits/s1/statuses": statuses}))  # fmt: skip
        text = exporter.collect(api, "gitlab.example.org", 30, NOW)
        self.assertTrue(lines(text, "gitlab_merge_requests_unscored")[0].endswith(" 1"))
        scored = statuses + [{"name": "confidence-gate", "status": "failed"}]
        api.routes["/projects/20/repository/commits/s1/statuses"] = scored
        self.assertTrue(lines(exporter.collect(api, "gitlab.example.org", 30, NOW), "gitlab_merge_requests_unscored")[0].endswith(" 0"))

    def test_broken_checks_are_counted_per_check_from_the_newest_gate_status(self):
        heads = [{"iid": n, "sha": f"s{n}", "updated_at": "2026-11-01T11:00:00Z", "draft": n == 4} for n in range(1, 5)]

        def gate(number, text):
            return {"id": number, "name": "confidence-gate", "status": "success", "description": text}

        broken = "score 60/75, verdict: human review needed, gate-broken: check-a check-b, veto: check-c"
        api = FakeApi(routes(**{
            "/projects/20/merge_requests:opened": heads,
            "/projects/20/repository/commits/s1/statuses": [gate(1, broken)],
            # the older status named a broken check, the newest does not
            "/projects/20/repository/commits/s2/statuses": [gate(6, "score 85/75, verdict: merge"), gate(5, broken)],
            "/projects/20/repository/commits/s3/statuses": [gate(1, "score 70/75, verdict: human review needed, gate-broken: check-a")],
            # a draft is not scored; its status is of an earlier head state
            "/projects/20/repository/commits/s4/statuses": [gate(1, broken)],
        }))  # fmt: skip
        found = lines(exporter.collect(api, "gitlab.example.org", 30, NOW), "gitlab_merge_requests_gate_broken")
        self.assertEqual([(ln.split('check="')[1].split('"')[0], ln.rsplit(" ", 1)[1]) for ln in found], [("check-a", "2"), ("check-b", "1")])

    def test_a_head_without_both_verdicts_after_an_hour_or_with_an_unavailable_one_is_counted(self):
        heads = [{"iid": 1, "sha": "s1", "updated_at": "2026-11-01T11:00:00Z"},
                 {"iid": 2, "sha": "s2", "updated_at": "2026-11-01T11:00:00Z", "draft": True},
                 {"iid": 3, "sha": "s3", "updated_at": "2026-11-01T11:50:00Z"},
                 {"iid": 4, "sha": "s4", "updated_at": "2026-11-01T11:00:00Z"}]
        claude = {"name": "ai-review/claude", "status": "success", "description": "VERDICT: OK",
                  "created_at": "2026-11-01T10:00:00Z"}
        api = FakeApi(routes(**{
            "/projects/20/merge_requests:opened": heads,
            # an hour and more with one verdict, and a draft with an unavailable one
            "/projects/20/repository/commits/s1/statuses": [claude],
            "/projects/20/repository/commits/s2/statuses": [claude, dict(claude, name="ai-review/codex",
                                                                         description="VERDICT: unavailable")],
            # no status at all for 10 minutes is still on time
            "/projects/20/repository/commits/s3/statuses": [],
            "/projects/20/repository/commits/s3": {"committed_date": "2026-11-01T11:50:00Z"},
            "/projects/20/repository/commits/s4/statuses": [claude, dict(claude, name="ai-review/codex")],
        }))  # fmt: skip
        text = exporter.collect(api, "gitlab.example.org", 30, NOW)
        self.assertTrue(lines(text, "gitlab_merge_requests_without_verdict")[0].endswith(" 2"))

    def test_a_project_without_any_ai_status_has_no_hub_and_counts_nothing(self):
        api = FakeApi(routes(**{"/projects/20/merge_requests:opened": [{"iid": 1, "sha": "s1",
                                                                         "updated_at": "2026-11-01T11:00:00Z"}],
                                "/projects/20/repository/commits/s1/statuses": []}))  # fmt: skip
        text = exporter.collect(api, "gitlab.example.org", 30, NOW)
        self.assertTrue(lines(text, "gitlab_merge_requests_without_verdict")[0].endswith(" 0"))

    def test_waiting_jobs_are_counted_per_status_with_the_oldest_wait(self):
        jobs = [{"status": "pending", "queued_duration": 1800.4, "created_at": "2026-11-01T10:00:00Z"},
                {"status": "pending", "queued_duration": 60.0, "created_at": "2026-11-01T11:58:00Z"},
                {"status": "waiting_for_resource", "created_at": "2026-11-01T11:00:00Z"}]
        text = exporter.collect(FakeApi(routes(**{"/projects/20/jobs": jobs})), "gitlab.example.org", 30, NOW)
        waiting = {ln.split('status="')[1].split('"')[0]: ln.rsplit(" ", 1)[1] for ln in lines(text, "gitlab_jobs_waiting")}
        self.assertEqual(waiting, {"pending": "2", "waiting_for_resource": "1"})
        self.assertTrue(lines(text, "gitlab_jobs_oldest_waiting_seconds")[0].endswith(" 3600"))

    def test_a_broken_project_is_counted_and_the_rest_still_served(self):
        other = {"id": 21, "path_with_namespace": "group/other", "default_branch": "main"}
        api = FakeApi(routes(**{"/projects": [other, PROJECT]}), broken=("/projects/21/pipelines",))
        text = exporter.collect(api, "gitlab.example.org", 30, NOW)
        self.assertTrue(lines(text, "gitlab_api_exporter_project_errors")[0].endswith(" 1"))
        self.assertEqual(len(lines(text, "gitlab_merges")), 2)

    def test_only_http_urls_are_read(self):
        with self.assertRaises(ValueError):
            exporter.Api("file:///etc/passwd", "t")
        self.assertEqual(exporter.Api("http://gitlab:8181/", "t").url, "http://gitlab:8181/api/v4")

    def test_label_values_are_escaped(self):
        m = exporter.Metrics()
        m.add("x", "h", {"description": 'a "b"\\c'}, 1)
        self.assertIn('description="a \\"b\\"\\\\c"', m.text())


if __name__ == "__main__":
    unittest.main()
