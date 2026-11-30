#!/usr/bin/env bash
# Demo: a delayed receipt from a previous drill round must never confirm or
# withdraw a channel of the current round.
#
#   Phase 1  reset  -> old ch-sports install/withdraw receipts get 404 while the
#                     new ch-news install keeps its slot/software path, and the
#                     current round's own receipt still works normally.
#   Phase 2  restart (docker compose restart) -> the drill starts empty again,
#                     op ids keep counting upwards, old receipts get 404.
#
# Usage:  bash scripts/demo-stale-ack.sh
#         SKIP_RESTART=1 bash scripts/demo-stale-ack.sh   # reset phase only
#         BASE=http://127.0.0.1:8000 COMPOSE="docker compose" ...
set -euo pipefail

BASE="${BASE:-http://127.0.0.1:8000}"
COMPOSE="${COMPOSE:-docker compose}"
BODY=$(mktemp)
trap 'rm -f "$BODY"' EXIT
STATUS=

call() { # call METHOD PATH [JSON]; prints body, leaves $STATUS
  local method=$1 path=$2 data=${3-}
  local -a args=(-sS -X "$method" -H 'Content-Type: application/json' -o "$BODY" -w '%{http_code}')
  [[ -n "$data" ]] && args+=(-d "$data")
  STATUS=$(curl "${args[@]}" "$BASE$path")
  cat "$BODY"
}

expect_status() { # expect_status CODE LABEL
  if [[ "$STATUS" != "$1" ]]; then
    echo "FAIL: $2 -> expected HTTP $1, got $STATUS" >&2
    echo "      body: $(cat "$BODY")" >&2
    exit 1
  fi
  echo "OK: $2 -> HTTP $1"
}

field() { python3 -c 'import json,sys; print(json.load(sys.stdin)[sys.argv[1]])' "$1"; }
pending_op() { # pending_op CHANNEL  (reads /operations JSON)
  python3 -c '
import json, sys
ch = sys.argv[1]
ops = json.load(sys.stdin)
print(next(o["op_id"] for o in ops if o["channel"] == ch and o["state"] == "pending"))
' "$1"
}
max_op() { python3 -c 'import json,sys; print(max(o["op_id"] for o in json.load(sys.stdin)))'; }

echo "== prerequisites: service reachable, fresh-ish state =="
call GET /state >/dev/null
echo "state_dir=$(call GET /admin/status | field state_dir) session=$(call GET /admin/status | field session)"

echo
echo "== PHASE 1: reset while a ch-sports install is pending =="
echo "-- 1a. reset and start round 1 with ch-sports + ch-news"
call POST /admin/reset
call PUT /selection '{"channels": ["ch-sports", "ch-news"]}' >/dev/null
OLD_SPORTS=$(call GET '/operations?pending_only=true' | pending_op ch-sports)
OLD_NEWS=$(call GET '/operations?pending_only=true' | pending_op ch-news)
echo "round-1 pending ops: ch-sports=$OLD_SPORTS ch-news=$OLD_NEWS"

echo "-- 1b. reset -> round 2 starts empty; op ids keep counting (no reuse)"
call POST /admin/reset
call PUT /selection '{"channels": ["ch-news"]}' >/dev/null
NEW_NEWS=$(call GET /channels/ch-news | field op_id)
echo "round-2 ch-news install op=$NEW_NEWS (old ch-sports op=$OLD_SPORTS)"
if [[ "$NEW_NEWS" == "$OLD_SPORTS" || "$NEW_NEWS" == "$OLD_NEWS" ]]; then
  echo "FAIL: op id was reused across reset" >&2
  exit 1
fi
echo "OK: no op id reused"

echo "-- 1c. send a packet before confirmation: it must forward in software"
call POST /channels/ch-news/packets '{"seq": 1, "payload": "current-round"}' >/dev/null
BEFORE=$(call GET /channels/ch-news)
BEFORE_SLOTS=$(call GET /slots)
BEFORE_PKT=$(call GET /channels/ch-news/packets/1)
echo "news before stale ack: $(echo "$BEFORE" | python3 -c 'import json,sys;d=json.load(sys.stdin);print(d["table_state"], d["forwarding"], "slot", d["slot"])')"

echo "-- 1d. deliver the delayed ch-sports install receipt from round 1"
call POST "/operations/$OLD_SPORTS/ack" '{"success": true, "note": "late from round 1"}'
expect_status 404 "stale install receipt"

echo "-- 1e. nothing changed: slot, state, forwarding, packet record"
AFTER=$(call GET /channels/ch-news)
AFTER_SLOTS=$(call GET /slots)
AFTER_PKT=$(call GET /channels/ch-news/packets/1)
[[ "$BEFORE" == "$AFTER" ]] || { echo "FAIL: channel state changed" >&2; exit 1; }
[[ "$BEFORE_SLOTS" == "$AFTER_SLOTS" ]] || { echo "FAIL: slots changed" >&2; exit 1; }
[[ "$BEFORE_PKT" == "$AFTER_PKT" ]] || { echo "FAIL: packet record changed" >&2; exit 1; }
echo "OK: channel, slots and packet record unchanged"
echo "$AFTER" | python3 -c 'import json,sys;d=json.load(sys.stdin);print("news after stale ack:", d["table_state"], d["forwarding"], "slot", d["slot"])'

