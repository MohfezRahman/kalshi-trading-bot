# Sentinel-X / KalshiBot — paste into ~/.zshrc (or: source this file)
#
# 1) Set your repo root (quote if the folder name has spaces):
export AWS_REPO="${AWS_REPO:-$HOME/Desktop/Claude/Trading bot}"

# 2) Load AWS helpers (aws-ssh, aws-deploy, aws-sentry, aws-logs, aws-scout).
#    Logs: aws-logs -n = tail pm2-out.log/pm2-err.log in AWS_REMOTE_DIR (+ ~/.pm2/logs fallback); aws-logs = tail -f.
[[ -f "$AWS_REPO/scripts/ec2_shell_aliases.example.sh" ]] && \
  source "$AWS_REPO/scripts/ec2_shell_aliases.example.sh"

# Optional overrides (otherwise filled from $AWS_REPO/deploy.local.env):
# export AWS_SSH_HOST="ubuntu@x.x.x.x"
# export AWS_SSH_KEY="${HOME}/.ssh/your-key.pem"
# export AWS_REMOTE_DIR='~/kalshi-bot'
# export AWS_PM2_APP='kalshibot-live'
#
# 3) Optional shortcuts (after source): SSH with StrictHostKeyChecking=accept-new, rsync code
# unalias awsbot 2>/dev/null   # if OMZ / an old alias conflicts with `awsbot () { … }`
# function awsbot { [[ -r "$AWS_SSH_KEY" ]] || return 1; ssh -i "$AWS_SSH_KEY" -o StrictHostKeyChecking=accept-new "$AWS_SSH_HOST" "$@"; }
# deploy-bot() { rsync -avz --delete -e "ssh -i \"$AWS_SSH_KEY\" -o StrictHostKeyChecking=accept-new" \
#   --exclude '/.migration_backups/' --exclude '/scripts/migration.local.env' \
#   --exclude '/data/pnl_track_book.csv' --exclude '/data/pnl_state.json' --exclude '/data/kalshi_position_lots.json' \
#   --exclude 'venv/' --exclude '.env' --exclude '*.pem' "${AWS_REPO}/" "${AWS_SSH_HOST}:${AWS_REMOTE_DIR}/"; }
# aws-restart is defined in ec2_shell_aliases.example.sh (also: kb-restart)
