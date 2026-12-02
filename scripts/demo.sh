#!/usr/bin/env bash
# 演示脚本：工价登记/调价 → 领针锁价 → 缺价退回补价 → 跨色断线核针 → 调价后续绣 → 按批结工费
# 用法：先启动服务（docker compose up 或 uvicorn app.main:app），再执行 bash scripts/demo.sh
set -euo pipefail
BASE="${BASE:-http://localhost:8000}"

step() { printf '\n\033[1m== %s ==\033[0m\n' "$1"; }

step "1. 建绣框「牡丹图」：红1000(1-1000) / 金800(1001-1800) / 蓝500(1801-2300)"
curl -s -X POST "$BASE/frames" -H 'Content-Type: application/json' -d '{
  "name": "牡丹图",
  "segments": [
    {"color": "红", "stitch_count": 1000},
    {"color": "金", "stitch_count": 800},
    {"color": "蓝", "stitch_count": 500}
  ]}'
echo

step "2. 登记价目表（草稿，校验期）：红5厘/金6厘/蓝7厘——机台仍可照常领针"
curl -s -X POST "$BASE/price-lists" -H 'Content-Type: application/json' -d '{
  "note": "初版工价",
  "entries": [
    {"color": "红", "price_li": 5},
    {"color": "金", "price_li": 6},
    {"color": "蓝", "price_li": 7}
  ]}'
echo

step "3. 校验通过，整表生效（旧表若有则整表 superseded）"
curl -s -X POST "$BASE/price-lists/1/validate"; echo

step "4. 领第一批（1-1500，跨红/金），锁定当时单价"
curl -s -X POST "$BASE/frames/1/batches" -H 'Content-Type: application/json' \
  -d '{"request_id": "M01-0001", "max_stitches": 1500, "machine_id": "M-01"}'
echo

step "5. 第一批整批完工 → 按锁定单价结算（红1000×5 + 金500×6 = 8000厘）"
curl -s -X POST "$BASE/batches/1/complete"; echo
curl -s "$BASE/batches/1/wage"; echo

step "6. 调价：红5→8厘、金6→9厘、蓝7→10厘；先草稿、校验通过后整表生效"
curl -s -X POST "$BASE/price-lists" -H 'Content-Type: application/json' -d '{
  "note": "旺季调价",
  "entries": [
    {"color": "红", "price_li": 8},
    {"color": "金", "price_li": 9},
    {"color": "蓝", "price_li": 10}
  ]}'
echo
curl -s -X POST "$BASE/price-lists/2/validate"; echo
echo "旧表状态："; curl -s "$BASE/price-lists/1"; echo

step "7. 领第二批（1501-2300，跨金/蓝）→ 按新价锁定"
curl -s -X POST "$BASE/frames/1/batches" -H 'Content-Type: application/json' \
  -d '{"request_id": "M01-0002", "max_stitches": 1000, "machine_id": "M-01"}'
echo

step "8. 第二批报断线 → 待结算，列出待核范围"
curl -s -X POST "$BASE/batches/2/break"; echo
curl -s "$BASE/batches/2/wage"; echo

step "9. 跨色核针：核定最后绣好第 1700 针（本批 1501-1700：金200针、蓝0针）"
curl -s -X POST "$BASE/batches/2/verify" -H 'Content-Type: application/json' \
  -d '{"confirmed_stitch": 1700}'
echo
echo "故障批工费（只算首针到核定针位，按领批时锁价）："
curl -s "$BASE/batches/2/wage"; echo

step "10. 缺价退回演示：第三版价目表漏登蓝色，同号领针被退回并指出缺色"
curl -s -X POST "$BASE/price-lists" -H 'Content-Type: application/json' -d '{
  "note": "漏登蓝色的草稿",
  "entries": [{"color": "红", "price_li": 8}, {"color": "金", "price_li": 9}]}'
echo
curl -s -X POST "$BASE/price-lists/3/validate"; echo
curl -s -X POST "$BASE/frames/1/batches" -H 'Content-Type: application/json' \
  -d '{"request_id": "M01-0003", "max_stitches": 800, "machine_id": "M-01"}'
echo

step "11. 补价（蓝10厘）整表生效后，用原请求号 M01-0003 再领成功"
curl -s -X POST "$BASE/price-lists" -H 'Content-Type: application/json' -d '{
  "note": "补登蓝色",
  "entries": [
    {"color": "红", "price_li": 8},
    {"color": "金", "price_li": 9},
    {"color": "蓝", "price_li": 10}
  ]}'
echo
curl -s -X POST "$BASE/price-lists/4/validate"; echo
curl -s -X POST "$BASE/frames/1/batches" -H 'Content-Type: application/json' \
  -d '{"request_id": "M01-0003", "max_stitches": 800, "machine_id": "M-01"}'
echo

step "12. 续绣批完工：重领部分按重领时的新价（金9厘/蓝10厘）结算"
curl -s -X POST "$BASE/batches/3/complete"; echo
curl -s "$BASE/batches/3/wage"; echo

step "13. 绣框各批工费一览（按批号查，含各色确认针数、锁定单价、总工费）"
curl -s "$BASE/frames/1/wages"; echo

step "14. 旧卷兼容：在独立空卷上演示——未启用价目表时领的批没有工价记录 → 未计价"
LEGACY_BASE="${LEGACY_BASE:-}"
if [ -z "$LEGACY_BASE" ]; then
  echo "（未提供 LEGACY_BASE，跳过；该场景由 pytest 用例 test_legacy_batch_without_prices_shows_unpriced 覆盖）"
else
  curl -s -X POST "$LEGACY_BASE/frames" -H 'Content-Type: application/json' \
    -d '{"name": "旧卷绣框", "segments": [{"color": "红", "stitch_count": 100}]}'
  echo
  curl -s -X POST "$LEGACY_BASE/frames/1/batches" -H 'Content-Type: application/json' \
    -d '{"request_id": "OLD-0001", "max_stitches": 100, "machine_id": "M-02"}'
  echo
  curl -s -X POST "$LEGACY_BASE/batches/1/complete"; echo
  curl -s "$LEGACY_BASE/batches/1/wage"; echo
fi
