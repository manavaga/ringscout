#!/usr/bin/env bash
# Provision & update RingScout telephony and admin secrets inside Google Cloud Secret Manager.
# Reads credentials strictly via stdin from ~/.config/ringscout/pstn_carrier.json (0600) —
# NEVER passes secret values on command-line arguments or writes them into the repository.
set -euo pipefail

PROJECT_ID="${GCP_PROJECT_ID:-manav-chub}"
CARRIER_JSON="${HOME}/.config/ringscout/pstn_carrier.json"

echo "==> Verifying Secret Manager API in project '${PROJECT_ID}'..."
gcloud services enable secretmanager.googleapis.com --project="${PROJECT_ID}" --quiet

upsert_secret() {
  local secret_name="$1"
  local secret_val="$2"
  if [[ -z "${secret_val}" ]]; then
    return 0
  fi
  if ! gcloud secrets describe "${secret_name}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
    gcloud secrets create "${secret_name}" \
      --replication-policy="automatic" \
      --project="${PROJECT_ID}" \
      --quiet
  fi
  printf '%s' "${secret_val}" | gcloud secrets versions add "${secret_name}" \
    --data-file=- \
    --project="${PROJECT_ID}" \
    --quiet >/dev/null
  echo "  ✓ Synced Secret Manager secret: ${secret_name}"
}

if [[ -f "${CARRIER_JSON}" ]]; then
  V_ID="$(python3 -c 'import json, pathlib; print(json.loads(pathlib.Path.home().joinpath(".config/ringscout/pstn_carrier.json").read_text()).get("auth_id",""))')"
  V_TOK="$(python3 -c 'import json, pathlib; print(json.loads(pathlib.Path.home().joinpath(".config/ringscout/pstn_carrier.json").read_text()).get("auth_token",""))')"
  V_FROM="$(python3 -c 'import json, pathlib; print(json.loads(pathlib.Path.home().joinpath(".config/ringscout/pstn_carrier.json").read_text()).get("from_number",""))')"
  upsert_secret "ringscout-vobiz-auth-id" "${V_ID}"
  upsert_secret "ringscout-vobiz-auth-token" "${V_TOK}"
  upsert_secret "ringscout-vobiz-from-number" "${V_FROM}"
else
  echo "⚠️  ${CARRIER_JSON} not found; using existing Secret Manager values if already created."
fi

ensure_secret_preserving_existing() {
  local secret_name="$1"
  local explicit_val="$2"
  local fallback_gen_cmd="$3"

  if [[ -n "${explicit_val}" ]]; then
    upsert_secret "${secret_name}" "${explicit_val}"
    return 0
  fi

  if gcloud secrets describe "${secret_name}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
    local existing_ver
    existing_ver="$(gcloud secrets versions list "${secret_name}" --project="${PROJECT_ID}" --filter='state=ENABLED' --limit=1 --format='value(name)' 2>/dev/null || true)"
    if [[ -n "${existing_ver}" ]]; then
      echo "  ✓ Keeping existing enabled Secret Manager secret: ${secret_name} (v${existing_ver})"
      return 0
    fi
  fi

  local generated_val
  generated_val="$(eval "${fallback_gen_cmd}")"
  upsert_secret "${secret_name}" "${generated_val}"
}

ensure_secret_preserving_existing "ringscout-admin-passcode" "${RINGSCOUT_ADMIN_PASSCODE:-}" "python3 -c 'import secrets; print(secrets.token_urlsafe(14))'"
ensure_secret_preserving_existing "ringscout-hmac-secret" "${RINGSCOUT_HMAC_SECRET:-}" "python3 -c 'import secrets; print(secrets.token_hex(32))'"

if [[ -n "${STRIPE_SECRET_KEY:-}" ]]; then
  upsert_secret "ringscout-stripe-secret-key" "${STRIPE_SECRET_KEY}"
fi

RAZORPAY_JSON="${HOME}/.config/ringscout/razorpay.json"
if [[ -f "${RAZORPAY_JSON}" ]]; then
  RZP_KID_FILE="$(python3 -c 'import json, pathlib; print(json.loads(pathlib.Path.home().joinpath(".config/ringscout/razorpay.json").read_text()).get("key_id",""))')"
  RZP_KSEC_FILE="$(python3 -c 'import json, pathlib; print(json.loads(pathlib.Path.home().joinpath(".config/ringscout/razorpay.json").read_text()).get("key_secret",""))')"
  RZP_WH_FILE="$(python3 -c 'import json, pathlib; print(json.loads(pathlib.Path.home().joinpath(".config/ringscout/razorpay.json").read_text()).get("webhook_secret",""))')"
  RAZORPAY_KEY_ID="${RAZORPAY_KEY_ID:-${RZP_KID_FILE}}"
  RAZORPAY_KEY_SECRET="${RAZORPAY_KEY_SECRET:-${RZP_KSEC_FILE}}"
  RAZORPAY_WEBHOOK_SECRET="${RAZORPAY_WEBHOOK_SECRET:-${RZP_WH_FILE}}"
fi

if [[ -n "${RAZORPAY_KEY_ID:-}" ]]; then
  upsert_secret "ringscout-razorpay-key-id" "${RAZORPAY_KEY_ID}"
fi
if [[ -n "${RAZORPAY_KEY_SECRET:-}" ]]; then
  upsert_secret "ringscout-razorpay-key-secret" "${RAZORPAY_KEY_SECRET}"
fi
if [[ -n "${RAZORPAY_WEBHOOK_SECRET:-}" ]]; then
  upsert_secret "ringscout-razorpay-webhook-secret" "${RAZORPAY_WEBHOOK_SECRET}"
fi
if [[ -n "${GOOGLE_OAUTH_CLIENT_ID:-}" ]]; then
  upsert_secret "ringscout-google-oauth-client-id" "${GOOGLE_OAUTH_CLIENT_ID}"
fi
if [[ -n "${GOOGLE_OAUTH_CLIENT_SECRET:-}" ]]; then
  upsert_secret "ringscout-google-oauth-client-secret" "${GOOGLE_OAUTH_CLIENT_SECRET}"
fi
if [[ -n "${RESEND_API_KEY:-}" ]]; then
  upsert_secret "ringscout-resend-api-key" "${RESEND_API_KEY}"
fi

# Grant Cloud Run default compute service account read access to these secrets
PROJECT_NUM="$(gcloud projects describe "${PROJECT_ID}" --format='value(projectNumber)')"
SA_EMAIL="${PROJECT_NUM}-compute@developer.gserviceaccount.com"

for s in ringscout-vobiz-auth-id ringscout-vobiz-auth-token ringscout-vobiz-from-number ringscout-admin-passcode ringscout-hmac-secret ringscout-stripe-secret-key ringscout-razorpay-key-id ringscout-razorpay-key-secret ringscout-razorpay-webhook-secret ringscout-google-oauth-client-id ringscout-google-oauth-client-secret ringscout-resend-api-key; do
  if gcloud secrets describe "${s}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
    gcloud secrets add-iam-policy-binding "${s}" \
      --project="${PROJECT_ID}" \
      --member="serviceAccount:${SA_EMAIL}" \
      --role="roles/secretmanager.secretAccessor" \
      --quiet >/dev/null
  fi
done

echo "✅ All secrets stored safely in Google Cloud Secret Manager (${PROJECT_ID})."
