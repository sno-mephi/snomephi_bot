#!/bin/sh
set -eu
cd "$(dirname "$0")"
test -s .env
test -s token
mkdir -p data
docker build -t sno-test:local .
docker run -d --name sno-test --restart unless-stopped \
    --user "$(stat -c '%u:%g' data)" --read-only --cap-drop ALL \
    --security-opt no-new-privileges --memory 384m --pids-limit 64 \
    --stop-timeout 75 --log-opt max-size=5m --log-opt max-file=3 \
    --env-file .env --env TOKEN_FILE=/run/token --env DATA_DIR=/data \
    --mount "type=bind,src=$PWD/data,dst=/data" \
    --mount "type=bind,src=$PWD/token,dst=/run/token,readonly" \
    --health-cmd 'python -B -c "import sqlite3,time; db=sqlite3.connect(\"file:/data/sno.sqlite?mode=ro\",uri=True); assert time.time()-int(dict(db.execute(\"select key,value from meta\"))[\"poll\"])<120"' \
    --health-interval=30s --health-timeout=8s --health-start-period=50s \
    sno-test:local
