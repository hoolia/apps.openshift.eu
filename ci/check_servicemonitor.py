"""Fail a render whose ServiceMonitor selector never matches its Service.

ArgoCD rewrites app.kubernetes.io/instance in the top-level metadata labels
of every tracked resource (the nextcloud 0.20.2 tenant chart scraped no
redis_exporter for this reason), so a selector that names it can never
select its Service from an ArgoCD-managed release. Also fail a selector
that matches no Service of the render at all.
"""
import sys

import yaml


def main() -> int:
    docs = [d for d in yaml.safe_load_all(sys.stdin) if d]
    services = [d for d in docs if d.get("kind") == "Service"]
    fail = 0
    for m in (d for d in docs if d.get("kind") == "ServiceMonitor"):
        name = m["metadata"]["name"]
        sel = (m.get("spec") or {}).get("selector", {}).get("matchLabels") or {}
        if "app.kubernetes.io/instance" in sel:
            print(f"{name}: selector matches app.kubernetes.io/instance, which ArgoCD rewrites on the Service")
            fail = 1
        if not any(all((s.get("metadata", {}).get("labels") or {}).get(k) == v for k, v in sel.items()) for s in services):
            print(f"{name}: selector {sel} matches no Service of this render")
            fail = 1
            continue
        hits = [s["metadata"]["name"] for s in services
                if all((s.get("metadata", {}).get("labels") or {}).get(k) == v for k, v in sel.items())]
        if len(hits) > 1:
            print(f"{name}: selector {sel} matches more than one Service: {hits}")
            fail = 1
    return fail


if __name__ == "__main__":
    sys.exit(main())
