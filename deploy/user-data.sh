#!/bin/bash
# First boot on Ubuntu 24.04: install Docker with Compose.
set -eux
apt-get update
apt-get install -y docker.io docker-compose-v2 docker-buildx
usermod -aG docker ubuntu
