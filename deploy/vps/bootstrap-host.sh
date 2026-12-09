#!/usr/bin/env bash
# One-time hardening of a fresh Ubuntu 24.04 LTS VPS for the NEXUS public demo. Run as root,
# from the provider's console or a first SSH session, AFTER adding your SSH public key:
#
#   sudo NEXUS_ADMIN_SSH_KEY="ssh-ed25519 AAAA... you@laptop" bash bootstrap-host.sh
#
# It: creates the "nexus" deploy user with your key; disables SSH passwords and root login;
# enables the host firewall (22, 80, 443 in; everything else refused); turns on unattended
# security upgrades and fail2ban for SSH; adds 2 GB of swap; installs Docker Engine and the
# Compose plugin from Docker's official apt repository; and sets Docker defaults (bounded logs,
# no-new-privileges, live-restore). Review before running; it is idempotent.
set -euo pipefail

[[ $EUID -eq 0 ]] || { echo "run as root" >&2; exit 1; }
[[ -n "${NEXUS_ADMIN_SSH_KEY:-}" ]] || { echo "set NEXUS_ADMIN_SSH_KEY to your public key" >&2; exit 1; }
. /etc/os-release
[[ "$ID" == "ubuntu" ]] || { echo "tested on Ubuntu 24.04 only" >&2; exit 1; }

export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get -y upgrade
apt-get -y install ca-certificates curl git python3 ufw fail2ban unattended-upgrades

# Deploy user with key-only SSH.
id nexus >/dev/null 2>&1 || adduser --disabled-password --gecos "" nexus
install -d -m 700 -o nexus -g nexus /home/nexus/.ssh
grep -qxF "$NEXUS_ADMIN_SSH_KEY" /home/nexus/.ssh/authorized_keys 2>/dev/null \
  || echo "$NEXUS_ADMIN_SSH_KEY" >> /home/nexus/.ssh/authorized_keys
chown nexus:nexus /home/nexus/.ssh/authorized_keys && chmod 600 /home/nexus/.ssh/authorized_keys

cat > /etc/ssh/sshd_config.d/10-nexus.conf <<'EOF'
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin no
AllowUsers nexus
X11Forwarding no
# Port forwarding stays on: private administration uses `ssh -L` tunnels to loopback ports.
AllowTcpForwarding local
EOF
sshd -t && systemctl reload ssh

# Host firewall. Docker-published ports bypass ufw, which is why every non-public port in the
# Compose files binds 127.0.0.1; ufw still covers the host's own services.
ufw default deny incoming
ufw default allow outgoing
ufw allow 22/tcp
ufw allow 80/tcp
ufw allow 443/tcp
ufw --force enable

cat > /etc/fail2ban/jail.d/sshd.local <<'EOF'
[sshd]
enabled = true
maxretry = 5
bantime = 1h
EOF
systemctl enable --now fail2ban
dpkg-reconfigure -f noninteractive unattended-upgrades

if ! swapon --show | grep -q /swapfile; then
  fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile
  grep -q '^/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

# Docker Engine from Docker's apt repository (https://docs.docker.com/engine/install/ubuntu/).
if ! command -v docker >/dev/null; then
  install -m 0755 -d /etc/apt/keyrings
  curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
  chmod a+r /etc/apt/keyrings/docker.asc
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu ${VERSION_CODENAME} stable" \
    > /etc/apt/sources.list.d/docker.list
  apt-get update
  apt-get -y install docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
fi
cat > /etc/docker/daemon.json <<'EOF'
{
  "log-driver": "json-file",
  "log-opts": { "max-size": "10m", "max-file": "3" },
  "no-new-privileges": true,
  "live-restore": true
}
EOF
systemctl restart docker
# Membership of the docker group is root-equivalent; only the deploy user gets it.
usermod -aG docker nexus

install -d -o nexus -g nexus -m 750 /opt/nexus /var/backups/nexus
echo "Host ready. Next: as nexus, clone the repository into /opt/nexus (deploy/vps/README.md)."
