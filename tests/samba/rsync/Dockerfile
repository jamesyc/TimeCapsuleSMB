# The rsync 3.x client tests/samba/rsync_device.py runs. macOS ships
# openrsync, which speaks protocol 29 and cannot parse a bracketed IPv6
# address in an rsync:// URL.
FROM ubuntu:26.04
RUN apt-get update \
    && apt-get install -y --no-install-recommends rsync \
    && rm -rf /var/lib/apt/lists/*
