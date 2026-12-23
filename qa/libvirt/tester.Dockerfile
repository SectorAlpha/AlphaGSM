# Functional validation for the trusted Linux guest tester, not VM acceptance.
FROM ubuntu:24.04
ENV DEBIAN_FRONTEND=noninteractive LANG=C.UTF-8 LC_ALL=C.UTF-8 PYTHONDONTWRITEBYTECODE=1
RUN apt-get update -qq \
 && apt-get install -y --no-install-recommends ca-certificates python3 python3-venv openjdk-21-jre-headless util-linux \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --create-home --uid 10001 --shell /bin/bash qa \
 && mkdir -p /opt/alphagsm-qa /opt/alphagsm-qa-tools /run/alphagsm-qa
COPY requirements-runtime.txt /opt/qa-requirements.txt
RUN python3 -m venv /opt/qa-python && /opt/qa-python/bin/pip install --no-cache-dir -r /opt/qa-requirements.txt
COPY alphagsm /opt/alphagsm-qa/entry.py
COPY src /opt/alphagsm-qa/src
COPY src/core/qa/guest/minecraft_scenario.py.txt /opt/alphagsm-qa/scenario.py
RUN printf '#!/bin/sh\nexec /opt/qa-python/bin/python3 /opt/alphagsm-qa/entry.py "$@"\n' > /opt/alphagsm-qa/alphagsm \
 && chmod 555 /opt/alphagsm-qa/alphagsm /opt/alphagsm-qa/scenario.py
# This exact approved game input matches the repository's existing 1.21.11 CI selection.
ARG MINECRAFT_URL=https://piston-data.mojang.com/v1/objects/64bb6d763bed0a9f1d632ec347938594144943ed/server.jar
RUN python3 -c 'import sys,urllib.request; urllib.request.urlretrieve(sys.argv[1],sys.argv[2])' "$MINECRAFT_URL" /opt/alphagsm-qa/minecraft_server.jar \
 && chmod 444 /opt/alphagsm-qa/minecraft_server.jar
ENTRYPOINT ["/usr/bin/python3", "/opt/alphagsm-qa/scenario.py"]
CMD ["21", "268435456", "240", "900", "4096"]
