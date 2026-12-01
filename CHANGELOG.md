# Changelog

## 1.3.0 — 2026-12-01

- Add `tripo_inspect_model` for read-only inspection of local GLB files, with optional comparison against a baseline file. Reports declared geometry counts, UV attributes, material map presence, embedded PNG/JPEG dimensions, skins and animation metadata, plus a SHA-256 digest.
- Bound file size, JSON size, nesting, structural work and report detail. Never resolve external resources or echo arbitrary document strings. Compressed geometry remains metadata-only.
- Include inspection in offline cost planning as a zero-credit step. Catalog totals are 60 tools with Studio enabled and 31 in API-only mode.
- Publish the API-first hybrid implementation with optional Studio OAuth, separate account billing, explicit spending/write approval, offline dry-runs, cost planning and explicit asset transfer between services. API failures do not automatically switch to Studio.
- Keep the `tripo-studio-mcp` distribution name and command for compatibility. The public repository is now [tripo-hybrid-mcp](https://github.com/BipoXDXD/tripo-hybrid-mcp).

Validation scope and remaining gaps are recorded in [VALIDATION.md](VALIDATION.md). This release does not claim full glTF validation, visual-quality scoring, production-ready geometry or exhaustive service/model coverage.
