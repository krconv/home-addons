ARG BUILD_FROM
FROM $BUILD_FROM AS airsane

ARG AIRSANE_VERSION=v0.4.16
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates cmake g++ git make \
        libavahi-client-dev libjpeg-dev libpng-dev libsane-dev libusb-1.0-0-dev \
    && git clone --depth 1 --branch "${AIRSANE_VERSION}" https://github.com/SimulPiscator/AirSane.git /src \
    && cmake -S /src -B /build -DCMAKE_BUILD_TYPE=Release \
    && make -C /build -j"$(nproc)" airsaned \
    && install -m 0755 /build/airsaned /usr/local/bin/airsaned

FROM $BUILD_FROM AS sane

# Debian's pixma backend predates support for the MF8000 Series over the
# network, which landed after 1.4.0. Only the pixma backend is built, and it
# replaces Debian's copy of that one module.
ARG SANE_COMMIT=0716533a91b23cf0a911aa036a1fbf6f81141d98
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates autoconf autoconf-archive automake autopoint gettext \
        git libtool make gcc pkg-config python3 \
        libjpeg-dev libpng-dev libusb-1.0-0-dev libxml2-dev \
    && git clone --filter=blob:none https://gitlab.com/sane-project/backends.git /src \
    && git -C /src checkout "${SANE_COMMIT}" \
    && cd /src \
    && ./autogen.sh \
    && ./configure BACKENDS=pixma --prefix=/usr --sysconfdir=/etc \
        --libdir="/usr/lib/$(gcc -print-multiarch)" --disable-locking --without-v4l \
    && make -j"$(nproc)" -C lib \
    && make -j"$(nproc)" -C sanei \
    && make -j"$(nproc)" -C backend \
    && install -D -m 0644 backend/.libs/libsane-pixma.so.1.*.* \
        "/out/usr/lib/$(gcc -print-multiarch)/sane/libsane-pixma.so.1"

FROM $BUILD_FROM

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        avahi-daemon avahi-utils dbus libnss-mdns \
        cups cups-client cups-filters ghostscript poppler-utils \
        libcupsimage2t64 libjbig0 libjpeg62-turbo libgcrypt20 \
        libavahi-client3 libpng16-16t64 libusb-1.0-0 libsane1 sane-utils \
        iproute2 python3 \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

# Canon's package depends on GTK for its setup GUI, which a print server never
# runs, so its files are unpacked directly and the libraries the filter needs
# are installed above. The ldd check fails the build if one goes missing.
COPY drivers /tmp/drivers
RUN dpkg-deb -x /tmp/drivers/cnrdrvcups-ufr2-uk_*_"$(dpkg --print-architecture)".deb / \
    && rm -rf /tmp/drivers /usr/share/applications/cn*.desktop \
    && ldconfig \
    && ! ldd /usr/lib/cups/filter/rastertoufr2 /usr/bin/cnpkmoduleufr2r /usr/lib/libcanonufr2r.so.1 /usr/lib/libufr2filterr.so.1 | grep "not found"

COPY --from=airsane /usr/local/bin/airsaned /usr/local/bin/airsaned
COPY --from=sane /out /
COPY rootfs /
