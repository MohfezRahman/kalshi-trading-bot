#!/usr/bin/env bash
# Emergency DNS workaround when Kalshi API hostname fails to resolve on EC2.
# Uses the same prod hostname as REST/WSS (api.elections.kalshi.com). Legacy
# api.kalshi.com / trading.kalshi.com are not in public DNS.
#
# Usage:
#   scripts/kalshi_dns_hosts_emergency.sh              # print hints only
#   scripts/kalshi_dns_hosts_emergency.sh 8.8.8.8      # explicit resolver
#   scripts/kalshi_dns_hosts_emergency.sh 8.8.8.8 apply   # sudo: install dig if needed, update /etc/hosts
set -euo pipefail

RESOLVER="${1:-8.8.8.8}"
MODE="${2:-}"
HOSTS=(api.elections.kalshi.com)

_ensure_dig() {
  if command -v dig >/dev/null 2>&1; then
    return 0
  fi
  if command -v dnf >/dev/null 2>&1; then
    sudo dnf install -y bind-utils
  elif command -v yum >/dev/null 2>&1; then
    sudo yum install -y bind-utils || sudo yum install -y bind-utils-minimal || true
  elif command -v apt-get >/dev/null 2>&1; then
    sudo apt-get update -qq
    sudo apt-get install -y dnsutils
  fi
  command -v dig >/dev/null 2>&1
}

_resolve_ip() {
  local h="$1"
  local line ip=""
  # Chase CNAME chains: dig +short emits A records last; take the final IPv4 in the output.
  while IFS= read -r line; do
    [[ "$line" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] && ip="$line"
  done < <(dig +short "$h" "@${RESOLVER}" 2>/dev/null || true)
  if [[ -z "${ip}" ]]; then
    while IFS= read -r line; do
      [[ "$line" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] && ip="$line"
    done < <(dig +short "$h" 2>/dev/null || true)
  fi
  echo "${ip}"
}

_apply_hosts() {
  _ensure_dig || {
    echo "dig not available after install attempt — resolve ${HOSTS[*]} manually." >&2
    exit 1
  }
  local h ip esc
  for h in "${HOSTS[@]}"; do
    ip="$(_resolve_ip "$h")"
    if [[ -z "${ip}" ]]; then
      echo "WARN: no IPv4 for ${h} (tried @${RESOLVER} and default resolver)" >&2
      continue
    fi
    esc="${h//./\\.}"
    sudo sed -i "/[[:space:]]${esc}\$/d" /etc/hosts
    echo "${ip} ${h}" | sudo tee -a /etc/hosts >/dev/null
    echo "Applied /etc/hosts: ${ip} ${h}"
  done
}

if [[ "${MODE}" == "apply" ]]; then
  _apply_hosts
  exit 0
fi

echo "# Run on the server as root after verifying each IP (Kalshi may rotate anycast):"
for h in "${HOSTS[@]}"; do
  if ! command -v dig >/dev/null 2>&1; then
    echo "dig not found — install dnsutils (apt) or bind-utils (dnf/yum), or resolve $h manually."
    continue
  fi
  ip="$(_resolve_ip "$h")"
  if [[ -n "${ip}" ]]; then
    echo "${ip} ${h}"
  else
    echo "# (no IPv4 from ${RESOLVER} for ${h})"
  fi
done
echo "# Append:  sudo sh -c 'echo \"<ip> api.elections.kalshi.com\" >> /etc/hosts'"
