# Bundled assets

The browser loads the globe, map and fonts from this directory. The demo can run offline after installation.

| Asset | Source | License |
| --- | --- | --- |
| `d3.v7.js` | [D3 7.9.0](https://github.com/d3/d3) | [ISC](licenses/d3-LICENSE.txt) |
| `topojson-client.v3.min.js` | [TopoJSON Client 3.1.0](https://github.com/topojson/topojson-client) | [ISC](licenses/topojson-client-LICENSE.txt) |
| `world-110m.json` | [World Atlas 2.0.2](https://github.com/topojson/world-atlas) · countries at 1:110m | [ISC](licenses/world-atlas-LICENSE.txt) |
| Inter | [Inter project](https://github.com/rsms/inter) | [OFL 1.1](licenses/inter-LICENSE.txt) |
| JetBrains Mono | [JetBrains Mono project](https://github.com/JetBrains/JetBrainsMono) | [OFL 1.1](licenses/jetbrains-mono-LICENSE.txt) |
| Oxanium | [Oxanium project](https://github.com/sevmeyer/oxanium) | [OFL 1.1](licenses/oxanium-LICENSE.txt) |

The bundled D3 distribution splits long color strings and hashes in comments so the source scan can distinguish them from credentials. The fonts are Latin variable WOFF2 files. Local declarations live in [fonts.css](fonts/fonts.css).
