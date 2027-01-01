# Mailu

## Purpose

Mailu is a mail server: SMTP, IMAP and POP3, webmail (Roundcube), a spam filter (rspamd)
and an admin interface. This chart wraps the upstream chart `mailu` 2.6.3 and adds what a
project on OpenShift needs: a Route for webmail, a public Service for the mail protocols,
NetworkPolicies, a spam filter configuration and, on request, a certificate, monitoring
and a page to copy mailboxes from another server (imapsync).

The upstream chart is included under the alias `upstream`. Every value of the upstream
chart is set below `upstream:`, for example `upstream.domain`. A chart that includes this
chart as `mailu` sets the same value as `mailu.upstream.domain`.

## Install

    helm repo add grncloud https://apps.openshift.eu
    helm install mailu grncloud/mailu \
      --set upstream.domain=example.org \
      --set upstream.initialAccount.domain=example.org \
      --set 'upstream.hostnames={mail.example.org}'

Read the webmail address and the password of the first account (`admin@<domain>`):

    oc get route mailu -o jsonpath='https://{.spec.host}{"\n"}'
    oc get secret mailu-secrets -o jsonpath='{.data.initial-account-password}' | base64 -d

| Value | Default | Meaning |
|---|---|---|
| `upstream.domain` | `example.org` | Mail domain, the part after the @. |
| `upstream.initialAccount.domain` | `example.org` | Domain of the first admin account. Same value as the mail domain. |
| `upstream.hostnames` | `[mail.example.org]` | Hostnames of the mail server. The first one goes in the MX record. |
| `upstream.persistence.size` | `20Gi` | Size of the one volume that holds all mail and state. |
| `upstream.persistence.storageClass` | empty | Empty: the default StorageClass. |
| `secrets.type` | `kubernetes` | `externalSecret` reads the four secrets from a secret store. |
| `secrets.initialAdminPassword` | empty | Password of the first admin account. Empty: generated. |
| `mailService.public` | `false` | `true` gives the mail protocols a public address (LoadBalancer Service). |
| `dns.enabled` | `false` | Ask the platform's DNS (external-dns) for the records of the mail domain. See Delivery instructions. |
| `global.dkim.managed` | `false` | `true`: cert-manager makes the DKIM signing key. Set it at install. |
| `global.dkim.secretTemplate` | `{}` | Labels and annotations of the Secret with that key. A platform that publishes the DKIM record recognises the Secret by them. |
| `dns.spf`, `dns.dmarc` | `v=spf1 mx -all`, `v=DMARC1; p=quarantine` | Content of the SPF and DMARC records. |
| `dns.mx.enabled`, `dns.mx.priority` | `true`, `10` | With `dns.enabled`, request the `MX` record of the mail domain, pointing at the first of `upstream.hostnames`. |
| `global.publicAddress.shared` | `false` | Let the other public Services of the project share one address. The mail Service never shares. |
| `mailService.annotations` | `{}` | Annotations of that Service, for example the address pool. |
| `mailService.ports.*` | mail ports on | Ports of that Service. `http` and `https` are off. |
| `egressService.enabled` | `false` | Second public address, used as the source of outgoing mail. |
| `egressService.hostname` | empty | Name of that address. Empty: `outbound.<domain>`. With `dns.enabled` it gets an `A` record and the SPF record names it. |
| `global.smtpRelay.enabled` | `false` | Send all outgoing mail through a relay. See Delivery instructions. |
| `global.smtpRelay.host`, `global.smtpRelay.port` | empty, `587` | Name and port of the relay. A Service in the cluster by its full name, `<service>.<project>.svc.cluster.local`. |
| `global.smtpRelay.spfHost` | empty | Name of the relay in the SPF record that `dns.enabled` requests. Empty: `host`. Set it when `host` is a name inside the cluster. |
| `global.smtpRelay.tlsLevel` | `secure` | `secure` checks the certificate of the relay, `encrypt` does not. |
| `global.smtpRelay.caFile` | empty | File in the postfix pod with the certificate authority of the relay. Empty: the public ones. |
| `route.hostname` | empty | Hostname of webmail. Empty: OpenShift assigns one. |
| `certificate.enabled` | `false` | Request a certificate for `upstream.hostnames` from `certificate.issuerName`. |
| `certificate.http01.enabled` | `false` | With `certificate.enabled`: port 80 of the mail Service forwards the ACME challenge to the cluster's router, so an HTTP-01 issuer can issue the certificate. |
| `certificate.http01.port` | `8080` | Port of the challenge listener in the `acme` sidecar container of the mail front pod. Only 8080 is accepted. |
| `monitoring.enabled` | `false` | ServiceMonitors and alert rules. Needs the right to create them. |
| `monitoring.alerts` | `true` | `false` keeps the ServiceMonitors and leaves out the alert rules, for a platform that alerts centrally. |
| `imapsync.enabled` | `false` | Page to copy mailboxes from another mail server. |

