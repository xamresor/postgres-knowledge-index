"""The KI icon (the same mark as web/favicon.svg and docs/public/favicon.svg), for the pages the server renders itself."""
from __future__ import annotations

from urllib.parse import quote

ICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg"
     viewBox="0 0 64 64">
  <defs>
    <linearGradient id="ki-threads"
                    gradientUnits="userSpaceOnUse"
                    x1="21" y1="32" x2="36" y2="32">
      <stop offset="0" stop-color="#a855f7"/>
      <stop offset="1" stop-color="#ec4899"/>
    </linearGradient>
    <radialGradient id="ki-node"
                    gradientUnits="userSpaceOnUse"
                    cx="46" cy="32" r="13">
      <stop offset="0" stop-color="#ffbe45"/>
      <stop offset="0.5" stop-color="#ff9b29"/>
      <stop offset="1" stop-color="#f97316"/>
    </radialGradient>
    <radialGradient id="ki-glow">
      <stop offset="0" stop-color="#f97316" stop-opacity="0.55"/>
      <stop offset="0.45" stop-color="#f97316" stop-opacity="0.28"/>
      <stop offset="0.75" stop-color="#f97316" stop-opacity="0.08"/>
      <stop offset="1" stop-color="#f97316" stop-opacity="0"/>
    </radialGradient>
  </defs>
  <rect width="64" height="64" rx="14" fill="#100c18"/>
  <circle cx="45" cy="32" r="19" fill="url(#ki-glow)"/>
  <g fill="none" stroke="url(#ki-threads)"
     stroke-width="5" stroke-linecap="round">
    <path d="M21 15.5 C29 15.5 29 26 36 26"/>
    <path d="M21 32 H36"/>
    <path d="M21 48.5 C29 48.5 29 38 36 38"/>
  </g>
  <g fill="#a855f7">
    <rect x="9" y="9" width="13" height="13" rx="3.5"/>
    <rect x="9" y="25.5" width="13" height="13" rx="3.5"/>
    <rect x="9" y="42" width="13" height="13" rx="3.5"/>
  </g>
  <rect x="35" y="22" width="20" height="20"
        rx="5" fill="#f97316"/>
  <rect x="35" y="22" width="20" height="20"
        rx="5" fill="url(#ki-node)"/>
</svg>
"""

# a data: URI, so a page needs no extra route; CSP allows it with img-src data:
ICON_LINK = '<link rel="icon" type="image/svg+xml" href="data:image/svg+xml,%s">' % quote(" ".join(ICON_SVG.split()), safe=" =:/,.-")
