"use strict";
// one titled table, shared by the portfolio and risk pages; text only, never HTML
function table([title, heads, rows]) {
  const part = document.createElement("section");
  part.append(Object.assign(document.createElement("h2"), { textContent: title }));
  if (!rows.length) {
    part.append(Object.assign(document.createElement("p"), { textContent: "None." }));
    return part;
  }
  const grid = document.createElement("table");
  [heads, ...rows].forEach((cells, n) => {
    const row = grid.insertRow();
    cells.forEach((text) => row.append(
      Object.assign(document.createElement(n ? "td" : "th"), { textContent: text })));
  });
  part.append(grid);
  return part;
}
