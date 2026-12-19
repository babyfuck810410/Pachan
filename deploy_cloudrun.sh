#!/usr/bin/env bash
# 部署到 Google Cloud Run（在 Cloud Shell 或已登入 gcloud 的電腦上執行）
#   export ACCESS_PASSWORD='你的存取密碼'
#   bash deploy_cloudrun.sh
set -euo pipefail
: "${ACCESS_PASSWORD:?請先執行：export ACCESS_PASSWORD='你的存取密碼'}"

REGION="${REGION:-asia-east1}"      # 台灣；也可用 asia-northeast1（東京）
SERVICE="${SERVICE:-site-downloader}"
MEMORY="${MEMORY:-4Gi}"             # 免費時數約 = 450000 / 記憶體GiB / 3600
CPU="${CPU:-2}"                     # 免費時數約 = 240000 / vCPU / 3600
CAP_MB="${REMOTE_MAX_MB:-400}"      # Cloud Run 的暫存檔存在記憶體裡，錄製容量要留餘裕

gcloud services enable run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com

# --no-cpu-throttling : 一直配給 CPU，背景的 Chromium 才不會在請求之間被凍結（必要）
# --max-instances 1   : 任務狀態存在記憶體，必須只有一個實例（必要）
# --min-instances 0   : 沒人用時縮到 0，不計費
# ^@^ 是自訂分隔符號，避免密碼裡有逗號時出錯
gcloud run deploy "$SERVICE" --source . --region "$REGION" \
  --allow-unauthenticated \
  --memory "$MEMORY" --cpu "$CPU" \
  --no-cpu-throttling --max-instances 1 --min-instances 0 \
  --concurrency 20 --timeout 3600 --execution-environment gen2 \
  --set-env-vars "^@^ACCESS_PASSWORD=${ACCESS_PASSWORD}@REMOTE_MAX_MB=${CAP_MB}"
