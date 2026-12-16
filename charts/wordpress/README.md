# wordpress

## Purpose

WordPress: a web site or blog in your own project. The chart runs the upstream WordPress
image with Apache and PHP, a MariaDB database of the MariaDB operator and one volume for
the WordPress files and uploads. A scheduled database backup is an option. When a Matomo
of the `matomo` chart runs in the same project, the site is tracked by it without manual
steps.

## Install

    helm repo add grncloud https://apps.openshift.eu
    helm install www grncloud/wordpress

Several releases may share a project; every object is named after the release. Open the
address and follow the installer in the browser; it creates the administrator.

    oc get route www -o jsonpath='https://{.spec.host}{"\n"}'

| Value | Default | Meaning |
|---|---|---|
| `route.hostname` | empty | Hostname of the site. Empty: OpenShift assigns one. |
| `route.labels` | empty | Extra Route labels, such as a router shard. |
| `route.annotations` | cert-manager | Route annotations, such as an external-dns hostname. |
| `matomo.enabled` | `true` | Track with the Matomo of this project, see below. |
| `matomo.configMap` | empty | ConfigMap with the tracking settings. Empty: `matomo-site-<release>`. |
| `matomo.disableCookies` | `true` | Track without cookies. |
| `persistence.size` | `5Gi` | Size of the volume with the WordPress files. |
| `database.size` | `5Gi` | Size of the database volume. |
| `database.backup.enabled` | `false` | Daily logical backup of the database to its own volume. |
| `secrets.existingSecret` | empty | Secret with the keys `password` and `root-password`; the chart creates none. |
| `secrets.type` | `kubernetes` | `externalSecret` reads the passwords from a secret store. |
| `podLabels` | empty | Extra pod labels. |
| `extraEnv` | empty | Further settings as environment variables, such as `WORDPRESS_CONFIG_EXTRA`. |

Tracking: the WordPress pod reads the ConfigMap `matomo-site-<release>` when it starts.
A Matomo of the `matomo` chart in the same project writes it: it finds the Route of this
release by its label `app.kubernetes.io/name=wordpress`, gives the host a Matomo site and
publishes the tracker URL and the site id. With the ConfigMap, the start places a small
plugin in `wp-content/mu-plugins` that adds the Matomo tracker, without cookies unless
`matomo.disableCookies` is `false`. Without it the site starts as it is and the plugin is
removed. A Matomo installed after the site reaches it at the next restart of the
WordPress pod: `oc rollout restart deployment/<release>`.

The passwords in the Secret `<release>-db` are generated at the first install and kept on
every upgrade with `helm upgrade`. A tool that renders the chart without access to the
cluster, such as Argo CD, generates new ones on every render: set
`secrets.databasePassword` and `secrets.databaseRootPassword`, or `secrets.existingSecret`.

`helm uninstall` deletes the database. The volume with the files is kept; delete the
claim `<release>-html` by hand when you remove the site for good.

This chart ships no MCP server and no A2A endpoint yet: no released interface image for
WordPress exists that wraps it without changing it. They join the chart in a later
version, switchable by a value.

## How to login

- **Single sign-on**: the chart has no single sign-on.
- **Admin user**: WordPress has no default password. The installer in the browser creates the administrator.

## Delivery instructions

- A hostname outside the default application domain needs a DNS record pointing at the
  platform's ingress. Ask the platform team for the target; the certificate follows
  automatically once the name resolves. A public web site needs the public router: ask
  the platform team for its Route label.
- The chart needs the MariaDB operator on the cluster.
- With `secrets.type=externalSecret`, create the items named in
  `secrets.externalSecret.items` in your vault collection with the value in the password
  field, and set `secrets.externalSecret.storeName` to your store.
