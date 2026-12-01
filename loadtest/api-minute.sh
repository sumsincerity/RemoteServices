#!/usr/bin/env bash
set -eu

base_url=${1:-http://127.0.0.1:8000}
url="${base_url%/}/conversions"
ok=0
errors=0
printf 'Запрашиваю %s в течение минуты…\n' "$url"
SECONDS=0
while (( (remaining = 60 - SECONDS) > 0 )); do
  if status=$(curl --silent --show-error --output /dev/null --write-out '%{http_code}' \
      --max-time "$((remaining < 3 ? remaining : 3))" -- "$url") && [[ $status == 200 ]]; then
    ((ok += 1))
  else
    ((errors += 1))
    printf 'Запрос не прошёл (HTTP %s)\n' "$status" >&2
  fi
  sleep 0.5
done
printf 'Успешных запросов: %d, ошибок: %d\n' "$ok" "$errors"
(( errors == 0 ))
