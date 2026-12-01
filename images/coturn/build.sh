#!/bin/sh
set -eu

cd /src/libmicrohttpd
./configure --prefix=/opt/coturn --libdir=/opt/coturn/lib \
    --disable-static --enable-shared --enable-https=no --disable-doc \
    --disable-examples --disable-tools --disable-curl
make -j"$(nproc)"
make install

cd /src/coturn
TURN_NO_PQ=1 TURN_NO_MYSQL=1 TURN_NO_MONGO=1 TURN_NO_HIREDIS=1 TURN_NO_SQLITE=1 \
TURN_NO_SYSTEMD=1 \
CFLAGS="-O2 -g -fPIE -D_FORTIFY_SOURCE=3 -fstack-protector-strong -fstack-clash-protection -fcf-protection" \
LDFLAGS="-pie -Wl,-z,relro,-z,now -Wl,-rpath,/opt/coturn/lib" \
./configure --prefix=/usr --sysconfdir=/etc/coturn --disable-rpath
if grep -q -- -DTURN_NO_PROMETHEUS Makefile; then
    echo "coturn configure disabled Prometheus support" >&2
    exit 1
fi
make -j"$(nproc)" bin/turnserver

install -Dm755 bin/turnserver /runtime/usr/bin/turnserver
mkdir -p /runtime/opt/coturn/lib
cp -a /opt/coturn/lib/libmicrohttpd.so* /runtime/opt/coturn/lib/
readelf -d /runtime/usr/bin/turnserver | grep -E 'NEEDED|RPATH|RUNPATH'
runpath=$(readelf -d /runtime/usr/bin/turnserver | sed -En 's/.*\((RPATH|RUNPATH)\).*\[(.*)\]/\2/p')
test "$runpath" = /opt/coturn/lib
readelf -d /runtime/usr/bin/turnserver | grep -q 'NEEDED.*\[libmicrohttpd\.so'
install -Dm644 /src/source-lock.txt /runtime/usr/share/coturn/source-lock.txt
install -Dm644 /src/coturn/LICENSE /runtime/usr/share/licenses/coturn/LICENSE
install -Dm644 /src/libmicrohttpd/COPYING /runtime/usr/share/licenses/libmicrohttpd/COPYING
