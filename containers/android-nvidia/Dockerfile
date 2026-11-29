FROM budtmo/docker-android@sha256:99851f85a033a48da8c2cee48ef9a85d1bfad8dd84822f5bc62c01865ce5356f

USER root
RUN apt-get -qq update && apt-get -qq install -y --no-install-recommends xserver-xorg-core mesa-utils && rm -rf /var/lib/apt/lists/*
RUN apt-get -qq update && apt-get -qq install -y --no-install-recommends wmctrl python3-pil pulseaudio && rm -rf /var/lib/apt/lists/*
COPY containers/android-nvidia/patch-runtime.py /tmp/patch-runtime.py
RUN python3 /tmp/patch-runtime.py /home/androidusr/docker-android/cli/src/device/emulator.py \
    && rm /tmp/patch-runtime.py \
    && install -d -m 0750 -o 1300 -g 1301 /home/androidusr/emulator /home/androidusr/.android
COPY containers/relay.py containers/pulse_setup.sh containers/container_audio.py containers/virtual_camera.py containers/android-nvidia/start.py /opt/
LABEL windows-console.android-dns=2
ENTRYPOINT ["python3", "/opt/start.py"]
CMD []
