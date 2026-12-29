#!/bin/sh
# Starts the dev stack in an agent platform env pod (.agent/project.yml env.up) and returns
# once the app answers. Safe to run again.
set -e
cd "$(dirname "$0")/.."

docker compose -f docker/docker-compose.dev.yml up -d

# The first start also migrates and downloads the demo photos
tries=0
until curl -fs -o /dev/null http://localhost:8888/ && curl -fs -o /dev/null http://localhost:8889/admin/login/; do
  tries=$((tries + 1))
  if [ "$tries" -ge 120 ]; then
    echo "env-up: the app did not answer within 10 minutes"
    docker compose -f docker/docker-compose.dev.yml logs --tail 50 photonix
    exit 1
  fi
  sleep 5
done
echo "env-up: ready"