Web access goes through the Route: the router ends TLS and sends plain HTTP to the mail
front end. Webmail is at `/webmail`, the admin interface at `/admin`. The web pages are
not served on the mail address: with `upstream.ingress.acmePort` set (for example 8080),
port 80 of the mail address reaches a listener that serves only the ACME paths and
everything else answers 404.

The front end can request a Let's Encrypt certificate for the mail ports itself: set a
letsencrypt TLS flavor, for example `upstream.ingress.tlsFlavorOverride: mail-letsencrypt`,
together with `mailService.ports.http: true` and `upstream.ingress.acmePort`. It runs
certbot in ACME HTTP-01 mode; this works once the mail host name resolves in public DNS
and port 80 reaches the mail Service, and the front end restarts until the first
certificate is there. During that time the mail Service also routes to a not-ready front
end (`publishNotReadyAddresses`), because the ACME challenge must reach the front end
while it is not yet Ready. A name that public DNS cannot reach needs `certificate.enabled`
with a DNS-01 issuer and the TLS flavor `mail` instead.

Without `certificate.enabled` and a letsencrypt flavor the mail ports use a certificate
of the cluster's internal service CA. Mail clients and other mail servers do not trust
it. Set `certificate.enabled` before real use.

A client from the networks in `upstream.subnet` (inside the cluster) may log in without
TLS, as Mailu's own containers do. A mail client in the same project uses the front end's
webmail ports, `mailu-front:10143` (IMAP) and `mailu-front:10025` (SMTP), with the
mailbox password or an app token of the mailbox.

Secrets left empty are generated at the first install and kept on every upgrade with
`helm upgrade`. A tool that renders the chart without access to the cluster, such as
Argo CD or `helm template`, cannot read the existing Secret and generates new values on
every render: set `secrets.secretKey`, `secrets.apiToken`, `secrets.roundcubeKey` and
`secrets.initialAdminPassword` there.

The pods share one mail volume. It is ReadWriteMany (`upstream.persistence.accessModes`), so
they may run on any node: the StorageClass must support ReadWriteMany, CephFS or NFS for
example.
The default requests add up to about 0.5 CPU and 2.2Gi of memory.

Install one release per project: the object names start with `mailu`, not with the
release name.

## How to login

- **Single sign-on**: the chart has no single sign-on of its own. Webmail logs in through Nextcloud when the chart runs inside chart `nextcloud` with `mailRoute.sso.enabled`.
- **Admin user**: `admin@<upstream.initialAccount.domain>` (value `upstream.initialAccount.username`) at `/admin`, password in Secret `mailu-secrets`, key `initial-account-password`:

    oc -n <project> extract secret/mailu-secrets --keys=initial-account-password --to=-

## Delivery instructions

The platform team does these steps for you. Ask for them in one request and name your
project, the mail domain and the hostname of the mail server.

- Public address. Set `mailService.public=true`. The mail Service gets a public IP address
  only from the public address pool. Ask which annotation selects that pool and set it,
  for example `--set 'mailService.annotations.metallb\.io/address-pool=<pool>'`. Read the
  address with `oc get service mailu-front-ext`.
- Inbound port 25. Ask the platform team to confirm that port 25 from the internet
  reaches the public range. Without it you can send mail but not receive it.
- Outgoing address. Outgoing mail must leave from a public address with reverse DNS. Ask
  whether the platform sends the mail of your pods from the address of the mail Service.
  If it does not, set `egressService.enabled=true` with the same pool annotation in
  `egressService.annotations`; outgoing mail then leaves from the address of
  `mailu-postfix-egress`, which never shares. It cannot be the address of the mail
  Service: that Service keeps the clients' addresses (`externalTrafficPolicy: Local`), and
  a load balancer shares such an address only between Services that select the same pods.
