"""Rebinding of charts/airbyte/files/configure.py: a source bound to another definition than
declared is parked with its connections and created again on the declared definition."""
import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "charts/airbyte/files"))
spec = importlib.util.spec_from_file_location("airbyte_configure", os.path.join(ROOT, "charts/airbyte/files/configure.py"))
configure = importlib.util.module_from_spec(spec)
spec.loader.exec_module(configure)

WS = "ws-1"
DECLARED = "def-new"


class FakeAirbyte:
    """In-memory stand-in for the parts of the Airbyte API that configure.py calls."""

    def __init__(self, source_definition):
        self.calls = []
        self.sources = {"src-old": {"sourceId": "src-old", "name": "odoo", "definitionId": source_definition,
                                    "workspaceId": WS}}
        self.destinations = {"dst-1": {"destinationId": "dst-1", "name": "warehouse", "definitionId": "def-ch",
                                       "workspaceId": WS}}
        self.connections = {"con-old": {"connectionId": "con-old", "name": "odoo-to-warehouse",
                                        "sourceId": "src-old", "destinationId": "dst-1", "status": "active"}}

    def token(self):
        return "t"

    def pages(self, path, key="data", **params):
        if path == "/workspaces":
            return iter([{"workspaceId": WS, "name": "default"}])
        if path.endswith("/definitions/declarative_sources"):
            return iter([{"id": DECLARED, "name": "Odoo KPI"}])
        table = {"/sources": self.sources, "/destinations": self.destinations, "/connections": self.connections}[path]
        return iter([dict(v) for v in table.values()])

    def internal(self, path, body):
        if path == "/source_definitions/list_for_workspace":
            return {"sourceDefinitions": []}
        return {"destinationDefinitions": [{"name": "ClickHouse", "destinationDefinitionId": "def-ch",
                                            "dockerImageTag": "1"}]}

    def public(self, method, path, body=None):
        self.calls.append((method, path, body))
        kind, _, oid = path.strip("/").partition("/")
        table = {"sources": self.sources, "destinations": self.destinations, "connections": self.connections}.get(kind)
        if method == "PATCH":
            table[oid].update(body)
            return table[oid]
        if method == "POST" and table is not None:
            new = f"{kind}-{len(table) + 1}"
            idkey = {"sources": "sourceId", "destinations": "destinationId", "connections": "connectionId"}[kind]
            table[new] = {**body, idkey: new}
            return table[new]
        return {}


SPEC = {
    "declarativeSources": [{"name": "Odoo KPI", "manifest": {"version": "6"}}],
    "destinations": [{"name": "warehouse", "definition": "ClickHouse", "configuration": {}}],
    "sources": [{"name": "odoo", "definition": "Odoo KPI", "configuration": {"url": "https://odoo"}}],
    "connections": [{"name": "odoo-to-warehouse", "source": "odoo", "destination": "warehouse",
                     "streams": ["crm_lead", "res_users"]}],
}


def run(fake):
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
        json.dump(SPEC, f)
    os.environ["CONFIG_FILE"] = f.name
    configure.Airbyte = lambda: fake
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out), self_exit() as code:
            configure.main()
    finally:
        os.unlink(f.name)
    return code[0], out.getvalue()


@contextlib.contextmanager
def self_exit():
    code = [None]
    try:
        yield code
    except SystemExit as err:
        code[0] = err.code


class Rebind(unittest.TestCase):
    def test_source_on_other_definition_is_parked_and_created_again(self):
        fake = FakeAirbyte(source_definition="def-old")
        code, out = run(fake)
        self.assertEqual(code, 0, out)
        old = fake.sources["src-old"]
        self.assertEqual(old["name"], "odoo-stale-definition")
        self.assertEqual(fake.connections["con-old"]["name"], "odoo-to-warehouse-stale-definition")
        self.assertEqual(fake.connections["con-old"]["status"], "inactive")
        new = [s for s in fake.sources.values() if s["name"] == "odoo"]
        self.assertEqual(len(new), 1)
        self.assertEqual(new[0]["definitionId"], DECLARED)
        con = [c for c in fake.connections.values() if c["name"] == "odoo-to-warehouse"]
        self.assertEqual(len(con), 1)
        self.assertEqual(con[0]["sourceId"], new[0]["sourceId"])
        self.assertEqual([s["name"] for s in con[0]["configurations"]["streams"]], ["crm_lead", "res_users"])

    def test_source_on_declared_definition_is_updated_in_place(self):
        fake = FakeAirbyte(source_definition=DECLARED)
        code, out = run(fake)
        self.assertEqual(code, 0, out)
        self.assertEqual(fake.sources["src-old"]["name"], "odoo")
        self.assertEqual(len(fake.sources), 1)
        self.assertEqual(fake.connections["con-old"]["status"], "active")
        self.assertNotIn("parked", out)

    def test_parked_source_is_not_parked_twice(self):
        fake = FakeAirbyte(source_definition="def-old")
        run(fake)
        calls = len([c for c in fake.calls if c[0] == "PATCH" and "stale" in json.dumps(c[2])])
        run(fake)
        again = len([c for c in fake.calls if c[0] == "PATCH" and "stale" in json.dumps(c[2])])
        self.assertEqual(calls, again)


if __name__ == "__main__":
    unittest.main()
