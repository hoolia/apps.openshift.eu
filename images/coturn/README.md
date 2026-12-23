# coturn image

`images/coturn/Containerfile` builds [coturn 4.19.2](https://github.com/coturn/coturn/tree/4.19.2)
from source. The build stage uses UBI 10 standard and the runtime uses UBI 10 minimal,
both referenced by version tag. The build runs `dnf upgrade` and `microdnf update`, so the image
carries the base's current security updates.

Public UBI repositories supply OpenSSL and libevent 2.1. They do not carry
`libmicrohttpd`, which serves coturn's Prometheus endpoint, so `build.sh` builds
libmicrohttpd from upstream source without HTTPS support. coturn 4.19 includes its own
Prometheus client and needs no other library for metrics. The build fails if coturn's
configure step disables Prometheus support.
[source-lock.txt](source-lock.txt) pins each source version, archive URL and SHA-256.
The runtime includes this inventory at `/usr/share/coturn/source-lock.txt` and the
license files under `/usr/share/licenses`. These third-party sources are separate from
Red Hat's supported RPM content.

libmicrohttpd installs under `/opt/coturn/lib`; `turnserver` finds it through an
application-specific ELF runpath, keeping it separate from the libraries used by RHEL's
system tools. The build disables the SQLite, PostgreSQL, MySQL, MongoDB, Redis and
systemd integrations: the deployment authenticates with `static-auth-secret` and needs
no user database. The image contains only `turnserver`, not `turnadmin` or the
`turnutils` test clients.

The entrypoint is `/usr/bin/turnserver`. The image holds no configuration: the
deployment supplies the configuration file, listener and relay addresses, quotas
and the shared REST secrets. The default UID is 1001; the deployment may run any UID.
The image also provides `/bin/sh`, `cat`, `cp` and `sleep` for an init step that
writes the configuration.

`STOPSIGNAL SIGUSR1` puts coturn in drain mode when the container stops: it refuses new
allocations and exits once at most `drain-min-allocations` remain. Set the stop timeout
(`terminationGracePeriodSeconds` in Kubernetes) to the longest drain you accept. A
`preStop` hook that waits for coturn to exit always reports a failure, because the hook
runs in the container that stops.

`VERSION` names the image release. Raise its suffix for an image change without an
upstream version change. Review the pinned sources separately for advisories: an RPM
vulnerability scan does not cover the compiled libmicrohttpd and coturn.
