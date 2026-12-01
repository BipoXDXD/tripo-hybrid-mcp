# Validation

Recorded on 2026-12-01. This document distinguishes checks on version 1.3.0 from earlier paid service tests. Live results describe the tested account, inputs and service state at that time; they are not guarantees about future availability, prices or model quality.

## Version 1.3.0

| Check | Observed result |
| --- | --- |
| Complete automated suite, Python 3.14.10, warnings treated as errors | 188 tests passed; zero skipped |
| GLB reader and inspection wrapper tests, included above | 27 tests passed |
| Independent malformed/structural probes | 419 cases; no unexpected exceptions |
| Installed MCP/stdio process with existing local assets | 15 GLBs inspected and 6 comparisons completed |
| Independent local-asset probes | 16 GLBs inspected; file hashes preserved |
| Functional MCP scenarios | 10 checks passed |
| Paid tools in the new runtime | 21 dry-runs completed; no new paid submission |
| Hybrid / API-only catalog | 60 / 31 tools |

Source and installed package hashes were checked during release verification. These local checks included meshopt-compressed Studio files, bounded image-header reads, invalid paths and references, resource limits and preservation of input files. Comparison checks detected a missing metallic/roughness map after texture upscaling in one existing sample; they do not establish semantic correspondence between materials or generalize that result to all service outputs.

The complete suite can be repeated from the repository root in an environment with the optional Studio dependencies installed:

```sh
mkdir -p work/test-tmp
TMPDIR="$PWD/work/test-tmp" PYTHONPATH=src python -W error -m unittest discover -s tests -v
```

The tests use fixtures and mocked service transports. Running them does not authorize or perform paid generation. The advertised Python compatibility range and the CI matrix do not mean that every version was executed during the local release check; the observed local run used Python 3.14.10.

## Earlier live service checks: implementation 1.2.0

- 14 paid API operations and 5 paid Studio operations completed successfully. Relevant outputs were downloaded and examined locally.
- Authentication, catalogs, queries, upload/import/export, copy, idempotency recovery and explicit API/Studio transfer were exercised. A transferred rig retained its declared 78-joint skeleton.
- 15 generated GLBs imported into Blender. Selected renders and motion checks were performed separately from the metadata inspection tool. These examples are not a controlled benchmark of API versus Studio quality.

Those paid results belong to the 1.2.0 implementation check. They were not repeated as new paid 1.3.0 executions. No account balances, credentials, signed URLs, task identifiers or private asset files are published with this validation summary.

## Client configuration compatibility

The repository includes separate examples for Claude Code, Codex, Cursor and Antigravity. All four pinned `uvx` commands were launched from the public Git source and passed MCP initialization, discovery of 60 tools, routing inspection and a local GLB inspection with the input hash preserved. No Tripo service call or model-client prompt was executed by this check.

Run `python scripts/check_client_configs.py` for offline configuration validation, or pass `--executable /absolute/path/to/tripo-studio-mcp` to exercise a locally installed server. `--smoke` executes the configured `uvx` commands and may download dependencies. This verifies the configuration and stdio transport, not native-client UI behavior, workspace discovery, authentication forwarding or end-to-end generation inside all four products. Consult [client setup](docs/CLIENTS.md) for the client-specific configuration locations and credential handling.

## Remaining gaps

- Paid end-to-end generation for `tripo_image_to_splat` and `tripo_smart_segment` was not executed. Their validation is limited to local contracts and dry-runs.
- Cancellation was exercised only on an already completed owned task; interruption of an active task remains unverified.
- No controlled `delight` A/B comparison was performed. Successful acceptance of `delight=true` does not isolate its visual effect.
- Model and parameter variants, including all P2/8K combinations, were not exhaustively tested.

The GLB tool reports declared metadata. It does not decode compressed geometry, inspect pixels, verify actual skin deformation, certify watertightness/manifoldness or judge visual quality. Unsupported image headers and truncated detail lists are explicitly reported. Current prices and approval limits must be checked before any new paid operation.
