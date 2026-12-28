#!/usr/bin/env python3
"""Show the icon of an installed MCP server's settings on its card.

Agent Canvas only draws a logo for an installed server whose URL equals a Library
entry, and its settings mapper drops the server's icon. Servers behind the token
proxy never match. This keeps the icon in the mapper and lets the card fall back to
it. Fails the build when the frontend no longer has the expected shape.

The server marks /assets/ immutable, so a browser that cached an upstream bundle
keeps it under its upstream name. Every patched bundle, and every bundle or page
that names one of them, gets a new name and all references follow.
"""
import base64
import glob
import hashlib
import os
import re
import sys

ASSETS = sys.argv[1] if len(sys.argv) > 1 else "/opt/agent-canvas/frontend/assets"
PATCHED: list[str] = []


def patch(what: str, fix, want: int) -> None:
    """fix in the one bundle that has the code: releases move it between bundles."""
    found = []
    for path in sorted(glob.glob(f"{ASSETS}/*.js")):
        with open(path, encoding="utf-8") as f:
            out, count = fix(f.read())
        if count:
            found.append((path, out, count))
    if len(found) != 1 or found[0][2] != want:
        sys.exit(f"patch-mcp-icons: {what}: expected {want} changes in one bundle, "
                 f"found {[(os.path.basename(p), n) for p, _, n in found]}")
    path, out, count = found[0]
    with open(path, "w", encoding="utf-8") as f:
        f.write(out)
    if path not in PATCHED:
        PATCHED.append(path)
    print(f"patch-mcp-icons: {what}: {path}: {count} changes")


def ref(name: str) -> re.Pattern:
    return re.compile(rf"(?<![A-Za-z0-9_~.-]){re.escape(name)}(?![A-Za-z0-9_~-])")


def rename(patched: list[str]) -> None:
    """New names for the patched bundles and, transitively, every asset naming one."""
    pages = sorted(glob.glob(f"{ASSETS}/*.js") + glob.glob(f"{ASSETS}/*.css") +
                   glob.glob(f"{os.path.dirname(ASSETS)}/*.html"))
    text = {p: open(p, encoding="utf-8").read() for p in pages}
    seed = hashlib.sha256("".join(text[p] for p in sorted(patched)).encode()).digest()
    moved = set(patched)
    while True:
        names = [os.path.basename(p) for p in moved]
        more = {p for p in pages if p not in moved and p.startswith(ASSETS + "/")
                and any(ref(n).search(text[p]) for n in names)}
        if not more:
            break
        moved |= more
    new = {}
    for p in sorted(moved):
        base = os.path.basename(p)
        stem, ext = os.path.splitext(base)
        tag = base64.urlsafe_b64encode(hashlib.sha256(seed + base.encode()).digest())[:8].decode()
        new[base] = re.sub(r"-[A-Za-z0-9_-]{8}$", "", stem) + "-" + tag + ext
    for p in pages:
        out = text[p]
        for old, name in new.items():
            out = ref(old).sub(name, out)
        if out != text[p]:
            open(p, "w", encoding="utf-8").write(out)
    for p in sorted(moved):
        os.rename(p, os.path.join(ASSETS, new[os.path.basename(p)]))
    final = glob.glob(f"{ASSETS}/*") + glob.glob(f"{os.path.dirname(ASSETS)}/*.html")
    left = {n for f in final if f.endswith((".js", ".css", ".html"))
            for n in new if ref(n).search(open(f, encoding="utf-8").read())}
    if left:
        sys.exit(f"patch-mcp-icons: old names still referenced: {sorted(left)}")
    print(f"patch-mcp-icons: {len(new)} assets renamed")


def mapper(src: str):
    # ([id,config])=>...{id:id,type:...,name:id,...}: add icon:config.icon to both shapes
    for m in re.finditer(r"Object\.entries\(\w+\)\.map\(\(\[(\w+),(\w+)\]\)=>", src):
        key, conf = m.groups()
        body = src[m.end():m.end() + 600]
        if not body.startswith(f"{conf}.transport===`stdio`?"):
            continue
        out, count = re.subn(rf"name:{key},", f"name:{key},icon:{conf}.icon??void 0,", body)
        return src[:m.end()] + out + src[m.end() + 600:], count
    return src, 0


def card(src: str):
    # the installed card: entry is the matched Library entry, else the server's icon
    m = re.search(r"function \w+\(\{server:(\w+),onEdit:\w+,onToggleEnabled", src)
    if not m:
        return src, 0
    srv = m.group(1)
    out, count = re.subn(r"(\(0,\w+\.jsx\)\(\w+,\{entry:)(\w+)(,fallback:)",
                         rf"\1\2??({srv}.icon?{{name:{srv}.name,logoUrl:{srv}.icon}}:void 0)\3",
                         src[m.start():], count=1)
    return src[:m.start()] + out, count


if __name__ == "__main__":
    patch("settings mapper", mapper, 2)
    patch("installed card", card, 1)
    rename(PATCHED)
