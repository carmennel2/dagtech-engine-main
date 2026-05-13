#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────
# DagTech Engine v2 — Build & Deploy to AWS ECR + ECS
# Run this from ANY AWS machine (EC2, CloudShell, etc.)
#
# Usage:
#   # On a fresh EC2 (Amazon Linux 2023 / Ubuntu):
#   sudo yum install -y docker git   # or apt-get
#   sudo systemctl start docker
#   sudo usermod -aG docker $USER && newgrp docker
#
#   git clone https://github.com/MyIslandDream/dagtech-engine.git
#   cd dagtech-engine
#   chmod +x deploy/deploy.sh
#   ./deploy/deploy.sh
# ─────────────────────────────────────────────────────────
set -euo pipefail

REGION="us-east-1"
ACCOUNT_ID="525934673282"
ECR_REPO="$ACCOUNT_ID.dkr.ecr.$REGION.amazonaws.com/dagtech-engine"
CLUSTER="dagtech-cluster"
SERVICE="dagtech-settlement-api"
TAG="$(git rev-parse --short HEAD 2>/dev/null || echo 'latest')"

echo ""
echo "══════════════════════════════════════════════════"
echo "  DagTech Engine v2 Deploy (Arb + Copy + Auto)"
echo "  Account: $ACCOUNT_ID"
echo "  Region:  $REGION"
echo "  Tag:     $TAG"
echo "══════════════════════════════════════════════════"
echo ""

# ── Preflight checks ──────────────────────────────────
echo "→ Preflight checks..."

# Check AWS credentials
if ! aws sts get-caller-identity --region "$REGION" > /dev/null 2>&1; then
  echo "ERROR: AWS credentials not found."
  echo "  If on EC2 with IAM role: ensure role has ECR + ECS permissions."
  echo "  Otherwise: run 'aws configure' first."
  exit 1
fi
echo "  ✓ AWS credentials OK ($(aws sts get-caller-identity --query Arn --output text))"

# Check Docker
if ! docker info > /dev/null 2>&1; then
  echo "ERROR: Docker is not running."
  echo "  sudo systemctl start docker"
  echo "  sudo usermod -aG docker \$USER && newgrp docker"
  exit 1
fi
echo "  ✓ Docker OK"

# ── 1. Ensure ECR repo exists ─────────────────────────
echo "→ Ensuring ECR repository exists..."
aws ecr describe-repositories \
  --repository-names dagtech-engine \
  --region "$REGION" > /dev/null 2>&1 || \
aws ecr create-repository \
  --repository-name dagtech-engine \
  --region "$REGION" > /dev/null
echo "  ✓ ECR repo ready"

# ── 2. Login to ECR ───────────────────────────────────
echo "→ Logging into ECR..."
aws ecr get-login-password --region "$REGION" | \
  docker login --username AWS --password-stdin "$ACCOUNT_ID.dkr.ecr.$REGION.amazonaws.com"

# ── 3. Build Docker image ─────────────────────────────
echo "→ Building Docker image..."
docker build -t dagtech-engine:"$TAG" -t dagtech-engine:latest .

# ── 4. Tag and push to ECR ────────────────────────────
echo "→ Pushing to ECR..."
docker tag dagtech-engine:"$TAG" "$ECR_REPO:$TAG"
docker tag dagtech-engine:latest "$ECR_REPO:latest"
docker push "$ECR_REPO:$TAG"
docker push "$ECR_REPO:latest"
echo "  ✓ Image pushed: $ECR_REPO:$TAG"

# ── 5. Force new ECS deployment ───────────────────────
echo "→ Updating ECS service (force new deployment)..."
aws ecs update-service \
  --cluster "$CLUSTER" \
  --service "$SERVICE" \
  --force-new-deployment \
  --region "$REGION" > /dev/null
echo "  ✓ ECS deployment triggered"

# ── 6. Wait for rollout ──────────────────────────────
echo "→ Waiting for deployment to stabilize (this takes 2-3 min)..."
aws ecs wait services-stable \
  --cluster "$CLUSTER" \
  --services "$SERVICE" \
  --region "$REGION" 2>/dev/null && \
  echo "  ✓ Service stable!" || \
  echo "  ⚠ Timed out waiting — check manually with the command below"

# ── Done ──────────────────────────────────────────────
echo ""
echo "══════════════════════════════════════════════════"
echo "  ✅ Deploy complete!"
echo "  Image: $ECR_REPO:$TAG"
echo ""
echo "  Health check:"
echo "    curl http://dagtech-engine-alb-86806820.us-east-1.elb.amazonaws.com/api/v1/health"
echo ""
echo "  Monitor:"
echo "    aws ecs describe-services --cluster $CLUSTER --services $SERVICE --region $REGION --query 'services[0].deployments'"
echo ""
echo "  Logs:"
echo "    aws logs tail /ecs/dagtech-engine --region $REGION --follow"
echo "══════════════════════════════════════════════════"
