#!/usr/bin/env bash
set -euo pipefail

project="firm-payments-smoke-$$"
export POSTGRES_PORT=0
export API_PORT=0

cleanup() {
  docker compose -p "$project" down --volumes --remove-orphans
}
trap cleanup EXIT

docker compose -p "$project" up --build --detach --wait
docker compose -p "$project" exec -T api python -m firm_payments.seed

api_port="$(docker compose -p "$project" port api 8000 | awk -F: 'END {print $NF}')"
base_url="http://127.0.0.1:${api_port}"

curl --silent --show-error --fail "$base_url/health"
printf '\n'
response="$(curl --silent --show-error --fail \
  -H 'Content-Type: application/json' \
  --data-binary @sample_request.json \
  "$base_url/v1/bulk-payments")"
expected='{"payment_count":3,"total_amount":"13251.25"}'
if [[ "$response" != "$expected" ]]; then
  printf 'Unexpected payment response: %s\nExpected: %s\n' "$response" "$expected" >&2
  exit 1
fi
printf '%s\n' "$response"
