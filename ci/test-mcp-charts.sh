#!/bin/bash
# Render assertions for charts/searxng, charts/mcp-gsc and charts/mcp-higgsfield
set -u
cd "$(dirname "$0")/.."
fail=0
render() { helm template t "charts/$1" --namespace test --api-versions route.openshift.io/v1 "${@:2}" 2>&1; }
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
def ctr(deploy, name):
    for c in obj("Deployment", deploy)["spec"]["template"]["spec"]["containers"]:
        if c["name"] == name: return c
    return {}
def env(deploy, name, var):
    return [e.get("value", e.get("valueFrom")) for e in ctr(deploy, name)["env"] if e["name"] == var]
sys.exit(0 if eval(sys.argv[1]) else 1)
' "$2" || { echo "FAIL $1: $2"; fail=1; }
}

# searxng: names follow the release, the tools find SearXNG and the gateway finds the tools
OUT=$(render searxng)
check searxng "obj('Deployment', 't') and obj('Deployment', 't-mcp') and not objs('Route')"
check searxng "obj('Service', 't-mcp')['spec']['ports'][0]['appProtocol'] == 'agentgateway.dev/mcp'"
check searxng "obj('Service', 't-mcp')['metadata']['annotations']['agentgateway.dev/mcp-target-name'] == 't'"
check searxng "env('t-mcp', 'mcp', 'SEARXNG_URL') == ['http://t:8888']"
check searxng "'t-mcp:8000' in env('t-mcp', 'mcp', 'MCP_HTTP_ALLOWED_HOSTS')[0]"
check searxng "env('t', 'searxng', 'SEARXNG_SECRET') == [{'secretKeyRef': {'name': 't', 'key': 'SEARXNG_SECRET'}}]"
check searxng "'limiter: false' in obj('ConfigMap', 't')['data']['settings.yml']"
check searxng "obj('NetworkPolicy', 't')['spec']['ingress'][0]['from'][0]['podSelector']['matchLabels']['app.kubernetes.io/name'] == 'searxng-mcp'"
OUT=$(render searxng --set secrets.secretKey=k --set route.enabled=true --set mcp.allowedHosts[0]=gw.example.org --set mcp.targetName=web)
check searxng-values "obj('Secret', 't')['data']['SEARXNG_SECRET'] == 'aw=='"
check searxng-values "obj('Route', 't')['spec']['path'] == '/'"
check searxng-values "obj('Route', 't')['metadata']['annotations']['cert-manager.io/issuer-name'] == 'letsencrypt'"
check searxng-values "env('t-mcp', 'mcp', 'MCP_HTTP_ALLOWED_HOSTS')[0].endswith(',gw.example.org')"
check searxng-values "obj('Service', 't-mcp')['metadata']['annotations']['agentgateway.dev/mcp-target-name'] == 'web'"
OUT=$(render searxng --set mcp.enabled=false --set secrets.existingSecret=mine)
check searxng-nomcp "not obj('Deployment', 't-mcp') and not objs('Secret')"
# further clients of the JSON API: added after the tool server, never instead of it
OUT=$(render searxng)
check searxng-np-default "len(obj('NetworkPolicy', 't')['spec']['ingress'][0]['from']) == 1"
OUT=$(render searxng --set-json 'networkPolicy.extraFrom=[{"podSelector":{"matchLabels":{"app.kubernetes.io/name":"jobs"}}}]')
check searxng-np-extra "obj('NetworkPolicy', 't')['spec']['ingress'][0]['from'][1] == {'podSelector': {'matchLabels': {'app.kubernetes.io/name': 'jobs'}}}"
check searxng-np-extra "obj('NetworkPolicy', 't')['spec']['ingress'][0]['from'][0]['podSelector']['matchLabels']['app.kubernetes.io/name'] == 'searxng-mcp'"
OUT=$(render searxng --set-json 'networkPolicy.extraFrom=[{"ipBlock":{"cidr":"0.0.0.0/0"}}]')
echo "$OUT" | grep -q "values don't meet the specifications" || { echo "FAIL searxng-np-ipblock: an ipBlock peer rendered"; fail=1; }

