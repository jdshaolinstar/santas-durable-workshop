#!/usr/bin/env bash
# Local supervisor: restarts the worker whenever it dies (like a cloud platform would).
while true; do
  diagrid dev run -f dev.yaml --project santas-workshop --approve
  echo ">>> worker died, restarting in 2s (Diagrid will resume every in-flight toy)"; sleep 2
done
