#!/usr/bin/env bash
# End-to-end demo of the PaySplit API against a locally running server.
# Usage:  uvicorn main:app --port 8000 & ; bash demo.sh
set -euo pipefail

BASE="${BASE_URL:-http://127.0.0.1:8000}"
EMAIL="demo@paysplit.app"

echo "== 1. Register =="
REG=$(curl -s -X POST "$BASE/api/v1/auth/register" -H "Content-Type: application/json" \
  -d "{\"first_name\":\"Demo\",\"last_name\":\"User\",\"email\":\"$EMAIL\",\"password\":\"Password123!\",\"confirm_password\":\"Password123!\"}")
echo "$REG" | python -m json.tool
OTP=$(echo "$REG" | python -c "import sys,json;print(json.load(sys.stdin)['sandbox_verification_otp'])")

echo "== 2. Verify email =="
curl -s -X POST "$BASE/api/v1/auth/verify-email" -H "Content-Type: application/json" \
  -d "{\"email\":\"$EMAIL\",\"code\":\"$OTP\"}" | python -m json.tool

echo "== 3. Login =="
TOKEN=$(curl -s -X POST "$BASE/api/v1/auth/login" -H "Content-Type: application/json" \
  -d "{\"email\":\"$EMAIL\",\"password\":\"Password123!\"}" \
  | python -c "import sys,json;print(json.load(sys.stdin)['access_token'])")
AUTH="Authorization: Bearer $TOKEN"
echo "token acquired"

echo "== 4. Profile + KYC =="
curl -s -X PATCH "$BASE/api/v1/profile" -H "$AUTH" -H "Content-Type: application/json" \
  -d '{"country":"NG","phone_number":"+2348012345678","expected_salary_day":25}' | python -m json.tool
curl -s -X POST "$BASE/api/v1/kyc/verify" -H "$AUTH" -H "Content-Type: application/json" \
  -d '{"id_type":"nin","id_number":"70123456789","selfie_base64":"data:image/jpeg;base64,/9j/4AAQSkZJRgABAQEASABIAAD"}' | python -m json.tool

echo "== 5. Wallet + split rule =="
WALLET=$(curl -s -X POST "$BASE/api/v1/wallets" -H "$AUTH" -H "Content-Type: application/json" \
  -d '{"name":"House Savings","category":"Savings","target_amount_kobo":200000000}' \
  | python -c "import sys,json;print(json.load(sys.stdin)['id'])")
echo "wallet=$WALLET"
curl -s -X POST "$BASE/api/v1/split-rules" -H "$AUTH" -H "Content-Type: application/json" \
  -d "{\"name\":\"Save 200k\",\"destination_type\":\"wallet\",\"destination_id\":\"$WALLET\",\"allocation_method\":\"fixed\",\"allocation_value\":20000000,\"priority\":1,\"activate_immediately\":true}" | python -m json.tool

echo "== 6. Simulate salary pay-in =="
curl -s -X POST "$BASE/api/v1/sandbox/simulate-salary-payin" -H "$AUTH" -H "Content-Type: application/json" \
  -d '{"amount_kobo":60000000,"idempotency_key":"demo-salary","auto_split":true}' | python -m json.tool

echo "== 7. Dashboard / transactions / receipt =="
curl -s -H "$AUTH" "$BASE/api/v1/dashboard" | python -m json.tool | head -30
TX=$(curl -s -H "$AUTH" "$BASE/api/v1/transactions?limit=1" | python -c "import sys,json;print(json.load(sys.stdin)['items'][0]['id'])")
curl -s -H "$AUTH" "$BASE/api/v1/transactions/$TX/receipt" | python -m json.tool | head -20

echo "== 8. Statement export + reconcile =="
curl -s -H "$AUTH" "$BASE/api/v1/statements/export?format=csv" | head -5
curl -s -H "$AUTH" "$BASE/api/v1/ledger/reconcile" | python -m json.tool

echo "== Done =="
