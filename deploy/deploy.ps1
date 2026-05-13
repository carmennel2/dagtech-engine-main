# ─────────────────────────────────────────────────────────
# DagTech Engine v2 — Build & Deploy to AWS ECR + ECS
# Run from: BDAG-Project/engine-prod/
# Prereqs: Docker Desktop running, AWS CLI configured
# ─────────────────────────────────────────────────────────

$ErrorActionPreference = "Stop"

$REGION = "us-east-1"
$ACCOUNT_ID = "525934673282"
$ECR_REPO = "$ACCOUNT_ID.dkr.ecr.$REGION.amazonaws.com/dagtech-engine"
$CLUSTER = "dagtech-cluster"
$SERVICE = "dagtech-settlement-api"
$TAG = git rev-parse --short HEAD 2>$null
if (-not $TAG) { $TAG = "latest" }

Write-Host ""
Write-Host "══════════════════════════════════════════════════" -ForegroundColor Cyan
Write-Host "  DagTech Engine v2 Deploy (3 Engines)"            -ForegroundColor Cyan
Write-Host "  Account: $ACCOUNT_ID"                            -ForegroundColor Cyan
Write-Host "  Region:  $REGION"                                -ForegroundColor Cyan
Write-Host "  Tag:     $TAG"                                   -ForegroundColor Cyan
Write-Host "══════════════════════════════════════════════════" -ForegroundColor Cyan
Write-Host ""

# Step 1: Login to ECR
Write-Host "→ Logging into ECR..." -ForegroundColor Yellow
aws ecr get-login-password --region $REGION | docker login --username AWS --password-stdin "$ACCOUNT_ID.dkr.ecr.$REGION.amazonaws.com"

# Step 2: Build Docker image
Write-Host "→ Building Docker image..." -ForegroundColor Yellow
docker build -t dagtech-engine:$TAG -t dagtech-engine:latest .

# Step 3: Tag and push to ECR
Write-Host "→ Tagging and pushing to ECR..." -ForegroundColor Yellow
docker tag dagtech-engine:$TAG "${ECR_REPO}:${TAG}"
docker tag dagtech-engine:latest "${ECR_REPO}:latest"
docker push "${ECR_REPO}:${TAG}"
docker push "${ECR_REPO}:latest"

# Step 4: Force new deployment on ECS
Write-Host "→ Updating ECS service (force new deployment)..." -ForegroundColor Yellow
aws ecs update-service `
  --cluster $CLUSTER `
  --service $SERVICE `
  --force-new-deployment `
  --region $REGION

Write-Host ""
Write-Host "✅ Deploy complete!" -ForegroundColor Green
Write-Host "   Image: ${ECR_REPO}:${TAG}" -ForegroundColor Green
Write-Host ""
Write-Host "   Monitor rollout:" -ForegroundColor Gray
Write-Host "   aws ecs describe-services --cluster $CLUSTER --services $SERVICE --region $REGION --query 'services[0].deployments'" -ForegroundColor Gray
Write-Host ""
Write-Host "   Check health:" -ForegroundColor Gray
Write-Host "   curl http://dagtech-engine-alb-86806820.us-east-1.elb.amazonaws.com/api/v1/health" -ForegroundColor Gray
