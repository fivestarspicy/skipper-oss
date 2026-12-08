#!/bin/sh
# keep the nature image fullscreen on the pi's hdmi, forever.
# --vo=drm draws straight to the display (no desktop needed on pi os lite).
# --loop-file=inf keeps mpv alive on a still image so hdmi 2 is never blank;
# switching the tv to this input is then just a cec command.
exec mpv --vo=drm --no-audio --loop-file=inf --image-display-duration=inf \
  --really-quiet "$(dirname "$0")/../assets/nature.jpg"
