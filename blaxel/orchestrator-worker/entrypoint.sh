#!/bin/sh
set -e
/usr/local/bin/sandbox-api &
# Wait for sandbox API (reserved port 8080)
i=0
while [ "$i" -lt 50 ]; do
  if nc -z 127.0.0.1 8080 2>/dev/null; then
    break
  fi
  i=$((i + 1))
  sleep 0.1
done
echo "Sandbox API ready"
exec python -m worker
