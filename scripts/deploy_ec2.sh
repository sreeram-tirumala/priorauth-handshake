#!/usr/bin/env bash
# Run the Compose stack on one EC2 instance whose role may only invoke one Bedrock model.
#
#   AWS_REGION=us-east-2 BEDROCK_MODEL_ID=qwen.qwen3-next-80b-a3b scripts/deploy_ec2.sh 203.0.113.7/32
#   ... same, with --apply          actually creates the resources (they cost money)
#
# Without --apply nothing is executed: every command is only printed.
# UNTESTED against a real AWS account. Read docs/DEPLOY.md first.
set -euo pipefail

APPLY=0
SSH_CIDR=""
for arg in "$@"; do
  case "$arg" in
    --apply) APPLY=1 ;;
    -*) echo "unknown option $arg" >&2; exit 2 ;;
    *) SSH_CIDR="$arg" ;;
  esac
done
[[ -n "$SSH_CIDR" ]] || { echo "usage: $0 <your-ip>/32 [--apply]" >&2; exit 2; }
[[ "$SSH_CIDR" != "0.0.0.0/0" ]] || { echo "refusing to open SSH to the whole internet" >&2; exit 2; }
: "${AWS_REGION:?set AWS_REGION}"
: "${BEDROCK_MODEL_ID:?set BEDROCK_MODEL_ID}"

NAME="priorauth-handshake"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
INSTANCE_TYPE="${INSTANCE_TYPE:-t3.small}"
AMI="resolve:ssm:/aws/service/canonical/ubuntu/server/24.04/stable/current/amd64/hvm/ebs-gp3/ami-id"
TRUST='{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Principal":{"Service":"ec2.amazonaws.com"},"Action":"sts:AssumeRole"}]}'
POLICY="$(sed -e "s|\${AWS_REGION}|$AWS_REGION|" -e "s|\${BEDROCK_MODEL_ID}|$BEDROCK_MODEL_ID|" \
  "$ROOT/deploy/bedrock-invoke-policy.json")"

run() {
  printf '+'; printf ' %q' "$@"; printf '\n'
  if [[ $APPLY == 1 ]]; then "$@"; fi
}

[[ $APPLY == 1 ]] || echo "# DRY RUN: nothing below is executed. Add --apply to run it."

echo "# 1. Role that may invoke exactly one model, and nothing else"
run aws iam create-role --role-name "$NAME" --assume-role-policy-document "$TRUST"
run aws iam put-role-policy --role-name "$NAME" --policy-name invoke-one-model --policy-document "$POLICY"
run aws iam create-instance-profile --instance-profile-name "$NAME"
run aws iam add-role-to-instance-profile --instance-profile-name "$NAME" --role-name "$NAME"
run sleep 15  # IAM is eventually consistent

echo "# 2. Security group: SSH from your address only; the app ports are never opened"
run aws ec2 create-security-group --region "$AWS_REGION" --group-name "$NAME" --description "$NAME ssh only"
run aws ec2 authorize-security-group-ingress --region "$AWS_REGION" --group-name "$NAME" \
  --protocol tcp --port 22 --cidr "$SSH_CIDR"

echo "# 3. Instance. IMDSv2 with hop limit 2 so containers can reach the role credentials"
run aws ec2 run-instances --region "$AWS_REGION" --image-id "$AMI" --instance-type "$INSTANCE_TYPE" \
  --security-groups "$NAME" --iam-instance-profile "Name=$NAME" \
  --metadata-options "HttpTokens=required,HttpPutResponseHopLimit=2,HttpEndpoint=enabled" \
  --user-data "file://$ROOT/deploy/user-data.sh" \
  --tag-specifications "ResourceType=instance,Tags=[{Key=Name,Value=$NAME}]"

echo "# 4. Copy the committed code and start the stack (docs/DEPLOY.md, step 4)"
echo "#    scripts/deploy_ec2_push.sh <instance-id>"
