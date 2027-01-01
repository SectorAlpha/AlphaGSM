FROM ubuntu:26.04 AS console-probe-build

RUN apt-get update \
    && apt-get install -y --no-install-recommends gcc-mingw-w64-x86-64 \
    && rm -rf /var/lib/apt/lists/*
COPY src/gamemodules/wreckfestserver/console_probe.c /tmp/console_probe.c
RUN x86_64-w64-mingw32-gcc -O2 -Wall -Wextra -Werror -municode -mwindows \
    /tmp/console_probe.c -o /tmp/wreckfest-console-probe.exe -lshell32

# The integration image inherits this stage and needs Noble's libstdc++5:i386.
FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive
ENV WINEPREFIX=/opt/wine
ENV DISPLAY=""
ENV WINEDLLOVERRIDES="winex11.drv="
ENV WINEDEBUG=-all
ENV SDL_VIDEODRIVER=offscreen
ENV SDL_AUDIODRIVER=dummy

RUN dpkg --add-architecture i386 \
    && apt-get update \
    && apt-get install -y --no-install-recommends \
        bash \
        bsdutils \
        ca-certificates \
        cabextract \
        curl \
        fontconfig \
        lib32gcc-s1 \
        lib32stdc++6 \
        libatomic1 \
        libgdiplus \
        libsdl2-2.0-0 \
        libcurl4-gnutls-dev \
        libcurl3t64-gnutls:i386 \
        libpulse0 \
        python3 \
        procps \
        unzip \
        wget \
        winbind \
        winetricks \
        wine64 \
        wine32:i386 \
        xauth \
        xvfb \
    && rm -rf /var/lib/apt/lists/*

# Keep the legacy 32-bit Steam loader name without installing the i386 dev
# package, whose shared curl-config path conflicts with the amd64 package.
RUN ln -sf libcurl.so.4 /usr/lib/i386-linux-gnu/libcurl.so

RUN set -eu; \
    export DISPLAY=:99; \
    export WINEDLLOVERRIDES=; \
    Xvfb :99 -screen 0 1024x768x16 -nolisten tcp >/tmp/alphagsm-xvfb.log 2>&1 & \
    xvfb_pid=$!; \
    trap 'kill "${xvfb_pid}" >/dev/null 2>&1 || true' EXIT; \
    attempt=0; \
    while [ ! -S /tmp/.X11-unix/X99 ]; do \
        attempt=$((attempt + 1)); \
        [ "${attempt}" -lt 100 ] || { cat /tmp/alphagsm-xvfb.log; exit 1; }; \
        sleep 0.1; \
    done; \
    wineboot --init; \
    winetricks -q win10; \
    (winetricks -q --force corefonts || true); \
    winetricks -q --force vcrun2019; \
    winetricks -q --force vcrun2022; \
    wineserver --kill || true; \
    rm -rf /tmp/wine-* /tmp/alphagsm-xvfb.log

RUN wget -q \
        "https://dl.winehq.org/wine/wine-mono/8.1.0/wine-mono-8.1.0-x86.msi" \
        -O /tmp/wine-mono.msi \
    && wine msiexec /i /tmp/wine-mono.msi /qn \
    && (wineserver --kill || true) \
    && rm -f /tmp/wine-mono.msi \
    && rm -rf /tmp/wine-*

COPY scripts/install_proton.sh /tmp/install_proton.sh
COPY scripts/select_proton_asset.py /tmp/select_proton_asset.py
RUN --mount=type=secret,id=gh_token \
    GITHUB_TOKEN="$(cat /run/secrets/gh_token 2>/dev/null || true)" \
    PROTON_GE_DIR=/opt/proton-ge \
    bash /tmp/install_proton.sh proton \
    && ln -s /opt/proton-ge /opt/proton \
    && chown -R root:root /opt/proton-ge /opt/proton \
    && rm -f /tmp/install_proton.sh /tmp/select_proton_asset.py

COPY docker/wine-proton/entrypoint.sh /usr/local/bin/alphagsm-wine-proton-entrypoint
COPY --from=console-probe-build /tmp/wreckfest-console-probe.exe /usr/local/lib/alphagsm/wreckfest-console-probe.exe

RUN chmod +x /usr/local/bin/alphagsm-wine-proton-entrypoint \
    && mkdir -p /srv/server

WORKDIR /srv/server

ENTRYPOINT ["/usr/local/bin/alphagsm-wine-proton-entrypoint"]
CMD ["cmd.exe", "/c", "echo", "AlphaGSM wine-proton runtime ready"]
