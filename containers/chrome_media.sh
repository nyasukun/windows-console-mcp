#!/bin/sh
set -eu
/bin/sh /opt/console/pulse_setup.sh
python3 /opt/console/container_audio.py &
audio=$!
for attempt in 1 2 3 4 5 6 7 8 9 10; do
    [ ! -S /endpoint/socket/microphone.sock ] || break
    kill -0 "$audio"
    sleep .2
done
[ -S /endpoint/socket/microphone.sock ]
if [ -n "${ENDPOINT_VIRTUAL_CAMERA:-}" ]; then
    python3 /opt/console/virtual_camera.py &
    camera=$!
    for attempt in 1 2 3 4 5 6 7 8 9 10; do
        [ ! -S /endpoint/socket/camera.sock ] || break
        kill -0 "$camera"
        sleep .2
    done
    [ -S /endpoint/socket/camera.sock ]
fi
exec "$@"
