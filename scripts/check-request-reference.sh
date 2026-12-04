#!/usr/bin/env bash
set -euo pipefail

probe() {
  printf 'header = "CF-Access-Client-Id: %s"\nheader = "CF-Access-Client-Secret: %s"\n' \
    "$CF_ACCESS_CLIENT_ID" "$CF_ACCESS_CLIENT_SECRET" |
    curl --config - --silent --show-error --max-time 15 \
      --output "$RUNNER_TEMP/dropbox-reference.json" \
      --write-out '%{http_code} %header{x-request-id} %header{cf-ray}\n' "$DROPBOX_URL$1"
}

read -r status success ray < <(probe /api/info)
[[ "$status" == 200 && "$success" =~ ^[a-f0-9]{16}$ ]]
printf 'Drop-box success HTTP %s, request %s, Ray %s\n' "$status" "$success" "$ray"

read -r status failure ray < <(probe /api/obs-reqid-probe)
[[ "$status" == 404 && "$failure" =~ ^[a-f0-9]{16}$ && "$failure" != "$success" ]]
jq -e --arg ref "$failure" '.code == "unknown_route" and .request_id == $ref and (.reason | contains($ref))' \
  "$RUNNER_TEMP/dropbox-reference.json" > /dev/null
printf 'Drop-box error HTTP %s, request %s, Ray %s\n' "$status" "$failure" "$ray"
