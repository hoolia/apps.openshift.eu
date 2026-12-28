#!/usr/bin/env python3
"""Write the chart's model and MCP defaults into the agent-server settings.

Runs as the postStart hook once per change of those values (SEED_HASH); a later
edit in the UI is kept until the values change again. SEED_LLM is a JSON llm
diff, SEED_MCP a JSON map of server name to MCP server settings, where passEnv
names pod environment variables to hand to a stdio server. With gatewayModels,
profiles for new gateway models are added on every start; without a model, the
first gateway model named in preferredModels becomes the default. modelProfileDefaults
adds settings for the profiles of one model, by its name after the last "/". SEED_CONDENSER
is written into the settings and every OpenHands agent profile once per change
of its own value. On every start GIT_REPOSITORIES_DIR becomes a workspace parent, whose
repositories the new-conversation picker lists, and each URL in GIT_REPOSITORIES that is
not there yet is cloned into it. Always exits 0 so a failed seed never kills the container.

A model name that ends in "-*" (claude-opus-*) is the newest version of that family the
gateway lists. With --watch the script runs as a sidecar and repeats the model part every
MODELS_INTERVAL seconds, so a new gateway model needs no pod restart.
"""
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

API = "http://127.0.0.1:18000"
STATE = os.path.join(os.environ.get("HOME", "/tmp"), ".openhands", "agent-canvas")
# llm.profileDefaults and llm.modelProfileDefaults, filled from SEED_LLM in main
DEFAULTS: dict = {}
MODEL_DEFAULTS: dict = {}
# max_input_tokens per model name after the last "/", from the gateway's context windows
# (llm.contextShare), filled in main
CONTEXT: dict = {}
# true when llm.contextShare is set and the gateway did not list its models
CONTEXT_MISSING = False
# tries and seconds between them while the gateway does not answer
GATEWAY_TRIES = 30
GATEWAY_DELAY = 2
# Claude Code reads these for its model aliases opus, sonnet and haiku
ALIASES = {"ANTHROPIC_DEFAULT_OPUS_MODEL": "claude-opus-*",
           "ANTHROPIC_DEFAULT_SONNET_MODEL": "claude-sonnet-*",
           "ANTHROPIC_DEFAULT_HAIKU_MODEL": "claude-haiku-*"}
MARKER = os.path.join(STATE, ".seeded-" + os.environ.get("SEED_HASH", "none"))


def defaults_for(model: str | None) -> dict:
    """The gateway's input limit of the model, profileDefaults over it and the
    modelProfileDefaults of the model over both."""
    name = (model or "").rsplit("/", 1)[-1]
    limit = {"max_input_tokens": CONTEXT[name]} if name in CONTEXT else {}
    return {**limit, **DEFAULTS, **MODEL_DEFAULTS.get(name, {})}


