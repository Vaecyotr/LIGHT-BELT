FROM ubuntu:22.04

ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
    dbus mpv pulseaudio pulseaudio-utils python3 python3-pip ca-certificates && \
    python3 -m pip install --no-cache-dir 'fastapi>=0.115' 'dbus-next==0.2.3' && \
    rm -rf /var/lib/apt/lists/*
RUN python3 -m pip install --no-cache-dir 'numpy==1.26.4'
RUN python3 -m pip install --no-cache-dir 'PyYAML==6.0.2'
WORKDIR /work
COPY run.sh /usr/local/bin/light-belt-audio-integration
RUN chmod +x /usr/local/bin/light-belt-audio-integration
ENTRYPOINT ["/usr/local/bin/light-belt-audio-integration"]
