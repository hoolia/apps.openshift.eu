# Mautic

## Purpose

Mautic marketing automation for one tenant: contacts, companies, segments,
campaigns, emails and forms, with its bundled MariaDB database and Valkey
store. People log in through Keycloak single sign-on (SAML 2.0, discovered
from the realm) and keep the local admin password as break-glass access.
AI assistants connect through the MCP server at `/mcp` (OAuth 2.1, consent
behind Mautic's own login): every call runs with the approving user's
Mautic permissions.

The chart wraps the upstream [`mautic`](https://github.com/kopexa-grc/mautic-stack)
chart (`oci://ghcr.io/kopexa-grc/charts/mautic`, appVersion 7.2.2, the
hardened non-root image with the curated plugin set: double opt-in, Postal,
preference center, GrapesJS builder, Focus, Tag Manager, cloud storage,
CRM, Zapier, Gmail and Outlook integrations, MCP and OAuth bundles) and
adds the Route, the secrets, the MCP gateway registration and the Keycloak
SAML client.

The A2A endpoint is off: Mautic exposes no agent card of its own, and its
tasks run through the MCP server.

## Install

Set `upstream.mautic.siteUrl` to the public URL (`https://…`, the one host
name source: Route, SAML entity ID, OAuth resource) and, for single sign-on,
`sso.keycloak.url` and `sso.keycloak.realm`:

```console
helm install mautic charts/mautic -n <namespace> \
  --set upstream.mautic.siteUrl=https://mautic.example.com \
  --set sso.keycloak.url=https://sso.example.com \
  --set sso.keycloak.realm=<realm>
```

Secrets: `secrets.type kubernetes` (default) generates every credential
once and keeps it across upgrades; a value under `secrets.*` wins.
`secrets.type externalSecret` writes them from the given store, and every
required `secrets.externalSecret.items.*` name must be set. Mail goes
through `secrets.mailerDsn` (SMTP or a provider bridge DSN). Idempotent
setup Jobs that the sync runs once create what the chart does not render
itself: the OAuth 2.1 signing key (`Secret mautic-oauth-keys`) whenever a
value brings none, and, with single sign-on, the IdP metadata
(`ConfigMap mautic-saml-metadata`) and the service provider key pair.
Deleting a completed setup Job makes the next sync run it again.

Single sign-on creates the SAML client in Keycloak (a `KeycloakClient` of
the release namespace; set `sso.keycloak.client.create false` to create it
by hand) and fetches the realm's SAML descriptor into the ConfigMap
`mautic-saml-metadata`. The chart also provides the
service provider's signing key pair (the Secret `mautic-saml-sp`, generated
once by a Job or brought by the values `secrets.samlSpTls` or the
ExternalSecret; the values and vault items hold the base64 of the PEM, one
layer more than a plain PEM, because Mautic base64-decodes the value it
receives): Mautic fails to generate one itself. Keycloak reads the
assertion consumer service of a request that leaves it out (Mautic's does)
from the client attribute `saml_assertion_consumer_url_post`, which the
chart sets. Users get the role
`upstream.mautic.saml.defaultRole` on their first login; the roles under
`upstream.mautic.roles` belong to the values. Add a plugin by extending the
image (append `vendor/package:version` to the image's `image/plugins.txt`
and rebuild): runtime installs are disabled on purpose in the hardened
image, so what runs is exactly what was built.

## How to login

People open the Route and log in through Keycloak (single sign-on); the
first login creates the account with the default role. The local admin
logs in with the username `admin` and the password of the key
`admin-password` of the Secret `mautic-credentials`, which stays available
if the identity provider is down. An MCP client (Claude, ChatGPT, …) adds
`https://<siteUrl>/mcp`, registers dynamically and its user approves the
connection on the consent page, behind Mautic's own login.

## Delivery instructions

Served at `https://apps.openshift.eu` as chart `mautic`; a release changes
`Chart.yaml` version and is published by `ci/release.sh mautic`. The
managed Template `mautic-managed` instantiates it in the compute clusters'
catalog. Upgrades keep every generated secret (values, Template parameters
or ExternalSecrets), so a sync never rotates a password under a running
database. The MCP server is registered at the agent gateway from the
annotations of the upstream Service (`agentgateway.dev/mcp-path: /mcp`);
add the gateway's host to `upstream.mautic.oauth.redirectHosts` so agents
connect through it.
