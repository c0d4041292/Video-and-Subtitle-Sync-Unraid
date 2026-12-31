#!/bin/bash
# Runs the checker and its status page together. If either one stops, the container stops, and Docker restarts it.
python /app/web/server.py &
# Lowest CPU priority, so that other containers come first.
nice -n 19 python -m subsync &
trap 'kill $(jobs -p) 2>/dev/null; wait; exit 0' TERM INT
wait -n
code=$?
echo "The checker or the status page stopped (code $code)."
kill $(jobs -p) 2>/dev/null
wait
exit 1
