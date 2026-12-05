#!/usr/bin/env bash
# End-to-end demo of accessible museum group bookings and joint swap plans.
# Usage: ./examples/demo_tour.sh [base_url]
set -euo pipefail

BASE="${1:-http://127.0.0.1:8000}"
J() { python3 -c 'import sys,json; print(json.load(sys.stdin)["'"$1"'"])'; }

echo "== 1. 馆务登记四个讲解场次（普通席/轮椅位） =="
mk_session() {
  curl -s -X POST "$BASE/api/tour/sessions" -H 'Content-Type: application/json' \
    -d "{\"title\":\"$1\",\"planned_start_at\":\"$2\",\"planned_end_at\":\"$3\",\"capacity_regular\":10,\"capacity_wheelchair\":2}"
}
A=$(mk_session "陶瓷馆 09:00" 2030-03-10T09:00:00Z 2030-03-10T10:00:00Z | J session_id)
B=$(mk_session "青铜馆 10:00" 2030-03-10T10:00:00Z 2030-03-10T11:00:00Z | J session_id)
D=$(mk_session "书画馆 09:00" 2030-03-10T09:00:00Z 2030-03-10T10:00:00Z | J session_id)
E=$(mk_session "玉器馆 10:00" 2030-03-10T10:00:00Z 2030-03-10T11:00:00Z | J session_id)
echo "sessions: A=$A B=$B D=$D E=$E"

echo "== 2. 两个满额团分别报名 [A,B] 与 [D,E] =="
G1=$(curl -s -X POST "$BASE/api/tour/bookings" -H 'Content-Type: application/json' \
  -d "{\"leader_name\":\"领队甲\",\"regular_count\":8,\"wheelchair_count\":2,\"route\":[\"$A\",\"$B\"]}" | J booking_id)
G2=$(curl -s -X POST "$BASE/api/tour/bookings" -H 'Content-Type: application/json' \
  -d "{\"leader_name\":\"领队乙\",\"regular_count\":8,\"wheelchair_count\":2,\"route\":[\"$D\",\"$E\"]}" | J booking_id)
echo "bookings: $G1 (甲), $G2 (乙)"

echo "== 3. 发起联合换场：逐团互换，顺位 1 即对调；单独看任一团都办不了 =="
PLAN=$(curl -s -X POST "$BASE/api/tour/swap-plans" -H 'Content-Type: application/json' \
  -d "{\"confirm_deadline\":\"2030-03-10T08:00:00Z\",\"groups\":[
    {\"booking_id\":\"$G1\",\"candidates\":[{\"route\":[\"$D\",\"$E\"]},{\"route\":[\"$A\",\"$B\"]}]},
    {\"booking_id\":\"$G2\",\"candidates\":[{\"route\":[\"$A\",\"$B\"]},{\"route\":[\"$D\",\"$E\"]}]}]}" \
  | J plan_id)
echo "swap plan: $PLAN (待确认期间原票仍在名单上)"
curl -s "$BASE/api/tour/sessions/$A/roster" | python3 -m json.tool

echo "== 4. 两团分别同意 =="
curl -s -X POST "$BASE/api/tour/swap-plans/$PLAN/accept" -H 'Content-Type: application/json' \
  -d "{\"booking_id\":\"$G1\"}" >/dev/null
curl -s -X POST "$BASE/api/tour/swap-plans/$PLAN/accept" -H 'Content-Type: application/json' \
  -d "{\"booking_id\":\"$G2\"}" | python3 -m json.tool

echo "== 5. 换票后按报名号查新行程、查场次名单（整批切换，无中间态） =="
curl -s "$BASE/api/tour/bookings/$G1" | python3 -m json.tool
curl -s "$BASE/api/tour/sessions/$A/roster" | python3 -m json.tool

echo "== 6. 重复提交同一决定：幂等，只看到一次决定和同一结果 =="
curl -s -X POST "$BASE/api/tour/swap-plans/$PLAN/accept" -H 'Content-Type: application/json' \
  -d "{\"booking_id\":\"$G2\"}" | python3 -m json.tool
