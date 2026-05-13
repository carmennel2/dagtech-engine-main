#!/bin/bash
# deploy-aws.sh — Build, push to ECR, and update ECS service
# Run from the engine-prod directory or CloudShell
#
# Usage:
#   ./scripts/deploy-aws.sh              # build + push + deploy
#   ./scripts/deploy-aws.sh --push-only  # skip build, just push + deploy
#
# Prerequisites:
#   - AWS CLI configured (CloudShell has this by default)
#   - Docker installed (or use CodeBuild)

set -euo pipefail

AWS_ACCOUNT="525934673282"
AWS_REGION="us-east-1"
ECR_REPO="${AWS_ACCOUNT}.dkr.ecr.${AWS_REGION}.amazonaws.com/dagtech-engine"
ECS_CLUSTER="dagtech-cluster"
ECS_SERVICE="dagtech-settlement-api"
IMAGE_TAG="latest"

echo "=== DagTech Engine — AWS Deployment ==="
echo "  ECR:     ${ECR_REPO}:${IMAGE_TAG}"
echo "  Cluster: ${ECS_CLUSTER}"
echo "  Service: ${ECS_SERVICE}"
echo ""

# 1. Authenticate Docker to ECR
echo "[1/4] Authenticating with ECR..."
aws ecr get-login-password --region ${AWS_REGION} | \
    docker login --username AWS --password-stdin ${ECR_REPO}

# 2. Build
if [[ "${1:-}" != "--push-only" ]]; then
    echo "[2/4] Building Docker image..."
    docker build -t dagtech-engine:${IMAGE_TAG} .
else
    echo "[2/4] Skipping build (--push-only)"
fi

# 3. Tag & Push
echo "[3/4] Pushing to ECR..."
docker tag dagtech-engine:${IMAGE_TAG} ${ECR_REPO}:${IMAGE_TAG}
docker push ${ECR_REPO}:${IMAGE_TAG}

# 4. Force new deployment
echo "[4/4] Updating ECS service..."
aws ecs update-service \
    --cluster ${ECS_CLUSTER} \
    --service ${ECS_SERVICE} \
    --desired-count 1 \
    --force-new-deployment \
    --region ${AWS_REGION}

echo ""
echo "=== Deployment initiated ==="
echo "Monitor: aws ecs describe-services --cluster ${ECS_CLUSTER} --services ${ECS_SERVICE} --query 'services[0].deployments'"
echo "Logs:    aws logs tail /ecs/${ECS_SERVICE} --follow"
echo ""
echo "Health check: curl -s http://<public-ip>:8080/api/v1/health | python3 -m json.tool"
