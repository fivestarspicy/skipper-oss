#!/bin/sh
# runs ON THE PI. records the capture card to h264 in back-to-back chunks, so a
# dropout (card vanishing) only loses one chunk and the recorder keeps trying.
# usage: record-chunks.sh <name> [chunk_seconds] [n_chunks]
# output: ~/recordings/<date>_<name>-cN.mp4 ; log: ~/recordings/chunks.log
# stops early if the pi's disk has < 5gb free.
NAME=${1:?usage: record-chunks.sh <name> [chunk_seconds] [n_chunks]}
CHUNK=${2:-1200}
N=${3:-9}
OUT="$HOME/recordings"
LOG="$OUT/chunks.log"
mkdir -p "$OUT"
i=1
while [ "$i" -le "$N" ]; do
  FREE=$(df -k "$OUT" | awk 'NR==2{print $4}')
  if [ "$FREE" -lt 5242880 ]; then echo "$(date '+%F %T') STOP: low disk" >> "$LOG"; exit 0; fi
  AUD=$(arecord -l | awk '/Hagibis/{gsub(":","",$2); print $2}')
  if [ ! -e /dev/video0 ] || [ -z "$AUD" ]; then
    echo "$(date '+%F %T') chunk $i: CARD MISSING, retry in 30s" >> "$LOG"; sleep 30; continue
  fi
  F="$OUT/$(date +%Y-%m-%d_%H%M)_$NAME-c$i.mp4"
  echo "$(date '+%F %T') chunk $i/$N start -> $F" >> "$LOG"
  T0=$(date +%s)
  ffmpeg -nostdin -hide_banner -loglevel error \
    -f v4l2 -input_format mjpeg -video_size 1280x720 -framerate 30 -i /dev/video0 \
    -f alsa -i "hw:$AUD,0" -t "$CHUNK" \
    -c:v libx264 -preset veryfast -crf 23 -pix_fmt yuv420p -c:a aac -b:a 128k "$F" 2>>"$LOG"
  RC=$?
  ELAPSED=$(( $(date +%s) - T0 ))
  echo "$(date '+%F %T') chunk $i/$N exit=$RC ran=${ELAPSED}s size=$(du -h "$F" 2>/dev/null | cut -f1)" >> "$LOG"
  # a chunk that died early (card dropped) doesn't count: delete it, back off, retry the same slot
  if [ "$ELAPSED" -lt $((CHUNK / 2)) ]; then rm -f "$F"; sleep 30; continue; fi
  i=$((i + 1))
done
echo "$(date '+%F %T') done" >> "$LOG"
