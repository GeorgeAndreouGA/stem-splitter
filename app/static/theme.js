// Applies a saved light/dark choice before the page is painted.
"use strict";

try {
  const saved = localStorage.getItem("theme");
  if (saved === "light" || saved === "dark") document.documentElement.dataset.theme = saved;
} catch {
  // Storage can be blocked; the device's own setting is used then.
}
