# Everything 2.4.1 MCP playground

Use Linux or WSL, Node.js 24+, pnpm, and the ESKit Python virtual environment. The playground uses the official Everything package over real localhost HTTP. Its configuration contains no production hosts or credentials.

## Install the pinned package

Run from the ESKit repository root. The download requires npm-registry access. The package, store, dependency lockfile, and package-manager home are isolated from ESKit.

```bash
package_dir=$(mktemp -d /tmp/eskit-everything-241.XXXXXX)
mkdir -p "$package_dir/home"
printf '{"name":"eskit-everything-test","private":true}\n' > "$package_dir/package.json"
pnpm_bin=$(command -v pnpm)
node_dir=$(dirname "$(command -v node)")
env -i HOME="$package_dir/home" PATH="$node_dir:/usr/bin:/bin" \
  "$pnpm_bin" --dir "$package_dir" add --registry=https://registry.npmjs.org \
  --store-dir "$package_dir/store" --ignore-scripts --save-exact \
  @modelcontextprotocol/server-everything@2.4.1
printf 'Package directory: %s\n' "$package_dir"
```

The top-level package is pinned. Keep the generated lockfile if you need to reproduce the same transitive dependency resolution.

## Manual foreground server

In the install terminal, start the server from the repository root. The harness starts the package's `dist/index.js streamableHttp` with a minimal environment and verifies ownership of the IPv4 loopback listener before printing the strict config path.

```bash
.venv/bin/python experiments/mcp_everything_live.py --package-dir "$package_dir" --serve
```

Use the printed config path in a second terminal. The default endpoint is `http://127.0.0.1:30131/mcp`. The harness refuses to start if the port is occupied. Choose a different localhost port with `--port` rather than stopping an unrelated service.

From the ESKit repository root in the second terminal:

```bash
config=/tmp/eskit-everything-live.XXXXXX/strict.json
client_home=$(dirname "$config")
eskit_local() {
  env -i HOME="$client_home" TMPDIR="$client_home" PATH=/usr/bin:/bin LANG=C.UTF-8 \
    "$PWD/.venv/bin/python" "$PWD/eskit.py" mcp "$@" --config "$config"
}

eskit_local list
eskit_local status everything --json
eskit_local tools everything
eskit_local show everything echo --json
eskit_local call everything echo --args '{"message":"localhost fixture"}' --json
echo "$?"
```

For the last command, type `yes` at the stderr prompt to approve or rerun and type `no` to decline. With `--json`, stdout carries one result envelope. Piping the answer to stdin leaves strict interactive confirmation unavailable. The process returns 2 on decline. Use only synthetic values because `--args` can appear in shell history and process listings.

Additional contracts exercised by the harness:

```bash
eskit_local call everything get-sum --args '{"a":2,"b":3}'
eskit_local call everything get-structured-content --args '{"location":"Chicago"}'
eskit_local call everything get-structured-content --args '{"location":"Chicago"}' --json
eskit_local call everything get-header-params --args '{"region":"café"}' --json
eskit_local call everything get-resource-links --args '{"count":2}'
eskit_local call everything get-tiny-image --args '{}' --json
eskit_local call everything get-resource-reference --args '{"resourceType":"Text","resourceId":2}' --json
eskit_local call everything echo --args '{"message":42}' --json
```

Successful echo and arithmetic return processed text. Structured weather data renders as a key/value table in human mode and structured JSON in JSON mode. On modern negotiation, the header tool reports the Unicode argument and its SDK-encoded header. Resource links are displayed without retrieval. Image and embedded resource outcomes are expected to show execution success and processing blocked, with no processed result. Invalid echo arguments fail before confirmation. Inspect `execution.status` and `processing.status` independently. Status 1 covers operational failure, remote tool error, or blocked/failed processing. A permitted request count does not prove remote execution.

Stop with Ctrl+C in the server terminal. The harness stops its process group, verifies that its listener is gone, and removes its generated config and runtime directory. Retain or remove only the temporary package directory you created when you are done.

## Automated opt-in run

Stop the manual instance first or give the automated run a different port. It creates its own strict and narrowly pre-confirmed test configurations, checks actual CLI contracts before invoking, and automatically stops its server. The JSONL records status and timing summaries without raw replies or argument values.

```bash
timeout 200 .venv/bin/python experiments/mcp_everything_live.py \
  --package-dir "$package_dir" --output /tmp/eskit-everything-results.jsonl
```

A blocked port or failed launch is reported as a harness error. Handled CLI failures include a reason in the JSON envelope. An incompatible installed package fails the startup version check. Clean up the temporary package directory only after its manual or automated server has stopped.

Sources: [Everything 2.4.1 release](https://github.com/modelcontextprotocol/servers/releases) and [official tool and protocol descriptions](https://github.com/modelcontextprotocol/servers/blob/main/src/everything/docs/features.md).