def request(method: str, path: str, body: dict | None = None) -> tuple[int, object]:
    req = urllib.request.Request(
        API + path, method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={"X-Session-API-Key": os.environ.get("LOCAL_BACKEND_API_KEY", ""),
                 "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read()
            return resp.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as err:
        return err.code, None
    except (OSError, ValueError):
        return 0, None


def call(method: str, path: str, body: dict | None = None) -> int:
    return request(method, path, body)[0]


def seed_connection(llm: dict, conn: dict, models: list[str]) -> bool:
    """Provider connection the LLM settings page lists, one profile per model on it."""
    status, conns = request("GET", "/api/llm/provider-connections")
    if status != 200:
        return False
    body = {"display_name": conn["display_name"], "provider": conn["provider"],
            "base_url": llm["base_url"], "api_key": llm["api_key"]}
    found = [c for c in conns or [] if c.get("display_name") == conn["display_name"]]
    if found:
        status = call("PATCH", f"/api/llm/provider-connections/{found[0]['id']}", body)
    else:
        status = call("POST", "/api/llm/provider-connections", body)
    status, conns = request("GET", "/api/llm/provider-connections")
    found = [c for c in conns or [] if c.get("display_name") == conn["display_name"]]
    if not found:
        print("seed: provider connection not written", file=sys.stderr)
        return False
    conn_id = found[0]["id"]
    ok = True
    names = {}
    for model in dict.fromkeys([llm.get("model"), *models]):
        if not model:
            continue
        # profile names are path segments; the model keeps its gateway prefix
        names[model] = model.rsplit("/", 1)[-1]
        if call("POST", f"/api/profiles/{names[model]}",
                {"llm": {**defaults_for(model), "model": model, "provider_connection_id": conn_id},
                 "include_secrets": False}) not in (200, 201):
            print(f"seed: profile {names[model]} not written", file=sys.stderr)
            ok = False
    if llm.get("model") in names:
        if call("POST", f"/api/profiles/{names[llm['model']]}/activate") != 200:
            ok = False
    # the agent-server turns the plain llm settings into a profile "default" without a
    # connection; the connection's profiles replace it
    status, listing = request("GET", "/api/profiles")
    active = (listing or {}).get("active_profile")
    for prof in (listing or {}).get("profiles", []):
        if (prof.get("name") == "default" and not prof.get("provider_connection_id")
                and prof.get("base_url") == llm["base_url"] and active and active != "default"):
            # agent profiles that use it move to the active one, or the delete is refused
            status, agents = request("GET", "/api/agent-profiles")
            for agent in (agents or {}).get("profiles", []):
                if agent.get("llm_profile_ref") != "default":
                    continue
                status, detail = request("GET", f"/api/agent-profiles/{agent['name']}")
                body = (detail or {}).get("profile")
                if not body or call("POST", f"/api/agent-profiles/{agent['name']}",
                                    {**body, "llm_profile_ref": active}) not in (200, 201):
                    print(f"seed: agent profile {agent['name']} not moved to {active}",
                          file=sys.stderr)
            if call("DELETE", "/api/profiles/default") not in (200, 204):
                print("seed: profile default not removed", file=sys.stderr)
    return ok


def repair_agent_llm_refs() -> None:
    """OpenHands agent profiles whose LLM profile does not exist use the active one.

    The agent-server seeds agent profile "default" on its first start, before this
    script wrote a model, with a reference to an LLM profile "default" it never saves;
    a conversation of that agent profile is then refused.
    """
    status, listing = request("GET", "/api/profiles")
    if status != 200:
        return
    active = (listing or {}).get("active_profile")
    names = {p.get("name") for p in (listing or {}).get("profiles", [])}
    if not active or active not in names:
        return
    status, agents = request("GET", "/api/agent-profiles")
    for agent in (agents or {}).get("profiles", []):
        if agent.get("agent_kind") != "openhands" or agent.get("llm_profile_ref") in names:
            continue
        status, detail = request("GET", f"/api/agent-profiles/{agent['name']}")
        body = (detail or {}).get("profile")
        if not body or call("POST", f"/api/agent-profiles/{agent['name']}",
                            {**body, "llm_profile_ref": active}) not in (200, 201):
            print(f"seed: agent profile {agent['name']} not moved to {active}", file=sys.stderr)


def gateway_listing(llm: dict) -> list[dict] | None:
    """The model entries the gateway lists at /v1/models, None when it does not answer.

    The gateway is reached through the token proxy, which may still be starting: a
    failed request is tried again GATEWAY_TRIES times."""
    req = urllib.request.Request(llm["base_url"].rstrip("/") + "/models",
                                 headers={"Authorization": "Bearer " + llm.get("api_key", "")})
    for attempt in range(GATEWAY_TRIES):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read()).get("data", [])
        except (OSError, ValueError, AttributeError) as exc:
            if attempt == GATEWAY_TRIES - 1:
                print(f"seed: gateway models not listed: {exc}", file=sys.stderr)
                return None
            time.sleep(GATEWAY_DELAY)
    return None


def gateway_models(llm: dict, conn: dict) -> list[str]:
    """Every model the gateway lists, in the form of llm.model (provider prefix)."""
    return [f"{conn['provider']}/{m['id']}" for m in gateway_listing(llm) or [] if m.get("id")]


def gateway_context(listing: list[dict], share: float, minimum: int) -> dict:
    """max_input_tokens per model name after the last "/": share of the context window
    the gateway lists, in thousands, left out below minimum. OpenHands counts every MCP
    tool definition against it, so a small window would condense on every step."""
    limits: dict = {}
    for m in listing:
        window = m.get("max_input_tokens") or m.get("context_length")
        if not m.get("id") or not isinstance(window, int) or window <= 0:
            continue
        limit = int(window * share) // 1000 * 1000
        if limit >= minimum:
            # the first entry of a name wins, as in preferred_model
            limits.setdefault(m["id"].rsplit("/", 1)[-1], limit)
    return limits


def newest(pattern: str, listed: list[str]) -> str | None:
    """The listed model that pattern names; "<family>-*" is the family's highest version.

    Only a numeric rest is a version, so claude-opus-* never picks a preview or a
    variant; a date suffix does not count. Without "/" the pattern matches any vendor."""
    head, _, name = pattern.rpartition("/")
    best, best_version = None, None
    for model in listed:
        vendor, _, have = model.rpartition("/")
        if head and vendor != head:
            continue
        if not name.endswith("-*"):
            if have == name:
                return model
            continue
        rest = have[len(name) - 1:] if have.startswith(name[:-1]) else ""
        if not re.fullmatch(r"\d+([.-]\d+)*", rest):
            continue
        version = tuple(int(n) for n in re.split(r"[.-]", rest) if len(n) < 4)
        if best_version is None or version > best_version:
            best, best_version = model, version
    return best


def preferred_model(listed: list[str], preferred: list[str]) -> str | None:
    """The first entry of preferred the gateway lists, as the model it names."""
    return next((m for m in (newest(p, listed) for p in preferred) if m), None)


def read_state(name: str) -> dict:
    try:
        with open(os.path.join(STATE, name), encoding="utf-8") as f:
            have = json.load(f)
        return have if isinstance(have, dict) else {}
    except (OSError, ValueError):
        return {}


def write_state(name: str, value: dict) -> None:
    os.makedirs(STATE, exist_ok=True)
    tmp = os.path.join(STATE, name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(value, f)
    os.replace(tmp, os.path.join(STATE, name))


def settled(name: str, before: str | None, listed: list[str]) -> bool:
    """Whether name may leave the model before: at once while the gateway still lists it,
    else on the second pass without it, so one incomplete listing downgrades nothing."""
    gone = read_state(".models-gone")
    if not before or before in listed:
        if gone.pop(name, None):
            write_state(".models-gone", gone)
        return True
    if gone.get(name) == before:
        return True
    write_state(".models-gone", {**gone, name: before})
    return False


def follow_default(wanted: str | None, listed: list[str]) -> None:
    """Moves the default to wanted while the user still has the one set here before.

    A profile chosen in the UI stays. The OpenHands agent profiles that name the previous
    default move along, else a new conversation would keep the old model."""
    if not wanted:
        return
    before = read_state(".followed-model").get("model")
    if before == wanted or not settled("default", before, listed):
        return
    status, listing = request("GET", "/api/profiles")
    if status != 200:
        return
    names = {p.get("model"): p.get("name") for p in (listing or {}).get("profiles", [])}
    if wanted not in names:
        return
    if before is None:
        # first pass: only a default that already is the wanted one is followed
        if (listing or {}).get("active_profile") == names[wanted]:
            write_state(".followed-model", {"model": wanted})
        return
    old = names.get(before)
    if not old or (listing or {}).get("active_profile") != old:
        return
    if call("POST", f"/api/profiles/{names[wanted]}/activate") != 200:
        print(f"seed: default not moved to {names[wanted]}", file=sys.stderr)
        return
    status, agents = request("GET", "/api/agent-profiles")
    for agent in (agents or {}).get("profiles", []):
        if agent.get("agent_kind") != "openhands" or agent.get("llm_profile_ref") != old:
            continue
        status, detail = request("GET", f"/api/agent-profiles/{agent['name']}")
        body = (detail or {}).get("profile")
        if not body or call("POST", f"/api/agent-profiles/{agent['name']}",
                            {**body, "llm_profile_ref": names[wanted]}) not in (200, 201):
            print(f"seed: agent profile {agent['name']} not moved to {names[wanted]}", file=sys.stderr)
    write_state(".followed-model", {"model": wanted})
    print(f"seed: default model {before} -> {wanted}", flush=True)


def seed_aliases(listed: list[str], conn: dict) -> None:
    """The Claude Code aliases as secrets, once per value; a name in SEED_SECRETS wins."""
    fixed = json.loads(os.environ.get("SEED_SECRETS") or "{}")
    if os.environ.get("CLAUDE_ALIASES") != "true" or "ANTHROPIC_BASE_URL" not in fixed:
        return
    have = read_state(".claude-aliases")
    now = dict(have)
    for name, family in ALIASES.items():
        model = newest(family, listed)
        if name in fixed or not model:
            continue
        # Claude Code sends the gateway's own id, without the LiteLLM provider
        value = model.removeprefix(conn["provider"] + "/")
        if have.get(name) == value:
            continue
        before = f"{conn['provider']}/{have[name]}" if have.get(name) else None
        if not settled(name, before, listed):
            continue
        if call("PUT", "/api/settings/secrets", {"name": name, "value": value,
                                                 "description": "set by the chart"}) in (200, 201):
            now[name] = value
        else:
            print(f"seed: secret {name} not written", file=sys.stderr)
    if now != have:
        write_state(".claude-aliases", now)


def sync_models(llm: dict, conn: dict, listed: list[str], choice: dict) -> None:
    """Everything that follows the gateway's model list: profiles, default and aliases."""
    families = [m for m in [choice["model"], *choice["models"]] if m and m.endswith("-*")]
    default = newest(choice["model"], listed) if choice["model"] else preferred_model(listed, choice["preferred"])
    wanted = [m for m in [default, *(newest(f, listed) for f in families)] if m]
    add_gateway_profiles(llm, conn, listed if choice["every"] else list(dict.fromkeys(wanted)))
    followed = [choice["model"]] if choice["model"] else choice["preferred"]
    if any(p.endswith("-*") for p in followed):
        follow_default(default, listed)
    seed_aliases(listed, conn)


def seed_profile_defaults(conn: dict | None) -> None:
    """llm.profileDefaults and the model's modelProfileDefaults into every profile on
    the connection, once per value."""
    if not (DEFAULTS or MODEL_DEFAULTS or CONTEXT) or not conn:
        return
    if CONTEXT_MISSING:
        # without the context windows the limits are unknown: the next start tries again
        print("seed: profile defaults not written, the gateway listed no models", file=sys.stderr)
        return
    # the marker forms of earlier releases stay as they were while CONTEXT is empty
    if CONTEXT:
        raw = json.dumps([DEFAULTS, MODEL_DEFAULTS, CONTEXT], sort_keys=True)
    elif MODEL_DEFAULTS:
        raw = json.dumps([DEFAULTS, MODEL_DEFAULTS], sort_keys=True)
    else:
        raw = json.dumps(DEFAULTS, sort_keys=True)
    marker = os.path.join(STATE, ".seeded-profile-defaults-" + hashlib.sha256(raw.encode()).hexdigest()[:8])
    if os.path.exists(marker):
        return
    status, conns = request("GET", "/api/llm/provider-connections")
    found = [c for c in conns or [] if c.get("display_name") == conn["display_name"]]
    status, listing = request("GET", "/api/profiles")
    if not found or status != 200:
        print("seed: profile defaults not written", file=sys.stderr)
        return
    ok = True
    for prof in (listing or {}).get("profiles", []):
        if prof.get("provider_connection_id") != found[0]["id"]:
            continue
        status, detail = request("GET", f"/api/profiles/{prof['name']}")
        config = (detail or {}).get("config")
        if status != 200 or not config:
            ok = False
            continue
        wanted = defaults_for(config.get("model"))
        if all(config.get(k) == v for k, v in wanted.items()):
            continue
        body = {"llm": {**config, **wanted, "provider_connection_id": found[0]["id"]},
                "include_secrets": False}
        if call("POST", f"/api/profiles/{prof['name']}", body) not in (200, 201):
            print(f"seed: defaults of profile {prof['name']} not written", file=sys.stderr)
            ok = False
    if ok:
        os.makedirs(STATE, exist_ok=True)
        open(marker, "w").close()


def seed_condenser() -> None:
    """Condenser settings, once per value: the settings and each OpenHands agent profile."""
    raw = os.environ.get("SEED_CONDENSER") or ""
    if not raw:
        return
    marker = os.path.join(STATE, ".seeded-condenser-" + hashlib.sha256(raw.encode()).hexdigest()[:8])
    if os.path.exists(marker):
        return
    condenser = json.loads(raw)
    ok = call("PATCH", "/api/settings", {"agent_settings_diff": {"condenser": condenser}}) == 200
    status, agents = request("GET", "/api/agent-profiles")
    ok = ok and status == 200
    for agent in (agents or {}).get("profiles", []):
        if agent.get("agent_kind") != "openhands":
            continue
        status, detail = request("GET", f"/api/agent-profiles/{agent['name']}")
        body = (detail or {}).get("profile")
        if not body or call("POST", f"/api/agent-profiles/{agent['name']}",
                            {**body, "condenser": condenser}) not in (200, 201):
            print(f"seed: condenser of agent profile {agent['name']} not written", file=sys.stderr)
            ok = False
    if ok:
        os.makedirs(STATE, exist_ok=True)
        open(marker, "w").close()
    else:
        print("seed: condenser not written", file=sys.stderr)


def seed_repositories() -> None:
    """Workspace parent of the picker, and the repositories cloned into it once."""
    parent = os.environ.get("GIT_REPOSITORIES_DIR") or ""
    if not parent:
        return
    os.makedirs(parent, exist_ok=True)
    if call("POST", "/api/workspaces/parents", {"parents": [
            {"id": parent, "name": os.path.basename(parent), "path": parent}]}) != 200:
        print("seed: workspace parent not written", file=sys.stderr)
    for url in json.loads(os.environ.get("GIT_REPOSITORIES") or "[]"):
        name = url.rstrip("/").rsplit("/", 1)[-1].removesuffix(".git")
        dest = os.path.join(parent, name)
        if not name or os.path.exists(dest):
            continue
        if urllib.parse.urlsplit(url).password:
            print(f"seed: repository {name} skipped, its URL holds a password", file=sys.stderr)
            continue
        # a clone in progress stays hidden from the picker until it is complete
        tmp = os.path.join(parent, f".{name}.clone")
        subprocess.run(["rm", "-rf", tmp], check=False)
        try:
            # git asks the credential helpers of git.host and git.providers for the token
            done = subprocess.run(
                ["git", "clone", "--quiet", "--filter=blob:none", "--", url, tmp],
                env={**os.environ, "GIT_TERMINAL_PROMPT": "0"}, timeout=900,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            done = False
        if done:
            os.rename(tmp, dest)
        else:
            subprocess.run(["rm", "-rf", tmp], check=False)
            print(f"seed: repository {name} not cloned", file=sys.stderr)


def add_gateway_profiles(llm: dict, conn: dict, wanted: list[str]) -> None:
    """Profiles for the wanted models that have none yet; existing profiles stay as edited."""
    status, conns = request("GET", "/api/llm/provider-connections")
    found = [c for c in conns or [] if c.get("display_name") == conn["display_name"]]
    status, listing = request("GET", "/api/profiles")
    if not found or status != 200:
        return
    profiles = (listing or {}).get("profiles", [])
    taken = {p.get("name") for p in profiles}
    known = {p.get("model") for p in profiles}
    for model in wanted:
        if model in known:
            continue
        # profile names allow letters, digits, dot, dash and underscore only
        name = re.sub(r"[^A-Za-z0-9._-]", "-", model.rsplit("/", 1)[-1])
        if name in taken:
            name = re.sub(r"[^A-Za-z0-9._-]", "-", model.split("/", 1)[-1])
        if name in taken:
            continue
        if call("POST", f"/api/profiles/{name}",
                {"llm": {**defaults_for(model), "model": model, "provider_connection_id": found[0]["id"]},
                 "include_secrets": False}) in (200, 201):
            taken.add(name)
        else:
            print(f"seed: profile {name} not written", file=sys.stderr)


def main(watch: bool = False) -> None:
    global CONTEXT_MISSING
    for _ in range(120):
        if call("GET", "/alive") == 200:
            break
        time.sleep(2)
    else:
        return
    llm = json.loads(os.environ.get("SEED_LLM") or "{}")
    conn = llm.pop("connection", None)
    models = llm.pop("models", [])
    every = llm.pop("gatewayModels", False)
    preferred = llm.pop("preferredModels", [])
    DEFAULTS.update(llm.pop("profileDefaults", None) or {})
    MODEL_DEFAULTS.update(llm.pop("modelProfileDefaults", None) or {})
    share = float(llm.pop("contextShare", 0) or 0)
    minimum = int(llm.pop("minInputTokens", 0) or 0)
    if share > 0 and conn and llm.get("base_url"):
        listing = gateway_listing(llm)
        if listing is None:
            CONTEXT_MISSING = True
        else:
            CONTEXT.update(gateway_context(listing, share, minimum))
    choice = {"model": llm.get("model"), "models": models, "preferred": preferred, "every": every}
    gateway = bool(conn and llm.get("base_url"))
    dynamic = gateway and (every or os.environ.get("CLAUDE_ALIASES") == "true" or any(
        m.endswith("-*") for m in [llm.get("model") or "", *models, *preferred]))
    if watch:
        if dynamic:
            sync_models(llm, conn, gateway_models(llm, conn), choice)
        return
    seed_repositories()
    seed_condenser()
    listed = gateway_models(llm, conn) if dynamic or (gateway and preferred) else []
    if os.path.exists(MARKER):
        if dynamic:
            sync_models(llm, conn, listed, choice)
        seed_profile_defaults(conn)
        repair_agent_llm_refs()
        return
    ok = True
    if gateway and (llm.get("model") or "").endswith("-*"):
        llm["model"] = newest(llm["model"], listed)
        if not llm["model"]:
            llm.pop("model")
            ok = False
            print("seed: the gateway lists no model of the family in llm.model", file=sys.stderr)
    elif preferred and not llm.get("model") and gateway:
        llm["model"] = preferred_model(listed, preferred)
        if not llm["model"]:
            llm.pop("model")
            print("seed: the gateway lists none of preferredModels", file=sys.stderr)
    models = [m for m in (newest(m, listed) if m.endswith("-*") else m for m in models) if m]
    if llm and call("PATCH", "/api/settings", {"agent_settings_diff": {"llm": llm}}) != 200:
        ok = False
    if conn and llm.get("base_url") and not seed_connection(llm, conn, models):
        ok = False
    if dynamic:
        sync_models(llm, conn, listed, choice)
    seed_profile_defaults(conn)
    repair_agent_llm_refs()
    for name, server in json.loads(os.environ.get("SEED_MCP") or "{}").items():
        # the agent-server starts stdio servers with a reduced environment
        pass_env = server.pop("passEnv", [])
        if pass_env:
            server["env"] = {k: os.environ[k] for k in pass_env if k in os.environ}
        status = call("POST", f"/api/settings/mcp/{name}", server)
        if status not in (200, 201):
            status = call("PATCH", f"/api/settings/mcp/{name}", server)
        if status not in (200, 201):
            print(f"seed: MCP server {name} not written ({status})", file=sys.stderr)
            ok = False
    # environment of the ACP agents (Claude Code, Codex, Gemini CLI): the UI asks for
    # these names until the secrets store holds them
    for name, value in json.loads(os.environ.get("SEED_SECRETS") or "{}").items():
        if call("PUT", "/api/settings/secrets", {"name": name, "value": value,
                                                 "description": "set by the chart"}) not in (200, 201):
            print(f"seed: secret {name} not written", file=sys.stderr)
            ok = False
    skills = json.loads(os.environ.get("SEED_SKILLS") or "[]")
    if skills and call("PATCH", "/api/settings", {"agent_settings_diff": {
            "agent_context": {"registered_marketplaces": skills}}}) != 200:
        print("seed: skill marketplaces not written", file=sys.stderr)
        ok = False
    # selectable ACP agent profiles; the agent-server starts each CLI with its default command
    for name, prof in json.loads(os.environ.get("SEED_AGENT_PROFILES") or "{}").items():
        body = {"name": name, "agent_kind": "acp", "acp_command": None, "acp_args": None, **prof}
        if call("POST", f"/api/agent-profiles/{name}", body) not in (200, 201):
            print(f"seed: agent profile {name} not written", file=sys.stderr)
            ok = False
    if ok:
        os.makedirs(os.path.dirname(MARKER), exist_ok=True)
        open(MARKER, "w").close()


if __name__ == "__main__":
    WATCH = "--watch" in sys.argv[1:]
    while True:
        if WATCH:
            # the postStart hook did the first pass
            time.sleep(int(os.environ.get("MODELS_INTERVAL", "3600")))
        try:
            main(WATCH)
        except Exception as exc:  # noqa: BLE001
            print(f"seed: {exc}", file=sys.stderr, flush=True)
        if not WATCH:
            break
