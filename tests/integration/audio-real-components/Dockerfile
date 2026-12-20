FROM ubuntu:22.04

ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
    dbus ffmpeg mpv pulseaudio pulseaudio-utils python3 python3-pip ca-certificates weston && \
    python3 -m pip install --no-cache-dir 'fastapi>=0.115' 'dbus-next==0.2.3' && \
    rm -rf /var/lib/apt/lists/*
RUN python3 -m pip install --no-cache-dir 'av==16.1.0' 'numpy==1.26.4' 'PyYAML==6.0.2' \
    'scipy==1.15.3' 'opencv-python-headless==4.11.0.86' 'soundfile==0.13.1'
WORKDIR /work
COPY run.sh /usr/local/bin/light-belt-audio-integration
RUN chmod +x /usr/local/bin/light-belt-audio-integration
ENTRYPOINT ["/usr/local/bin/light-belt-audio-integration"]
