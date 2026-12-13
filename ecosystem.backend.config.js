// Single offline worker for a Redis queue on this machine.
const path = require("node:path");
module.exports = {
  apps: [{
    name: "kq-research-worker",
    cwd: __dirname,
    script: "apps/backend/worker.py",
    args: ["worker"],
    interpreter: path.join(__dirname, ".venv/bin/python"),
    env: { PYTHONPATH: path.join(__dirname, "src"), PYTHONUNBUFFERED: "1" },
    exec_mode: "fork",
    instances: 1,
    watch: false,
    min_uptime: "5s",
    max_restarts: 5,
    restart_delay: 1000,
  }],
};
