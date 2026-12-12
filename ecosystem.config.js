// Local, offline replay of a saved BTC study. No collector or order process.
const path = require("node:path");
const week = process.env.KQ_BASIS_WEEK || "20261212";
if (!/^\d{8}$/.test(week)) throw new Error("KQ_BASIS_WEEK must be YYYYMMDD");

module.exports = {
  apps: [{
    name: "kq-btc-basis-" + week,
    cwd: __dirname,
    script: "studies/lbtrading/window_basis.py",
    args: ["report", "data/btc-volatility-" + week + "-observed", "data/btc-basis-" + week],
    interpreter: path.join(__dirname, ".venv/bin/python"),
    env: { PYTHONPATH: path.join(__dirname, "src"), PYTHONUNBUFFERED: "1" },
    exec_mode: "fork",
    instances: 1,
    autorestart: false,
    watch: false,
  }],
};
