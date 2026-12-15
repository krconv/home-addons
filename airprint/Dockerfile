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
COPY rootfs /
