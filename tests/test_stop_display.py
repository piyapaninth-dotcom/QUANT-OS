"""What the emergency stop and the order panel say: never "off" or "current" without a clear answer."""
import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

STATIC = Path(__file__).parents[1] / "tradeplat" / "api" / "static"
pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")


def run(script: str) -> Any:
    node = str(shutil.which("node"))  # our own script, on stdin
    out = subprocess.run([node, "-"], input=script, capture_output=True, text=True,  # noqa: S603
                         encoding="utf-8", check=True)
    return json.loads(out.stdout)


def test_only_a_clear_false_is_shown_as_off():
    script = (STATIC / "stop.js").read_text("utf-8") + """
const answers = [{ kill_switch: true }, { kill_switch: false }, { kill_switch: null }, {}, { detail: "x" },
  { kill_switch: 0 }, null];
const replies = [() => ({ ok: true, json: async () => ({ kill_switch: false }) }),
  () => ({ ok: false, json: async () => ({ kill_switch: false }) }), () => { throw new Error("timed out"); },
  () => ({ ok: true, json: async () => { throw new Error("not JSON"); } })];
(async () => {
  const read = [];
  for (const reply of replies) {
    globalThis.fetch = async () => reply();
    read.push(stopView(await readHealth()).state);
  }
  console.log(JSON.stringify([answers.map((a) => stopView(a).state), read]));
})();"""
    states, read = run(script)
    assert states == ["on", "off"] + ["unknown"] * 5
    assert read == ["off", "unknown", "unknown", "unknown"]


def test_the_order_panel_marks_old_missing_and_unread_prices():
    page = (STATIC / "index.html").read_text("utf-8")
    logic = re.search(r'<script id="logic">(.*?)</script>', page, re.S).group(1)
    views = run(logic + """
const t = { ask: "1", exchange_time_ms: 1000000, fetched_at: "x" };
console.log(JSON.stringify([priceView(t, 1060000), priceView(t, 1060001), priceView(null, 0),
  priceView(t, 1000000, 999000), priceView(t, 1000000, 0),
  clockView({ market_data: { trusted_time: true } }), clockView({ market_data: { trusted_time: false } }),
  clockView({ market_data: { checked: false } }), clockView(null),
  priceView({ ask: "1", fetched_at: "not a time" }, 0), priceView(t, 994999)]));""")
    assert [v["state"] for v in views] == ["ok", "warn", "warn", "unknown", "unknown",
                                           "ok", "warn", "unknown", "unknown", "warn", "warn"]
    assert "unknown" in views[9]["text"] and "future" in views[10]["text"]
    assert "60 s old" in views[0]["text"] and "OLD" in views[1]["text"] and "No answer yet" in views[4]["text"]
