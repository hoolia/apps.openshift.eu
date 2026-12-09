# metabase

## Purpose

Metabase: questions, dashboards and reports on your own databases. The chart runs the
upstream Metabase OSS image with an application database of the CloudNativePG operator.
An OpenShift login in front of Metabase, limited to chosen groups, and a scheduled
database backup are options.

## Install

    helm repo add grncloud https://apps.openshift.eu
    helm install metabase grncloud/metabase

Install one release per project. The first start takes a few minutes: the database is
created first and Metabase migrates it. Open the address and create the admin account in
the browser.

    oc get route metabase -o jsonpath='https://{.spec.host}{"\n"}'

| Value | Default | Meaning |
|---|---|---|
| `route.hostname` | empty | Hostname. Empty: OpenShift assigns one. Also Metabase's site URL. |
| `oauthProxy.enabled` | `false` | OpenShift login before Metabase. |
| `oauthProxy.allowedGroups` | empty | Groups that pass the login. Empty: who may view this project's Services. |
| `oauthProxy.loginClusterRole` | empty | ClusterRole with verb `login` on `services/proxy`, bound to the groups; required with `allowedGroups`. |
| `workloadAccess.enabled` | `false` | Workloads call the Metabase API with their ServiceAccount token. Needs `oauthProxy.enabled`. |
| `workloadAccess.emailDomain` | empty | Domain of the workload users' addresses, such as `<cluster>.openshift.eu`. Required with `workloadAccess.enabled`. |
| `workloadAccess.callers` | empty | ServiceAccounts that may call, each `{namespace, serviceAccount, groups}`. |
| `workloadAccess.audiences` | empty | Audiences a caller's token must carry. Empty: the API server's audience. |
| `workloadAccess.adminKeySecret` | `metabase-workload-admin` / `api-key` | Secret with a Metabase API key of the Administrators group. |
| `database.instances` | `1` | PostgreSQL instances. `2` adds a standby. |
| `database.size` | `5Gi` | Size of the database volume of each instance. |
| `database.backup.enabled` | `false` | Daily backup through the barman-cloud plugin. |
| `database.backup.objectStoreName` | empty | barman-cloud `ObjectStore` in this project; required for a backup. |
| `secrets.existingSecret` | empty | Secret with the keys `MB_ENCRYPTION_SECRET_KEY` and `cookie-secret`. |
| `secrets.type` | `kubernetes` | `externalSecret` reads the secrets from a secret store. |
| `connectsTo` | empty | Data sources to draw in the console topology view. |
| `extraEnv` | empty | Further Metabase settings as environment variables. |

The key `MB_ENCRYPTION_SECRET_KEY` in the Secret `metabase` encrypts the stored
credentials of your data sources. Keep a copy of it: without the key Metabase cannot
read them. It is generated at the first install and kept on every upgrade with
`helm upgrade`. A tool that renders the chart without access to the cluster, such as
Argo CD, generates a new value on every render: set `secrets.encryptionKey` and
`secrets.cookieSecret`, or `secrets.existingSecret`.

`helm uninstall` deletes the application database with every question and dashboard.

## How to login

- **Single sign-on**: with `oauthProxy.enabled` the OpenShift login comes first; Metabase OSS then asks for its own account.
- **Workloads in the cluster**: with `workloadAccess.enabled`, a ServiceAccount in `workloadAccess.callers` calls `https://metabase-api.<namespace>.svc:8443/api/...` with its own token as `Authorization: Bearer`. See [Workload access](#workload-access).
- **Admin user**: Metabase has no default password. The first visitor of the site creates the admin account.

## Workload access

A workload identifies itself with its Kubernetes ServiceAccount; it holds no Metabase
credential.

```mermaid
sequenceDiagram
    participant W as Workload
    participant P as kube-rbac-proxy
    participant B as workload bridge
    participant M as Metabase
    W->>P: /api/... with its ServiceAccount token
    P->>P: TokenReview, then SubjectAccessReview on services/proxy metabase-api
    P->>B: request with X-Remote-User system:serviceaccount:<ns>:<sa>
    B->>M: user <sa>-<ns>@<emailDomain> in its groups (admin API key)
    B->>M: the request with that user's session
```

- Each caller is its own Metabase user `<serviceAccount>-<namespace>@<emailDomain>` and
  sees what its Metabase groups may see. The address follows the platform's agent
  identity. A deactivated or administrator user is refused.
- Metabase OSS has no login by header. The bridge sets the user a random password held
  only in its memory and opens a session with it; no person learns that password.
- The bridge listens on loopback only, so only the proxy in the pod reaches it. It drops
  the caller's `Authorization`, cookies and API key headers, and refuses `/api/session`.
- The NetworkPolicy admits port 8443 from the callers' namespaces only.

Set up once:

1. Bind ClusterRole `system:auth-delegator` to ServiceAccount `metabase` of the release:
   the proxy reviews tokens with it. A cluster-scoped binding: the platform team adds it.
2. In Metabase, create the groups the callers name and give them their permissions.
3. Create an API key in the Administrators group and store it in the Secret
   `workloadAccess.adminKeySecret` (default `metabase-workload-admin`, key `api-key`).
   Until then the bridge answers 502.

## Delivery instructions

- A hostname outside the default application domain needs a DNS record pointing at the
  platform's ingress. Ask the platform team for the target; the certificate follows
  automatically once the name resolves.
- The chart needs the CloudNativePG operator on the cluster. For a backup the platform
  team or you create a barman-cloud `ObjectStore` and name it in
  `database.backup.objectStoreName`.
- A login limited to groups needs a ClusterRole with verb `login` on `services/proxy`;
  ask the platform team for its name.
- With `secrets.type=externalSecret`, create the items named in
  `secrets.externalSecret.items` in your vault collection with the value in the password
  field, and set `secrets.externalSecret.storeName` to your store.
