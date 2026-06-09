#!/usr/bin/env bash
# Start the three demo merchants on the ports the agent's merchants.json expects.
set -euo pipefail
cd "$(dirname "$0")"

start() {
  UCP_MENU="$1" UCP_SERVER_PORT="$2" uv run python server.py &
  echo "started $1 on $2 (pid $!)"
}

start trattoria-north-beach 8090
start sakura-izakaya        8091
start casa-verde-mex        8092

echo "All three merchants launched (8090/8091/8092). Press Ctrl-C to stop."
wait
