# Deploying to one EC2 instance

**Untested.** The scripts have been syntax-checked and dry-run only; no AWS resource has been created.
They cost money once applied (one t3.small and Bedrock calls). Delete everything afterwards (step 6).

## 0. Before you start
- AWS CLI v2 signed in as a user that may create IAM roles, security groups and instances.
- A default VPC in your region, and model access to your model in Bedrock.
- `export AWS_REGION=us-east-2 BEDROCK_MODEL_ID=qwen.qwen3-next-80b-a3b`
- Your public IP: `curl -s https://checkip.amazonaws.com`

## 1. Read the commands (nothing runs)
`scripts/deploy_ec2.sh <your-ip>/32`

## 2. Create the role, security group and instance
`scripts/deploy_ec2.sh <your-ip>/32 --apply`, then note the `InstanceId` in the output.

The role has one permission: `bedrock:InvokeModel` on one foundation model
(`deploy/bedrock-invoke-policy.json`). The Converse API is authorised by that action.
If Bedrock only offers your model through an *inference profile*, add to the policy the profile's ARN and the
foundation-model ARN in each region it routes to (`aws bedrock get-inference-profile` lists them). That
variant is a manual edit and has no test.

## 3. Wait about two minutes for first boot (Docker install).

## 4. Copy the code and start the stack
`scripts/deploy_ec2_push.sh <instance-id> --apply`

## 5. Try one case (ports listen on the instance's localhost only)
```
ssh-keygen -t ed25519 -N '' -f /tmp/pa-key
aws ec2-instance-connect send-ssh-public-key --instance-id <id> --instance-os-user ubuntu \
  --ssh-public-key file:///tmp/pa-key.pub
ssh -i /tmp/pa-key -L 8001:127.0.0.1:8001 -L 8002:127.0.0.1:8002 ubuntu@<public-ip>   # within 60 s
curl -XPOST localhost:8001/cases -H 'content-type: application/json' \
  -d '{"case_id":"ec2-1","patient_id":"synthetic-pt-003"}'
curl localhost:8001/cases/ec2-1; curl localhost:8002/cases/ec2-1
```

## 6. Tear down
```
aws ec2 terminate-instances --instance-ids <id>
aws ec2 wait instance-terminated --instance-ids <id>
aws ec2 delete-security-group --group-name priorauth-handshake
aws iam remove-role-from-instance-profile --instance-profile-name priorauth-handshake --role-name priorauth-handshake
aws iam delete-instance-profile --instance-profile-name priorauth-handshake
aws iam delete-role-policy --role-name priorauth-handshake --policy-name invoke-one-model
aws iam delete-role --role-name priorauth-handshake
```
Run these with `AWS_REGION` set.

## Not covered
TLS, a domain, secrets management, backups, monitoring. HMAC keys live in a file on the instance.
