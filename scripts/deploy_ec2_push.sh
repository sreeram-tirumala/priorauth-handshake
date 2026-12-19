#!/usr/bin/env bash
# Copy the committed code (git archive, so no .env or untracked files) to the instance and start it.
#
#   AWS_REGION=... BEDROCK_MODEL_ID=... scripts/deploy_ec2_push.sh i-0123456789abcdef0 [--apply]
#
# Access uses EC2 Instance Connect: a throwaway SSH key is made for this run, pushed to
# the instance (valid 60 s) and deleted. HMAC keys are generated on the instance and
# never leave it. UNTESTED against a real AWS account.
set -euo pipefail

INSTANCE_ID="${1:?usage: $0 <instance-id> [--apply]}"
APPLY=0
[[ "${2:-}" == "--apply" ]] && APPLY=1
: "${AWS_REGION:?set AWS_REGION}"
: "${BEDROCK_MODEL_ID:?set BEDROCK_MODEL_ID}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"

REMOTE_SETUP="set -eu
cloud-init status --wait >/dev/null
mkdir -p ~/app && tar -x -C ~/app && cd ~/app
if [ ! -f .env ]; then
  umask 077
  printf 'PROVIDER_PARTNER_KEY=%s\nPAYER_PARTNER_KEY=%s\nAWS_REGION=%s\nBEDROCK_MODEL_ID=%s\nLLM_BACKEND=bedrock\n' \
    \"\$(openssl rand -hex 32)\" \"\$(openssl rand -hex 32)\" '$AWS_REGION' '$BEDROCK_MODEL_ID' > .env
fi
sudo docker compose up --build -d --wait"

if [[ $APPLY == 0 ]]; then
  echo "# DRY RUN: nothing is executed. Add --apply to run."
  echo "+ ssh-keygen -t ed25519 -N '' -f <tmp>/key"
  echo "+ aws ec2 describe-instances --instance-ids $INSTANCE_ID   (public IP)"
  echo "+ aws ec2-instance-connect send-ssh-public-key --instance-id $INSTANCE_ID --instance-os-user ubuntu"
  echo "+ git archive HEAD | ssh -i <tmp>/key ubuntu@<ip> <remote setup>"
  echo "--- remote setup ---"
  echo "$REMOTE_SETUP"
  exit 0
fi

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
ssh-keygen -q -t ed25519 -N '' -f "$TMP/key"
IP="$(aws ec2 describe-instances --region "$AWS_REGION" --instance-ids "$INSTANCE_ID" \
  --query 'Reservations[0].Instances[0].PublicIpAddress' --output text)"
aws ec2-instance-connect send-ssh-public-key --region "$AWS_REGION" --instance-id "$INSTANCE_ID" \
  --instance-os-user ubuntu --ssh-public-key "file://$TMP/key.pub" >/dev/null
git -C "$ROOT" archive HEAD |
  ssh -i "$TMP/key" -o StrictHostKeyChecking=accept-new "ubuntu@$IP" "$REMOTE_SETUP"
echo "Running. Tunnel: push a key again, then ssh -L 8001:127.0.0.1:8001 -L 8002:127.0.0.1:8002 ubuntu@$IP"