# mcp-gsc: SSE behind its own backend; nothing reaches agents without a key source
OUT=$(render mcp-gsc)
check gsc-default "obj('Deployment', 'gsc') and not objs('AgentgatewayBackend') and not objs('Secret')"
check gsc-default "obj('Deployment', 'gsc')['metadata']['labels']['mcp.openshift.eu/bundle'] == 'gsc'"
check gsc-default "'appProtocol' not in obj('Service', 'gsc')['spec']['ports'][0]"
check gsc-default "ctr('gsc', 'server')['command'] == ['uvx', '--from', 'mcp-search-console==0.4.2', 'mcp-gsc']"
check gsc-default "env('gsc', 'server', 'GSC_ALLOW_DESTRUCTIVE') == ['false'] and env('gsc', 'server', 'MCP_TRANSPORT') == ['sse']"
check gsc-default "obj('Deployment', 'gsc')['spec']['template']['spec']['volumes'][1]['secret']['optional'] is True"
OUT=$(render mcp-gsc --set secrets.type=externalSecret --set secrets.externalSecret.storeName=s --set secrets.externalSecret.item=gsc-key --set agentgatewayBackend.labels.x=y)
check gsc-external "obj('ExternalSecret', 'gsc-credentials')['spec']['data'][0]['remoteRef']['key'] == 'gsc-key'"
check gsc-external "obj('AgentgatewayBackend', 'gsc')['spec']['mcp']['targets'][0]['static'] == {'backendRef': {'name': 'gsc'}, 'port': 8000, 'path': '/sse', 'protocol': 'SSE'}"
check gsc-external "obj('AgentgatewayBackend', 'gsc')['metadata']['labels']['x'] == 'y' and obj('AgentgatewayBackend')['metadata']['labels']['mcp.openshift.eu/server'] == 'gsc'"
OUT=$(render mcp-gsc --set secrets.existingSecret=k --set secrets.existingSecretKey=key.json --set remoteMCPServer.enabled=true --set remoteMCPServer.url=https://gw.example.org/mcp/test/gsc)
check gsc-remote "obj('RemoteMCPServer', 'gsc')['spec']['url'] == 'https://gw.example.org/mcp/test/gsc' and not objs('ExternalSecret')"
check gsc-remote "obj('Deployment', 'gsc')['spec']['template']['spec']['volumes'][1]['secret']['items'][0]['key'] == 'key.json'"
# mcp-gsc as a Google user: one authorized_user JSON, a writable copy, no service account path
check gsc-default "env('gsc', 'server', 'GSC_SKIP_OAUTH') == ['true'] and env('gsc', 'server', 'GSC_CREDENTIALS_PATH') == ['/etc/gsc/credentials.json']"
OUT=$(render mcp-gsc --set gsc.auth=oauth)
check gsc-oauth-empty "obj('Deployment', 'gsc') and not objs('Secret') and not objs('AgentgatewayBackend')"
OUT=$(render mcp-gsc --set gsc.auth=oauth --set secrets.oauth.clientId=cid --set secrets.oauth.refreshToken=rt)
check gsc-oauth-partial "not objs('Secret') and not objs('AgentgatewayBackend')"
# values of a parent chart or of --reuse-values from 0.1.0: no gsc.auth, no secrets.oauth
OUT=$(render mcp-gsc --set-json 'secrets.oauth=null' --set-json 'gsc.auth=null' --set secrets.serviceAccountJson=k)
check gsc-nil-values "env('gsc', 'server', 'GSC_SKIP_OAUTH') == ['true'] and obj('Secret', 'gsc-credentials')"
OUT=$(render mcp-gsc --set gsc.auth=oauth --set secrets.oauth.clientId=cid --set secrets.oauth.clientSecret=cs --set-string 'secrets.oauth.refreshToken=rt
')
check gsc-oauth-trim "'\"refresh_token\":\"rt\"' in __import__('base64').b64decode(obj('Secret', 'gsc-credentials')['data']['credentials.json']).decode()"
OUT=$(render mcp-gsc --set gsc.auth=oauth --set secrets.oauth.clientId=cid --set secrets.oauth.clientSecret=cs --set secrets.oauth.refreshToken=rt)
check gsc-oauth "__import__('json').loads(__import__('base64').b64decode(obj('Secret', 'gsc-credentials')['data']['credentials.json'])) == {'type': 'authorized_user', 'client_id': 'cid', 'client_secret': 'cs', 'refresh_token': 'rt', 'token_uri': 'https://oauth2.googleapis.com/token', 'expiry': '1970-01-01T00:00:00Z'}"
check gsc-oauth "env('gsc', 'server', 'GSC_SKIP_OAUTH') == ['false'] and not env('gsc', 'server', 'GSC_CREDENTIALS_PATH') and env('gsc', 'server', 'GSC_PACKAGE') == ['mcp-search-console==0.4.2']"
check gsc-oauth "ctr('gsc', 'server')['command'][:2] == ['sh', '-c'] and 'chmod 500' in ctr('gsc', 'server')['command'][2] and 'while sleep 60' in ctr('gsc', 'server')['command'][2] and obj('AgentgatewayBackend', 'gsc')"
OUT=$(render mcp-gsc --set gsc.auth=oauth --set secrets.type=externalSecret --set secrets.externalSecret.storeName=s --set secrets.externalSecret.item=bot)
check gsc-oauth-external "[(d['secretKey'], d['remoteRef']['key'], d['remoteRef']['property']) for d in obj('ExternalSecret', 'gsc-credentials')['spec']['data']] == [('clientId', 'bot', 'login.username'), ('clientSecret', 'bot', 'login.password'), ('refreshToken', 'bot', 'notes')]"
check gsc-oauth-external "obj('ExternalSecret')['spec']['target']['template']['mergePolicy'] == 'Replace' and '.refreshToken | trim | toJson' in obj('ExternalSecret')['spec']['target']['template']['data']['credentials.json']"

# mcp-higgsfield: kagent MCPServer plus its backend; the key only when one is set
OUT=$(render mcp-higgsfield)
check hf-default "obj('MCPServer', 'higgsfield')['spec']['deployment']['args'] == ['-y', 'higgsfield-mcp@0.2.0']"
check hf-default "'secretRefs' not in obj('MCPServer')['spec']['deployment'] and not objs('Secret')"
check hf-default "obj('AgentgatewayBackend', 'higgsfield')['spec']['mcp']['targets'][0]['static']['backendRef'] == {'name': 'higgsfield'}"
check hf-default "not objs('RemoteMCPServer')"
OUT=$(render mcp-higgsfield --set secrets.type=externalSecret --set secrets.externalSecret.storeName=s --set remoteMCPServer.enabled=true)
check hf-external "obj('MCPServer')['spec']['deployment']['secretRefs'] == [{'name': 'higgsfield-api-key'}]"
check hf-external "sorted(d['secretKey'] for d in obj('ExternalSecret', 'higgsfield-api-key')['spec']['data']) == ['HF_API_KEY', 'HF_SECRET']"
check hf-external "obj('RemoteMCPServer')['spec']['url'] == 'http://higgsfield.test:3000/mcp'"

[ $fail = 0 ] && echo "PASS searxng mcp-gsc mcp-higgsfield" || exit 1
