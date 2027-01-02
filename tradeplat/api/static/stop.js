"use strict";
// shared by the chart page and the Risk Center: only a clear `false` from the app is ever shown as off
function stopView(health) {
  if (health?.kill_switch === true)
    return { state: "on", text: "⛔ Emergency stop ON: new buys are blocked. Selling still works." };
  if (health?.kill_switch === false)
    return { state: "off", text: "✓ Emergency stop off: buys are still checked by the risk rules." };
  return { state: "unknown", text: "? Emergency stop state UNKNOWN: the app did not give a clear answer." };
}

// never waits more than 8 seconds (less than the 10 between checks); anything but a good answer is null
async function readHealth() {
  try {
    const reply = await fetch("/health", { cache: "no-store", signal: AbortSignal.timeout(8000) });
    return reply.ok ? await reply.json() : null;
  } catch {
    return null;
  }
}

// the text is written only when it changes, so a screen reader is not told the same thing every 10 seconds
function showState(element, view) {
  element.dataset.state = view.state;
  if (element.textContent !== view.text) element.textContent = view.text;
}
