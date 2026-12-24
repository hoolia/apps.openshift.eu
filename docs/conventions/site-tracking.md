# Site tracking

A Matomo of the `matomo` chart tracks the web sites of its own project. It finds them by a
Route label and publishes each site's tracking settings in a ConfigMap; the site reads that
ConfigMap when its pod starts. Matomo never writes into the site.

```mermaid
sequenceDiagram
    participant D as matomo discovery container
    participant K as Kubernetes API (own project)
    participant M as Matomo
    participant W as wordpress pod
    D->>K: list Routes, label app.kubernetes.io/name=wordpress
    D->>M: site for https://<host>, created when missing
    D->>K: ConfigMap matomo-site-<route>
    W->>K: reads ConfigMap matomo-site-<release> at start
    W->>M: tracker requests from the visitor's browser
```

## Keys

| Key | Kind | On | Set by | Read by | Meaning |
|---|---|---|---|---|---|
| `app.kubernetes.io/name: wordpress` | label | Route | `wordpress` chart | `matomo` discovery (`discovery.routeSelector`) | The Route's host is a site to track |
| `matomo-site-<route>` | ConfigMap name | ConfigMap | `matomo` discovery | `wordpress` chart (`matomo.configMap`) | The tracking settings of the site behind Route `<route>` |
| `app.kubernetes.io/managed-by: matomo-discovery` | label | ConfigMap | `matomo` discovery | `matomo` discovery | Discovery updates only a ConfigMap with this label |

The ConfigMap holds three keys:

| Key | Value |
|---|---|
| `MATOMO_URL` | The tracker address, ending in `/` |
| `MATOMO_SITE_ID` | The Matomo site id of the host |
| `MATOMO_SITE_URL` | `https://<host>` of the Route |

## Scope

- Discovery reads Routes and writes ConfigMaps in the Matomo release's own namespace
  only, with ServiceAccount `matomo-discovery` and a Role of that namespace. A site in
  another project, of the same owner or another, is never found.
- One host gets one Matomo site, also when several Routes share it.
- Another chart is tracked the same way when its Route carries the label, or when
  `discovery.routeSelector` selects it, and its pod reads `matomo-site-<route>`.
