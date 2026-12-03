## Summary

Task 1.7 — UI CSP: remove `unsafe-inline` from CSP, extract inline JS/CSS to static files, add nonce.

## Changes

- **factory/ui/static/app.js** (new) — all inline JavaScript extracted from index.html
- **factory/ui/static/styles.css** (new) — all inline CSS extracted from index.html
- **factory/ui/static/index.html** — references external JS/CSS, nonce placeholder for script tags
- **factory/ui/server.py** — add `/static/` endpoint, generate per-request nonce, CSP with `script-src 'nonce-...'`, remove `unsafe-inline` from `script-src`
- **tests/test_ui.py** — update `page_text()` helper to include external JS/CSS for testing

## CSP Changes

- `script-src 'nonce-<generated>'` (no `unsafe-inline`)
- `style-src 'self'` (inline styles via `style=` attributes still allowed; can be addressed in follow-up)
- Nonce generated per-request, injected into `<script nonce="...">` and CSP header

## Testing

- All 604 tests pass (604/604)
- `ruff check factory/ tests/` — clean
- `factory doctor` — DOCTOR OK
- Manual verification: UI loads, static files served, nonce present in response, CSP header correct