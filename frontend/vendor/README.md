# Vendored third-party files

Served from `/static/vendor/` instead of a CDN, for two reasons:

* **Security.** The Content-Security-Policy allows scripts, styles and fonts from this site only
  (`script-src 'self'`), so a compromised CDN can't inject code into the page.
* **Privacy.** Visitors' browsers never contact Google Fonts or a CDN, so their IP addresses aren't
  shared with third parties (GDPR).

Every file is byte-for-byte the upstream release, fetched with `npm pack` (which checks the registry's SHA-512).
`tests/test_frontend_assets.py` checks the SHA-256 sums below, so a file can't change unnoticed.

| File | Package | License |
|---|---|---|
| `chart.umd.min.js` | `chart.js@4.6.2` (`dist/chart.umd.min.js`) | MIT, `chart.js-LICENSE.md` |
| `fonts/fraunces-latin-opsz-normal.woff2`, `fonts/fraunces-latin-opsz-italic.woff2` | `@fontsource-variable/fraunces@5.3.0` (latin subset, weight and optical-size axes) | SIL OFL 1.1, `fonts/Fraunces-OFL.txt` |
| `fonts/jetbrains-mono-latin-400-normal.woff2`, `fonts/jetbrains-mono-latin-600-normal.woff2` | `@fontsource/jetbrains-mono@5.3.0` (latin subset) | SIL OFL 1.1, `fonts/JetBrainsMono-OFL.txt` |

SHA-256:

```
3f288f4f26882c26b58931fb586a9b4f30370b5de38d69dc005b0bd05b08e113  chart.umd.min.js
066710ce7ed235a339d3d6cdcc8b55c0bea5632232662d83aacea25852108271  fonts/fraunces-latin-opsz-italic.woff2
7234ed860a9cc83045413c4faee63c960a8f2d1917adcf728119307d56e0d783  fonts/fraunces-latin-opsz-normal.woff2
14425ba9c695763c1547f48a206b7aa60350a33ae23de09f0407877f3fcd89eb  fonts/jetbrains-mono-latin-400-normal.woff2
400c6bfda18d5d14acad1c15d6dcb9f8e13c015e7286317e0b9a482539bef147  fonts/jetbrains-mono-latin-600-normal.woff2
```

To update: `npm pack <package>@<version>` in an empty folder, extract it, copy the same files over, then update
the versions and sums here and in `tests/test_frontend_assets.py`.
