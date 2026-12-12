#!/usr/bin/env bash
# Confirms the kernel driver, the GStreamer encoder element, and real-time 1080p30 H.264 encode.
set -euo pipefail
echo "--- kernel driver ---";  ls -l /dev/mpp_service || { echo "No /dev/mpp_service: wrong kernel branch (need vendor)"; exit 1; }
echo "--- encoder element ---"; gst-inspect-1.0 mpph264enc >/dev/null && echo "mpph264enc OK"
echo "--- 10 s of 1080p30 (should finish in ~10 s or less) ---"
time gst-launch-1.0 -e videotestsrc num-buffers=300 \
  ! video/x-raw,width=1920,height=1080,framerate=30/1 ! videoconvert \
  ! mpph264enc bps=6000000 ! h264parse ! fakesink