echo "-- 1f. a stale withdraw receipt gets 404 too"
# Complete round 2's install, issue a withdraw, then reset while it is pending.
call POST "/operations/$NEW_NEWS/ack" '{"success": true}' >/dev/null
expect_status 200 "round-2 install receipt"
STALE_WD=$(call POST /channels/ch-news/withdraw | field op_id)
call POST /admin/reset >/dev/null
echo "stale withdraw op=$STALE_WD from the previous round"
call PUT /selection '{"channels": ["ch-news"]}' >/dev/null
BEFORE_WD=$(call GET /state)
call POST "/operations/$STALE_WD/ack" '{"success": true}'
expect_status 404 "stale withdraw receipt"
[[ "$BEFORE_WD" == "$(call GET /state)" ]] || { echo "FAIL: stale withdraw touched new round" >&2; exit 1; }
echo "OK: current round unchanged by stale withdraw receipt"

echo "-- 1g. the current round's receipt is processed normally"
CUR_OP=$(call GET /channels/ch-news | field op_id)
call POST "/operations/$CUR_OP/ack" '{"success": true}' >/dev/null
expect_status 200 "current install receipt"
echo "news now: $(call GET /channels/ch-news | python3 -c 'import json,sys;d=json.load(sys.stdin);print(d["table_state"], d["forwarding"], "slot", d["slot"])')"

echo
echo "== PHASE 2: restart the service (same data volume) =="
if [[ "${SKIP_RESTART:-0}" == "1" ]]; then
  echo "SKIP_RESTART=1 -> restart phase skipped"
  exit 0
fi

echo "-- 2a. leave a pending install in the current round"
call PUT /selection '{"channels": ["ch-sports", "ch-news"]}' >/dev/null
STALE_AFTER_RESTART=$(call GET '/operations?pending_only=true' | pending_op ch-sports)
BEFORE_MAX=$(call GET /operations | max_op)
echo "pending before restart: op=$STALE_AFTER_RESTART (max known op=$BEFORE_MAX)"

restart_service() {
  if [[ -n "${RESTART_CMD:-}" ]]; then
    bash -c "$RESTART_CMD"      # e.g. a systemd/supervisor helper for local tests
  elif command -v docker >/dev/null 2>&1; then
    echo "-- 2b. docker compose restart iptv"
    $COMPOSE restart iptv
  else
    echo "docker/RESTART_CMD not available; restart phase skipped." >&2
    echo "Run on a host with Docker: docker compose up -d, then this script." >&2
    return 1
  fi
}
if ! restart_service; then
  exit 0
fi

for _ in $(seq 1 60); do
  curl -sf -o /dev/null "$BASE/admin/status" && break
  sleep 1
done

echo "-- 2c. drill is empty again, op ids continue above the old maximum"
STATE=$(call GET /state)
echo "$STATE" | python3 -c 'import json,sys;d=json.load(sys.stdin);print("after restart: session", d["session"], "packets", d["packet_count"], "pending", len(d["pending_operations"]))'
call PUT /selection '{"channels": ["ch-news"]}' >/dev/null
NEW_AFTER_RESTART=$(call GET /channels/ch-news | field op_id)
echo "new op after restart=$NEW_AFTER_RESTART (old pending op=$STALE_AFTER_RESTART)"
if (( NEW_AFTER_RESTART <= BEFORE_MAX )); then
  echo "FAIL: op id reused after restart" >&2
  exit 1
fi
echo "OK: op id continued above $BEFORE_MAX"

echo "-- 2d. old receipt after restart gets 404 and changes nothing"
BEFORE2=$(call GET /channels/ch-news)
BEFORE2_STATE=$(call GET /state)
call POST "/operations/$STALE_AFTER_RESTART/ack" '{"success": true, "note": "late after restart"}'
expect_status 404 "stale receipt after restart"
[[ "$BEFORE2" == "$(call GET /channels/ch-news)" ]] || { echo "FAIL: channel changed" >&2; exit 1; }
[[ "$BEFORE2_STATE" == "$(call GET /state)" ]] || { echo "FAIL: state changed" >&2; exit 1; }
echo "OK: state unchanged after stale receipt"

echo "-- 2e. current receipt after restart is processed normally"
call POST "/operations/$NEW_AFTER_RESTART/ack" '{"success": true}' >/dev/null
expect_status 200 "current receipt after restart"
call GET /channels/ch-news | python3 -c 'import json,sys;d=json.load(sys.stdin);print("news after restart+ack:", d["table_state"], d["forwarding"], "slot", d["slot"])'

echo
echo "DEMO: PASS"
