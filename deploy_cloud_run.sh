#!/usr/bin/env bash
# Deploy RingScout v3.0 (Public Consumer URL + Live Dashboard + MCP/A2A + Secret Manager) to Cloud Run.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

PROJECT_ID="${GCP_PROJECT_ID:-manav-chub}"
REGION="${GCP_LOCATION:-us-central1}"
SERVICE_NAME="${RINGSCOUT_SERVICE_NAME:-ringscout}"
export CLOUDSDK_CORE_ACCOUNT="${GCLOUD_ACCOUNT:-admin@manavagarwal.altostrat.com}"

echo "==> Checking gcloud access to project '${PROJECT_ID}' (${REGION}) as '${CLOUDSDK_CORE_ACCOUNT}'..."
if ! gcloud run services list --project="${PROJECT_ID}" --region="${REGION}" --quiet >/dev/null 2>&1; then
  echo ""
  echo "❌ Active gcloud token for '${CLOUDSDK_CORE_ACCOUNT}' expired."
  echo "Run:"
  echo "  gcloud auth login ${CLOUDSDK_CORE_ACCOUNT} --no-launch-browser && ./deploy_cloud_run.sh"
  echo ""
  exit 1
fi

echo "==> Syncing telephony & admin secrets into Google Cloud Secret Manager..."
GCP_PROJECT_ID="${PROJECT_ID}" ./scripts/setup_gcp_secrets.sh

PROJECT_NUM="$(gcloud projects describe "${PROJECT_ID}" --format='value(projectNumber)')"
gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
  --member="serviceAccount:${PROJECT_NUM}-compute@developer.gserviceaccount.com" \
  --role="roles/logging.viewer" \
  --quiet >/dev/null 2>&1 || true
gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
  --member="serviceAccount:${PROJECT_NUM}-compute@developer.gserviceaccount.com" \
  --role="roles/datastore.user" \
  --quiet >/dev/null 2>&1 || true

SECRETS_MOUNT="VOBIZ_AUTH_ID=ringscout-vobiz-auth-id:latest,VOBIZ_AUTH_TOKEN=ringscout-vobiz-auth-token:latest,VOBIZ_FROM_NUMBER=ringscout-vobiz-from-number:latest,RINGSCOUT_ADMIN_PASSCODE=ringscout-admin-passcode:latest,RINGSCOUT_HMAC_SECRET=ringscout-hmac-secret:latest"
for pair in \
  "RAZORPAY_KEY_ID:ringscout-razorpay-key-id" \
  "RAZORPAY_KEY_SECRET:ringscout-razorpay-key-secret" \
  "RAZORPAY_WEBHOOK_SECRET:ringscout-razorpay-webhook-secret" \
  "GOOGLE_OAUTH_CLIENT_ID:ringscout-google-oauth-client-id" \
  "GOOGLE_OAUTH_CLIENT_SECRET:ringscout-google-oauth-client-secret" \
  "RESEND_API_KEY:ringscout-resend-api-key"; do
  env_k="${pair%%:*}"
  sec_n="${pair##*:}"
  enabled_ver="$(gcloud secrets versions list "${sec_n}" --project="${PROJECT_ID}" --filter='state=ENABLED' --limit=1 --format='value(name)' 2>/dev/null || true)"
  if [[ -n "${enabled_ver}" ]]; then
    SECRETS_MOUNT="${SECRETS_MOUNT},${env_k}=${sec_n}:latest"
  fi
done

ENV_VARS="GCP_PROJECT_ID=${PROJECT_ID},GCP_LOCATION=${REGION},RINGSCOUT_USE_SECRET_MANAGER=1,RINGSCOUT_PUBLIC_CONSUMER_ACCESS=1,A2A_AUTO_LIVE_PSTN=1,RINGSCOUT_ALLOW_FREE_LIVE_PSTN=1,RINGSCOUT_STAR_GATE_MODE=after_first_call,X402_ENABLE_AUTO_SETTLE=1"
X402_WALLET="${X402_PAY_TO_ADDRESS:-0xafa03d9F1267d977310be682e82A5338b97D22C2}"
ENV_VARS="${ENV_VARS},X402_PAY_TO_ADDRESS=${X402_WALLET}"

echo "==> Deploying '${SERVICE_NAME}' to Cloud Run (${PROJECT_ID} / ${REGION})..."
gcloud run deploy "${SERVICE_NAME}" \
  --source . \
  --project "${PROJECT_ID}" \
  --region "${REGION}" \
  --no-invoker-iam-check \
  --max-instances 1 \
  --concurrency 80 \
  --timeout 300 \
  --cpu 2 \
  --memory 1Gi \
  --session-affinity \
  --quiet \
  --set-env-vars "${ENV_VARS}" \
  --set-secrets "${SECRETS_MOUNT}"

SERVICE_URL="$(gcloud run services describe "${SERVICE_NAME}" --project "${PROJECT_ID}" --region "${REGION}" --format='value(status.url)')"

echo ""
echo "✅ RingScout v3.0 is live with GCP Secret Manager!"
echo "🌐 Public Consumer URL (anyone can use immediately, zero passcode):"
echo "   ${SERVICE_URL}/"
echo "📊 Live Calls & Agentic MCP Dashboard:"
echo "   ${SERVICE_URL}/dashboard"
echo "🤖 Remote Streamable HTTP MCP Endpoint:"
echo "   ${SERVICE_URL}/mcp"
echo "🪪 SEP-2127 MCP Server Card & AI Catalog:"
echo "   ${SERVICE_URL}/.well-known/mcp/server-card.json"
echo "   ${SERVICE_URL}/.well-known/ai-catalog.json"
echo ""
echo "==> Running post-deploy MCP & Agent Discovery verification..."
python3 ./scripts/verify_mcp_discovery.py "${SERVICE_URL}"

