#!/bin/sh
set -e

# Keep the bot's primary model on MiniCPM5 in LM Studio. Koyeb may still have
# LOCAL_LLM_MODEL=openai/gpt-oss-20b in its environment; this must win.
export LOCAL_LLM_MODEL="minicpm5-15b-a2.5b"

# Tailnet bootstrap (restored Dec 2026): Koyeb couldn't reach the public sprintbox
# proxy at all (SYN dropped from its NAT pool — provider-level block), so we join
# the tailnet again and talk to LM Studio at its tailscale IP.
# Koyeb env needs: TAILSCALE_AUTHKEY (reusable/auth key) and
# LOCAL_LLM_URL=http://100.89.78.122:1234/v1/chat/completions (Mac tailnet IP,
# LM Studio listens on *:1234).
if [ -n "$TAILSCALE_AUTHKEY" ]; then
    echo "Starting Tailscale..."
    tailscaled --state=/var/lib/tailscale/tailscaled.state --socket=/var/run/tailscale/tailscaled.sock --tun=userspace-networking --outbound-http-proxy-listen=localhost:1055 --socks5-server=localhost:1055 &
    sleep 2
    tailscale up --authkey="$TAILSCALE_AUTHKEY" --hostname="budget-bot"
    echo "Waiting for Tailscale to connect..."
    tailscale status --peers=false
    echo "Tailscale connected."
    # No TUN in userspace mode: traffic to 100.64/10 only flows through the
    # userspace proxy; requests honours these env vars.
    export HTTP_PROXY="${HTTP_PROXY:-http://localhost:1055}"
    export HTTPS_PROXY="${HTTPS_PROXY:-http://localhost:1055}"
    export NO_PROXY="${NO_PROXY:-localhost,127.0.0.1}"
else
    echo "TAILSCALE_AUTHKEY not set, skipping Tailscale."
fi

exec python bot.py
