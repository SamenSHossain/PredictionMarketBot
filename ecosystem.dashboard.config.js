// Loopback viewer for local research artifacts.
const path = require("node:path");
module.exports = {
  apps: [{
    name: "kq-research-dashboard",
    cwd: __dirname,
    script: "apps/research/server.py",
    args: ["--port", process.env.KQ_DASHBOARD_PORT || "8765",
           "--config", process.env.KQ_DASHBOARD_CONFIG || "data/research-dashboard.json"],
    interpreter: path.join(__dirname, ".venv/bin/python"),
    env: { PYTHONUNBUFFERED: "1", PYTHONPATH: [path.join(__dirname, "src"), __dirname].join(path.delimiter) },
    exec_mode: "fork",
    instances: 1,
    watch: false,
    min_uptime: "5s",
    max_restarts: 5,
    restart_delay: 1000,
  }],
};
