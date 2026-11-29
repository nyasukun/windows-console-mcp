#!/bin/sh
set -eu
socket=${PULSE_SERVER#unix:}
mkdir -m 700 -p /tmp/console-pulse
runtime=$(mktemp -d /tmp/console-pulse/runtime.XXXXXX)
rm -f -- "$socket"
export PULSE_RUNTIME_PATH="$runtime"
export PULSE_SERVER
cat >"$runtime/endpoint.pa" <<EOF
.fail
load-module module-native-protocol-unix socket=$socket auth-anonymous=1
load-module module-null-sink sink_name=remote_speaker sink_properties=device.description=Console_Speaker channels=1 rate=48000
load-module module-null-sink sink_name=remote_mic sink_properties=device.description=Mic_Input channels=1 rate=48000
load-module module-remap-source master=remote_mic.monitor source_name=console_mic source_properties=device.description=Console_Microphone
set-default-sink remote_speaker
set-default-source console_mic
EOF
pulseaudio --daemonize=yes --exit-idle-time=-1 --disable-shm=yes --use-pid-file=no \
    --log-target=stderr -nF "$runtime/endpoint.pa"