- Relay. A platform can offer a relay that sends the mail of your project to the internet.
  Ask for its name and whether it accepts mail from your project: it trusts the sending
  address, there is no login. Set `global.smtpRelay.host`, for a relay inside the cluster
  also `spfHost` and `caFile`, and add `a:<public name of the relay>` to the SPF record
  yourself if `dns.enabled` is off. Wait until `dig TXT <domain>` shows it, then
  set `global.smtpRelay.enabled=true`; postfix restarts. DKIM signing stays in this mail
  server. To go back, set `enabled=false` and leave `host` until the queue is empty. The
  relay does not touch incoming mail.
- DNS records. `<mail host>` is the first of `upstream.hostnames`, `<domain>` is
  `upstream.domain`, `<address>` is shown by `oc get service mailu-front-ext`.

  | Type | Name | Value |
  |---|---|---|
  | `A` | `<mail host>` | `<address>` |
  | `MX` | `<domain>` | `10 <mail host>` |
  | `TXT` | `<domain>` | `v=spf1 mx -all` (SPF). With `egressService.enabled`: `v=spf1 a:<outgoing host> mx -all`. |
  | `A` | `<outgoing host>` | `<outgoing address>`, shown by `oc get service mailu-postfix-egress`. Only with `egressService.enabled`. |
  | `TXT` | `dkim._domainkey.<domain>` | The record shown in the admin interface under Mail domains, Details (DKIM). Press Generate keys first, unless `global.dkim.managed=true`. |
  | `TXT` | `_dmarc.<domain>` | `v=DMARC1; p=quarantine; rua=mailto:postmaster@<domain>` (DMARC) |
  | `CNAME` | `autoconfig.<domain>` | `<mail host>`. Optional; also set `mailService.ports.http` and `https` to true. |
  | `PTR` | `<outgoing address>` | `<mail host>`, or `<outgoing host>` with `egressService.enabled`. Set by the owner of the address: ask the platform team. |

  Your own DNS zone: create these records at your DNS provider. Start with `A` and wait
  until it resolves, then `MX`; mail for the domain arrives here from that moment.

  A zone the platform serves: set `dns.enabled=true` and `global.dkim.managed=true`. The
  `A` records then follow the Services, `MX`, SPF and DMARC are requested with a
  DNSEndpoint, and the DKIM record follows the signing key that cert-manager keeps in the
  Secret `mailu-dkim`. Check with `dig MX <domain>`: a DNS provider that does not write
  `MX` records from a DNSEndpoint leaves it out, then ask the platform team for it. Do
  not press Generate keys with a managed key: the key file is read-only.
- Shared address. With `global.publicAddress.shared=true` the public Services of the
  project that can share one address do so, and switch to `externalTrafficPolicy:
  Cluster`. The mail Service keeps its own address: behind a shared address every
  sending server would appear with the address of a cluster node, which defeats the
  spam checks and makes the server relay for anyone.
- Admin pod. The upstream chart always adds the capability `NET_BIND_SERVICE` to the
  admin container and the container must start as root. The `anyuid` SCC allows root but
  no added capability. Ask the platform team to confirm that the admin pod can run in
  your project before you rely on this chart.
- Webmail hostname. A `route.hostname` outside the default application domain needs a DNS
  record pointing at the platform's ingress.
- Certificate. Ask for the name of the issuer and set `certificate.enabled=true` and
  `certificate.issuerName`. The certificate is issued once the DNS records exist. The
  `<mail host>` points at the mail Service, not at the platform's ingress. For an issuer
  that proves the name over HTTP (ACME HTTP-01) also set `certificate.http01.enabled=true`:
  port 80 of the mail address then forwards the challenge, and nothing else, to the
  platform's router. The listener is a sidecar container of the mail front pod that
  starts before it and does not restart when the mail settings change, so a request made
  while the front pod rolls still finds it. Until the certificate is issued the mail
  ports use a temporary one that mail clients do not trust.
- Monitoring. `monitoring.enabled=true` needs the role `monitoring-edit` in your project.
- With `secrets.type=externalSecret`, create four items in your vault collection, named
  as in `secrets.externalSecret.items`, each with the value in the password field, and
  set `secrets.externalSecret.storeName` to your store.
