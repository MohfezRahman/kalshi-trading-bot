/**
 * ecosystem.config.js — pm2 process manager configuration for KalshiBot v4.9.0-MASTER-AUTO (Cloud-Pure)
 *
 * Repo root: $KALSHI_BOT_ROOT or ~/kalshi-bot (works for ubuntu and ec2-user).
 *
 * Two apps: paper (default) and live. Run only ONE at a time.
 *
 * Paper (simulated):
 *   pm2 start ecosystem.config.js --only kalshibot
 *   pm2 logs kalshibot
 *
 * Live (REAL MONEY — DANGER):
 *   pm2 delete kalshibot
 *   pm2 start ecosystem.config.js --only kalshibot-live
 *   pm2 save
 *   pm2 logs kalshibot-live
 *
 * Back to paper:
 *   pm2 delete kalshibot-live
 *   pm2 start ecosystem.config.js --only kalshibot
 *   pm2 save
 *
 * Monitoring: pm2 status | pm2 monit
 * Emergency:  pm2 stop kalshibot-live | touch kill_switch.txt
 */
const path = require("path");
const os = require("os");
const REPO_ROOT =
  process.env.KALSHI_BOT_ROOT || path.join(os.homedir(), "kalshi-bot");

function makeApp(name, args, envExtra) {
  return {
    name,
    script: "bot.py",
    interpreter: path.join(REPO_ROOT, "venv/bin/python"),
    cwd: REPO_ROOT,
    args,
    autorestart: true,
    max_restarts: 10,
    min_uptime: "30s",
    restart_delay: 10000,
    out_file: "pm2-out.log",
    error_file: "pm2-err.log",
    log_date_format: "YYYY-MM-DD HH:mm:ss Z",
    merge_logs: true,
    watch: false,
    env: {
      PYTHONUNBUFFERED: "1",
      ...envExtra,
    },
  };
}

module.exports = {
  apps: [
    makeApp("kalshibot", "--trading-paper", { PAPER_TRADING: "true" }),
    makeApp("kalshibot-live", "--trading-money", { PAPER_TRADING: "false" }),
  ],
};
