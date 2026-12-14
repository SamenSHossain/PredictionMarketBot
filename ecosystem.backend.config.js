// Single offline worker for a Redis queue on this machine.
const path = require("node:path");
const scheduled = Boolean(process.env.KQ_BACKEND_CHECKPOINT_DIR);
const python = path.join(__dirname, ".venv/bin/python");
module.exports = {
  apps: [{
    name: "kq-research-worker",
    cwd: __dirname,
    script: scheduled ? python : "apps/backend/worker.py",
    args: scheduled ? ["-m", "apps.backend.scheduled_worker"] : ["worker"],
    interpreter: scheduled ? "none" : python,
    env: {
      PYTHONPATH: path.join(__dirname, "src"),
      PYTHONUNBUFFERED: "1",
      ...(scheduled ? {
        KQ_BACKEND_CHECKPOINT_DIR: process.env.KQ_BACKEND_CHECKPOINT_DIR,
        KQ_BACKEND_CHECKPOINT_INTERVAL_SECONDS: process.env.KQ_BACKEND_CHECKPOINT_INTERVAL_SECONDS || "3600",
        KQ_BACKEND_CHECKPOINT_RESERVE_MIB: process.env.KQ_BACKEND_CHECKPOINT_RESERVE_MIB || "0",
      } : {}),
    },
    exec_mode: "fork",
    instances: 1,
    watch: false,
    min_uptime: "5s",
    max_restarts: 5,
    restart_delay: 1000,
  }],
};
