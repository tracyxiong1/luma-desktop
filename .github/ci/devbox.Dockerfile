# Only runtime packages are present when we test the installation.
FROM debian:bookworm-slim
COPY devbox-runtime.txt /tmp/runtime.txt
RUN apt-get update -qq \
    && xargs apt-get install -y -qq --no-install-recommends </tmp/runtime.txt \
    && rm -rf /var/lib/apt/lists/* /tmp/runtime.txt \
    && useradd --create-home --shell /bin/bash preview
USER preview
WORKDIR /home/preview
ENV HOME=/home/preview
