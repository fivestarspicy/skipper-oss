#!/bin/bash
# play every game in ~/collect/queue.txt (lines: "<name> <watch url> [collect flags]", default flags "--rate 2"),
# one after another.
# a game is done when ~/collect/<name>.done exists; the queue file can be appended to while this runs.
# start: setsid nohup bash run_queue.sh > ~/collect/queue.log 2>&1 < /dev/null &
cd ~/adswap-box || exit 1
while true; do
  next=""
  while read -r name url flags; do
    [ -z "$name" ] || [[ "$name" == \#* ]] && continue
    [ -e ~/collect/"$name".done ] && continue
    next="$name $url ${flags:---rate 2}"; break
  done < ~/collect/queue.txt
  [ -z "$next" ] && { echo "$(date +%T) queue empty"; sleep 300; continue; }
  read -r name url flags <<< "$next"
  echo "$(date +%T) start $name"
  .venv/bin/python -m adswap.collect "$url" "$name" $flags >> ~/collect/"$name".log 2>&1
  if grep -qE "video ended: done|tab left the recording" ~/collect/"$name".log; then
    touch ~/collect/"$name".done; echo "$(date +%T) done $name"
  elif grep -q "stream stuck: could not resume" ~/collect/"$name".log; then
    # reload never got back to where it was: the frames up to there are good, so sync them (no .failed)
    touch ~/collect/"$name".partial ~/collect/"$name".done; echo "$(date +%T) PARTIAL $name (see ~/collect/$name.log)"
  else
    echo "$(date +%T) FAILED $name (see ~/collect/$name.log); skipping"; touch ~/collect/"$name".failed ~/collect/"$name".done
  fi
done
