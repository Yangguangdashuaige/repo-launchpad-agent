FROM python:3.12-slim AS unpack
COPY orca-server-linux-x64.tar.gz /tmp/upstream.tar.gz
COPY orca-web-source.deb /tmp/upstream.deb
RUN mkdir -p /opt/orca /tmp/desktop && \
    tar -xzf /tmp/upstream.tar.gz -C /opt/orca --strip-components=1 && \
    dpkg-deb --fsys-tarfile /tmp/upstream.deb | tar -x -C /tmp/desktop -- ./opt/Orca/resources/app.asar.unpacked/out/renderer
RUN test -f /tmp/desktop/opt/Orca/resources/app.asar.unpacked/out/renderer/web-index.html

FROM python:3.12-slim
COPY --from=unpack /opt/orca /opt/orca
COPY --from=unpack /tmp/desktop/opt/Orca/resources/app.asar.unpacked/out/renderer /opt/orca-web
ENV HOME=/tmp/orca-home \
    XDG_CONFIG_HOME=/tmp/orca-home/config \
    XDG_DATA_HOME=/tmp/orca-home/data \
    XDG_STATE_HOME=/tmp/orca-home/state \
    XDG_CACHE_HOME=/tmp/orca-home/cache
USER 65534:65534
EXPOSE 6768
CMD ["/bin/sh", "-c", "mkdir -p \"$HOME\" && set -- /opt/orca/runtimes/node-*/bin/node && test \"$#\" -eq 1 && exec \"$1\" /opt/orca/orcad/orcad-server.js --bind 0.0.0.0 --port 6768 --web-client-root /opt/orca-web --no-pairing --refuse-public"]
