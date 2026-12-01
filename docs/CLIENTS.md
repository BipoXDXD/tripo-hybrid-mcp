# MCP client setup

Tripo Hybrid MCP runs locally over stdio. Each client launches the same executable; its configuration location and environment rules vary. The templates target Claude Code, Codex, Cursor and Antigravity. Configuration parsing and stdio smoke checks do not establish a native end-to-end test in any of these clients.

## Prepare the server

Install Python 3.11+, Git and [uv](https://docs.astral.sh/uv/). Before adding the MCP entry, populate uv's cache and inspect the local catalog:

```bash
uvx --from 'tripo-studio-mcp[studio] @ git+https://github.com/BipoXDXD/tripo-hybrid-mcp.git@v1.3.0' tripo-studio-mcp --list-tools
```

The hybrid catalog contains 60 tools. This command may download the package and dependencies; it does not submit a paid Tripo operation or authenticate Studio. Run the explicit login separately before using Studio tools:

```bash
uvx --from 'tripo-studio-mcp[studio] @ git+https://github.com/BipoXDXD/tripo-hybrid-mcp.git@v1.3.0' tripo-studio-mcp --studio-login
uvx --from 'tripo-studio-mcp[studio] @ git+https://github.com/BipoXDXD/tripo-hybrid-mcp.git@v1.3.0' tripo-studio-mcp --studio-status
```

Login opens a browser and uses the fixed public OAuth client `studio-codex` with your own Studio account. A connection managed by another app does not substitute for this server's credential store. Ordinary server startup does not initiate browser login. Run login and the MCP server as the same operating-system user, with the same Studio state-directory settings.

For API-only operation, remove `[studio]` from the package requirement and add `--api-only` after `tripo-studio-mcp` in the server arguments. That catalog contains 31 tools and needs no Studio SDK or OAuth.

## Credentials and environment

Provide your own Tripo API key through `TRIPO_API_KEY` in the client's process environment or a private secret setting. The templates contain no key values. Do not commit a populated key or copy it into tool arguments. Shell environment variables must already be available when the client starts; a GUI app opened from a launcher may not inherit exports from a terminal. Restart the client after adjusting its environment.

On macOS, the server can instead read the existing `tripo-api-key` Keychain service. The templates select that service with `TRIPO_KEYCHAIN_SERVICE`; optionally add `TRIPO_KEYCHAIN_ONLY=1` to the server's environment to enforce Keychain-only access. Other platforms need their own environment/secret setup. Studio OAuth remains separate from the API key, and neither credential grants spending approval.

Use each client's own variable mechanism. Claude Code supports `${TRIPO_API_KEY}` in `.mcp.json`; Cursor uses `${env:TRIPO_API_KEY}`; Codex supports `env_vars = ["TRIPO_API_KEY"]` in its server table. These are alternatives to embedding the key, not portable syntax shared by every client. The Antigravity template intentionally avoids interpolation; arrange its process environment or use macOS Keychain.

## Claude Code

Add the user-scoped server:

```bash
claude mcp add --transport stdio --scope user tripo-hybrid -- uvx --from 'tripo-studio-mcp[studio] @ git+https://github.com/BipoXDXD/tripo-hybrid-mcp.git@v1.3.0' tripo-studio-mcp
```

For a shared project configuration, merge the [JSON template](../examples/clients/claude-code.mcp.json) into project-root `.mcp.json`. Keep other servers intact. Claude Code may request approval for project configuration. Reload and inspect `/mcp` or run `claude mcp list`.

If explicitly forwarding the process key in `.mcp.json`, add `"TRIPO_API_KEY": "${TRIPO_API_KEY}"` inside this server's `env` object. Ensure the variable exists before launching Claude Code. Use the [official Claude Code MCP guide](https://code.claude.com/docs/en/mcp) for installation scopes and environment expansion.

## OpenAI Codex

Add the stdio command:

```bash
codex mcp add tripo-hybrid -- uvx --from 'tripo-studio-mcp[studio] @ git+https://github.com/BipoXDXD/tripo-hybrid-mcp.git@v1.3.0' tripo-studio-mcp
```

Merge the [TOML template](../examples/clients/codex.config.toml) into `~/.codex/config.toml`, or use project `.codex/config.toml` in a trusted project. Do not create a duplicate table if the CLI already added it. The template's server table includes `env_vars = ["TRIPO_API_KEY"]` to forward that existing variable without writing its value, and `startup_timeout_sec = 120` to allow time for uvx startup. macOS Keychain remains an alternative.

Restart or reload the server, then inspect `codex mcp list` and `/mcp`. The wrapper's Studio login is the separate `tripo-studio-mcp --studio-login` command above. See the [official Codex MCP documentation](https://developers.openai.com/codex/mcp).

## Cursor

Merge the [JSON template](../examples/clients/cursor.mcp.json) into `.cursor/mcp.json` for the project or `~/.cursor/mcp.json` for your user. The entry uses `mcpServers`, stdio `command` and an argument array. Reload it in Cursor's MCP settings and check the connection status.

If explicitly forwarding the process key, add `"TRIPO_API_KEY": "${env:TRIPO_API_KEY}"` inside this server's `env` object. Do not reuse Claude Code's `${TRIPO_API_KEY}` spelling here. Confirm the key is available to Cursor's process, especially when launching the GUI.

The [Cursor MCP documentation entry point](https://prod.cursor.com/docs/mcp) can redirect as the product documentation changes. If the page or UI differs, use the MCP configuration editor and schema offered by your installed Cursor version; this guide does not claim a native Cursor end-to-end test.

## Antigravity

In the IDE, open **MCP Servers → Manage MCP Servers → View raw config**. Use the opened file or **Copy Config File Path** when available as the authority for your installation. Current documentation lists `~/.gemini/config/mcp_config.json` globally and `<workspace>/.agents/mcp_config.json` for a workspace.

Merge the [JSON template](../examples/clients/antigravity.mcp_config.json) into the file's `mcpServers` object, preserving other entries. This server runs locally: use `command`, `args` and `env`; do not replace the command with a remote `serverUrl`. Save, reload the server and check its status/logs. Antigravity CLI exposes its MCP manager through `/mcp`.

Set up the process environment or macOS Keychain as described above. The local wrapper performs its own explicit Studio login; Antigravity's remote-server OAuth settings are not needed for this stdio entry. See the [official Antigravity MCP documentation](https://antigravity.google/docs/mcp).

## Executable paths and Windows

The templates set `PYTHONUTF8=1` for consistent Python stdio encoding across platforms.

If the GUI cannot find `uvx`, replace `command` with its absolute executable path. On Windows use the actual `uvx.exe` location. A path containing spaces is one `command` string, not a command plus arguments; do not put shell quote characters inside it.

JSON requires escaped backslashes, for example `"command": "C:\\Tools\\uv\\uvx.exe"`; forward slashes such as `C:/Tools/uv/uvx.exe` also avoid JSON escaping. In TOML, use escaped backslashes in a double-quoted string or a literal single-quoted path. Unix `~` expansion is not guaranteed in an executable field. The one-line uvx commands above also avoid shell-specific line continuation.

For a pip/virtual-environment installation, use the absolute installed `tripo-studio-mcp` executable (`Scripts/tripo-studio-mcp.exe` on Windows). Remove uvx's `--from`, package requirement and executable-name arguments; retain server flags. Use an absolute `--output-dir` if you need a predictable download destination across clients.

## Verify and troubleshoot

After connecting, ask the client to call `tripo_hybrid_routes` without arguments. It reads local routing metadata without querying accounts or spending credits. A visible catalog alone does not verify API authentication or Studio authorization. The full hybrid catalog has 60 tools; API-only has 31. Client allowlists may display fewer tools.

If startup times out, first run the pinned `--list-tools` command in a terminal to finish dependency downloads, verify the executable path and check the client's startup log. For Studio authentication errors, rerun the explicit login under the same user and state-directory settings. Do not add `--list-tools`, `--studio-login` or `--studio-status` to the persistent MCP server arguments: these commands print a result and exit.

From a repository checkout, validate the downloadable templates offline with `python3 scripts/check_client_configs.py`. See [VALIDATION.md](../VALIDATION.md) for observed checks and their limits. Paid tools still default to dry-run; connecting a client does not authorize spending.
