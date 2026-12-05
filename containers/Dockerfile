FROM ubuntu:26.04 AS common
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends python3 ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY containers/relay.py /opt/console/relay.py

FROM common AS linux
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    openssh-server iproute2 curl dnsutils procps nano tmux \
    && mkdir -p /run/sshd && rm -f /etc/ssh/ssh_host_* && rm -rf /var/lib/apt/lists/*
ENV TERM=xterm-256color
CMD ["python3", "/opt/console/relay.py", "22", "/usr/sbin/sshd", "-D", "-e", "-f", "/endpoint/ssh/sshd_config"]

FROM common AS browser
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends curl \
    && curl -fSL --retry 3 https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb -o /tmp/chrome.deb \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends /tmp/chrome.deb fonts-noto-cjk pulseaudio ffmpeg python3-pil libvulkan1 libegl1 libgl1 \
    && rm -f /tmp/chrome.deb && rm -rf /var/lib/apt/lists/*
COPY containers/chrome_pipe.py containers/chrome_media.sh containers/pulse_setup.sh containers/container_audio.py containers/virtual_camera.py /opt/console/
LABEL windows-console.chrome-extensions=1 windows-console.media=3
ENV HOME=/endpoint/home
CMD ["python3", "/opt/console/relay.py", "9222", "/bin/sh", "/opt/console/chrome_media.sh", "python3", "/opt/console/chrome_pipe.py", "google-chrome-stable", "--headless=new", "--no-sandbox", "--disable-dev-shm-usage", "--disable-background-networking", "--disable-sync", "--no-first-run", "--no-default-browser-check", "--remote-debugging-address=127.0.0.1", "--remote-debugging-port=9222", "--remote-debugging-pipe", "--enable-unsafe-extension-debugging", "--user-data-dir=/endpoint/home/chrome", "--window-size=1365,900", "about:blank"]
