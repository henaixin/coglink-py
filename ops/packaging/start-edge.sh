#!/usr/bin/env bash
set -eu
cd -- "$(dirname -- "$0")"

edge_token=__EDGE_ENROLL_TOKEN__
if ! grep -Eq '^[[:space:]]*edge_token:[[:space:]]*[^[:space:]#]' edge.yaml 2>/dev/null ||
    grep -Eq "^[[:space:]]*edge_token:.*${edge_token}" edge.yaml; then
    echo '请补全 edge 注册令牌（edge.yaml 的 tokens.edge_token）' >&2
    exit 1
fi

test -x ./coglink-edge
umask 077
mkdir -p logs .tmp
export TMPDIR="$PWD/.tmp"
nohup ./coglink-edge run --config ./edge.yaml --no-gui --enroll-if-needed \
    </dev/null >>logs/edge.log 2>&1 &
exit 0
