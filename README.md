# ESKit

ESKit is a lightweight command-line toolkit for managing Elasticsearch repositories, snapshots, indices, and reindex operations across multiple environments.

It is designed for operators who regularly work with snapshot-based backup and restore workflows and want a simple, cache-driven interface instead of repeatedly typing Elasticsearch API requests.

> ⚠️ **Status: Work in Progress (WIP)**\
> Snapshot, repository, index, and rsync-based repository archiving workflows are stable and actively
> used in personal environments.\
> Advanced job tracking is still in development.

---

## Why ESKit?

Managing Elasticsearch snapshots often involves repetitive API calls:

- List repositories
- List snapshots
- Create snapshots
- Restore snapshots
- Delete indices
- Reindex data
- Check restore progress

Design Philosophy:
- For repeatable operational workflows
- Fail-safe by default
- No direct cluster coupling
- Explicit destructive operations
- Cache-first visibility
- SSH as the only control plane

ESKit provides a consistent CLI workflow:

1. Pull cluster metadata into a local cache
2. Browse repositories, snapshots, and indices locally
3. Execute Elasticsearch operations through SSH
4. Track long-running jobs such as reindex tasks

---

## Features

### Repository Management

- Create snapshot repositories
- Delete repositories
- View repository configuration
- Browse cached repository information

### Snapshot Management

- Create snapshots
- Delete snapshots
- Restore snapshots
- View snapshot details
- Browse cached snapshot metadata

### Index Management

- Create indices
- Delete indices
- View mappings and settings
- Browse cached index information

### Reindex Operations

- Start asynchronous reindex jobs
- Store job metadata locally
- Track Elasticsearch task IDs

### Archive Management
- Synchronize data with rsync
    - Treats data on the ESKit host as a managed archive
    - Create an archive with remote host data
    - Transfer archive data to another local or remote location
- Support operations
    - Incremental update by keeping local data
    - Synchronized update or mirroring with source data

### ILM Management
- List available ILM policies.
- Enrich index data with associated ILM data.
- Advanced operation to be added later.

### Cache System

ESKit maintains a local cache for:

- Repositories
- Snapshots
- Indices
- Cluster Version
- Archives
```text
.eskit/
├── jobs (archive-related jobs)
|     └── <job_id>.json
└── <host>/
    └── cache/
        ├── indices.json
        ├── repos.json
        ├── snapshots.json
        ├── ilms.json
        ├── version.json
        ├── jobs
        |     └── <job_id>.json
        └── archives
              └── <archive_name>.json
```
This allows fast inspection without repeatedly querying Elasticsearch.

### AI Assistant

- Natural-language interface to ESKit commands
- Multi-step agent workflows
- Optional AI execution tracing
- Support for cloud and local LLMs

ESKit includes an optional AI interface that allows you to interact with ESKit using natural language.

The AI assistant can use existing ESKit commands as tools to perform multi-step operations. It can inspect the current state, execute commands, wait between operations, verify results, and ask for additional information when needed.

The AI interface does not bypass ESKit's existing command and safety mechanisms. Operations are still executed through ESKit, including push protection and destructive-operation confirmation.

### Using Claude

The AI interface supports Anthropic Claude models.

Install the Anthropic Python package:

```bash
pip install anthropic
```

Set your Anthropic API key:

```bash
export ANTHROPIC_API_KEY="your-api-key"
```

On Windows PowerShell:

```powershell
$env:ANTHROPIC_API_KEY="your-api-key"
```

You can then use the AI assistant with:

```bash
eskit ai "show me the latest snapshots"
```

Specify a model with `--model`:

```bash
eskit ai "show me the latest snapshots" \
  --model claude-haiku-4-5-20251001
```

### MCP protocol tracing

Add `--trace --trace-protocol` to a traced MCP command. Use `--trace-path` to choose the JSONL output file.

```bash
eskit mcp status SERVER --config CONFIG.json --trace --trace-protocol --trace-path ./mcp-status.jsonl
```

ESKit chooses one inbound observer per connection attempt. The stock MCP Python SDK uses HTTP-based capture. A compatible experimental SDK build exposing `inbound_payload_observer` uses the SDK's decoded JSON bodies and framed SSE data before JSON-RPC validation. This preserves original remote envelopes and IDs in captured messages, subject to capture limits and trace disclosure. The experimental callback is a local development capability.

HTTP capture can report unsupported encodings and incomplete bodies. The SDK observer reports omissions for payloads presented to capture and can observe gzip JSON and SSE through the SDK's decoder. Unsupported media and incomplete SSE frames may never reach that callback. Protocol tracing records JSON-RPC observations and does not provide an HTTP exchange log. Outbound observation remains after ESKit's request guard.

Use `mcp call --debug` to enable general debug logging and bounded MCP response diagnostics when available. To see which inbound observer ESKit selected, run a traced call with debug logging enabled:

```bash
eskit mcp call SERVER TOOL --config CONFIG.json --args '{}' --debug \
  --trace --trace-protocol --trace-path ./mcp-call.jsonl
```

Look for `MCP inbound protocol observation: http` or `MCP inbound protocol observation: sdk` on stderr.

### MCP HTTP network tracing

`--trace-network` adds HTTP exchange metadata to an existing trace. It works on standalone MCP `status`, `tools`, `show` and `call`, and on MCP traffic during an AI session. Enable it independently of `--trace-protocol` or use both together.

| Flag | Observation layer |
|---|---|
| `--trace` | Application and agent execution |
| `--trace-logs` | Application logging where supported |
| `--trace-protocol` | MCP JSON-RPC messages |
| `--trace-network` | MCP HTTP exchange metadata |

```bash
eskit mcp status SERVER --config CONFIG.json --trace --trace-network --trace-path ./mcp-network.jsonl
eskit mcp call SERVER TOOL --config CONFIG.json --args '{}' \
  --trace --trace-network --trace-protocol --trace-path ./mcp-combined.jsonl
```

Network events capture the HTTP method, sanitized URL, selected headers, response status, and elapsed time to response headers. URLs omit credentials in the authority, query strings, and fragments. Existing trace disclosure policies also apply. Response and request bodies, stream completion, provider traffic and Elasticsearch traffic are outside this feature. Error events are best-effort when an HTTP request error reaches ESKit. An exchange may have only a request event if no response headers are observed or if the SDK handles the failure internally.

#### Ordering in combined traces

An event's `timestamp` records when ESKit creates the event. Its `sequence_id` records publication order. Network and protocol observations can be buffered and published independently, so the trace does not guarantee chronological order across layers. For example, the HTTP request and response records can appear before the corresponding MCP request and response records even though the underlying activities were interleaved.

Use timestamps and sequence IDs to understand event creation and publication. They cannot, on their own, reconstruct the precise cross-layer timeline. Capturing source-level observation timestamps consistently across layers and supporting chronological reconstruction are deferred.

### Data disclosure policy

Choose the AI session's configuration with `eskit ai --config`. Native tools inherit that validated configuration for the session and can select hosts within it.

Set an optional `data_policy` on a host entry or an `mcp_servers` entry in your JSON configuration. The built-in policy is `passthrough`. Omission has the same behavior. Policy names must be registered in ESKit code. MCP's `policy` field still controls execution confirmation independently.

Data policies apply at the MCP CLI tool-result boundary and the built-in AI console transcript and trace boundaries. A registered policy may support only some destinations. An unsupported destination withholds the payload. Native standalone command output, provider requests, logs, and exports are outside this coverage.

Explicit selections on disabled MCP servers are validated and included when resolving unknown event provenance. A restrictive selection can withhold an unattributed event even when its server is disabled. Disabled servers remain unavailable for connections.

### Dynamic Command Contexts

ESKit AI uses dynamic command contexts to control which ESKit capabilities are provided to the model.

Instead of loading the complete ESKit command definition for every request, the assistant starts with a lightweight overview of the available capabilities. It can then load the detailed command context it needs while working on the request.

For example, a request involving indices may cause the assistant to load the `index` context before determining the appropriate ESKit command and arguments. A multi-step operation can load additional contexts as they become necessary.

This keeps the AI interface derived from the same ESKit command definitions used by the CLI while avoiding the need to provide every command definition to the model for every request.

If you already know which contexts are relevant, they can be provided when starting the AI assistant:

```bash
eskit ai "show me the available indices" --contexts cat
```

Multiple initial contexts can also be provided:

```bash
eskit ai "pull the latest cache and show me the available indices" \
  --contexts pull index cat
```

Initial contexts do not restrict the assistant to those capabilities. If another context is required while processing the request, the assistant can load it dynamically.

This allows ESKit AI to use a small initial command context for discovery while still having access to the full ESKit command interface when needed.

### Multi-Step Operations

The AI assistant can perform multiple ESKit operations as part of a single request.

For example:

```bash
eskit ai "Check my snapshots and create any missing daily snapshots for September 2026"
```

The assistant can inspect the cached Elasticsearch metadata, determine what is missing, execute the required operations, and verify the resulting state.

For operations that should be separated by a delay, you can also specify a wait:

```bash
eskit ai "Create the missing snapshots and wait about 30 seconds between each snapshot"
```

### Confirmation and Safety

ESKit remains responsible for executing operations and enforcing its safety mechanisms.

For example, a push-protected host can prevent a mutating operation even when the AI assistant requests it:

```text
Host: HP-DO is push protected.
```

Destructive operations such as deleting an index still require confirmation unless explicitly overridden by the appropriate ESKit option.

The AI assistant therefore acts as an interface to ESKit rather than having direct access to the Elasticsearch cluster or host credentials.

### AI Tracing

AI execution can optionally be recorded as a JSONL trace:

```bash
eskit ai "show me the latest snapshots" --trace
```

By default, trace files are automatically created under:

```text
.eskit/traces/
```

You can specify a trace path explicitly:

```bash
eskit ai "show me the latest snapshots" \
  --trace \
  --trace-path ./trace.jsonl
```

A trace records the sequence of AI events, including model interactions, tool calls, tool results, user input, and the final response.

Tracing can be useful for understanding and debugging multi-step agent behavior.

### Supported Models

Use:

```bash
eskit ai --help
```

to see the currently supported models.

Anthropic Claude models require an Anthropic API key. Local models can also be used through Ollama when configured.

---

## Architecture

ESKit communicates with Elasticsearch through SSH.
```mermaid
flowchart
    subgraph canvas["ESKit Example"]
        ESKitHost
        subgraph vm[VM e.g. Detection Hub]
            host_vm["Host"]
            elasticsearch_vm["Elasticsearch"]
        end
        subgraph remotehost[Remote e.g. Honeypot]
            host_remote["Host"]
            elasticsearch_remote["Elasticsearch"]
        end
    end

    subgraph ESKitHost["ESKit Host"]
        direction TB
        eskit["ESKit"]
        archives["Archives"]
        elasticsearch_local["(Optional) Elasticsearch"]
    end

    eskit -->|ssh|host_vm
    eskit -->|rsync sync/mirror|host_vm
    host_vm -->|curl localhost:9200| elasticsearch_vm

    eskit -->|ssh|host_remote
    host_remote -->|rsync pull|eskit
    host_remote -->|curl localhost:9200| elasticsearch_remote

   
```

- No Elasticsearch Python client is required.
- Elasticsearch is accessed locally on each host via curl localhost:9200 over SSH, so ESKit does not require a TLS-enabled client connection to the cluster.
- ESKit host can synchronize data from the remote host for archiving and transferring it to another host.
- Centralizes archive synchronization on the ESKit host, eliminating the need to configure direct data transfer between non-ESKit hosts.
- For snapshot archives, an optional local Elasticsearch cluster can be deployed on the ESKit host to inspect and manage archived snapshot repositories.
---

## SSH Login

This tool supports connecting to hosts with SSH by using paramiko. Currently, it supports:
- Key authentication
- Password authentication

For key authentication, it supports SSH-Agent, a Runtime passphrase prompt (Ed25519Key only), or an unencrypted key. It's highly recommended to utilize SSH-Agent to avoid repeated passphrase prompts.

For password authentication, it currently does not support environment variables, so passwords need to be in the config file. This is intended primarily for lab and development environments.

### Security Notes

- SSH key authentication is recommended.
- Password authentication is supported primarily for lab and development environments.
- Production deployments should use SSH keys or SSH-Agent where possible.
- Do not commit `.eskit/config.json` to source control.
- Archive operations that use password authentication
may require `sshpass` to be installed on the ESKit host.

### SSH Authentication (Recommended)

ESKit supports SSH key authentication through `ssh-agent`. Using `ssh-agent` avoids storing SSH passwords in configuration files and allows passphrase-protected keys to be unlocked once per session.

#### Start `ssh-agent`

Linux/macOS/WSL:

```bash
eval "$(ssh-agent -s)"
```

Example output:

```text
Agent pid 12345
```

#### Add an SSH Key

Default keys:

```bash
ssh-add ~/.ssh/id_ed25519
```

or

```bash
ssh-add ~/.ssh/id_rsa
```

Custom key:

```bash
ssh-add ~/.ssh/my_private_key
```

If the key is passphrase protected, you will be prompted to enter the passphrase once:

```text
Enter passphrase for /home/user/.ssh/id_ed25519:
```

#### Verify Loaded Keys

```bash
ssh-add -l
```

Example output:

```text
256 SHA256:xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx user@host (ED25519)
```

Once a key is loaded into `ssh-agent`, ESKit and Paramiko can automatically use it for SSH connections without requiring passwords or repeated passphrase prompts.

---

## Installation

### Requirements

-   Python 3.9+
-   paramiko
- `rsync` (required for archive features; available on Linux, macOS, WSL, and environments such as MinGW/MSYS2 or Cygwin on Windows)

### Setup

Clone the repository:

```bash
git clone <repo-url>
cd eskit
```

### User Set-up (Recommended)

Install pipx:

Linux/Ubuntu/WSL
```bash
sudo apt install pipx
pipx ensurepath
```

macOS
```bash
brew install pipx
pipx ensurepath
```

Run Pipx
```bash
pipx install .
eskit --help
```

### Development Set-up

Create VEnv: 

Linux/macOS/WSL
```bash
python3 -m venv .venv
source .venv/bin/activate
```

Windows:
```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
```

Pip install:
```bash
pip install -e .
eskit --help
```

---

Running:

```bash
eskit --help
```
```bash
eskit init --demo
```

## Quick Demo
```bash
git clone ...
cd eskit

pipx install .

eskit init --demo
eskit status
eskit cat repo
```

### What you can do with the demo
In the demo, you can explore how eskit works out of the box:
- You can view cached data with commands.
- You can try to use the --dry-run option on commands that would modify data on the host side. The option will give you a preview of the Elasticsearch API request.

Also, you could extend the configuration to your host and try.

## Uninstall

### pipx Installation

```bash
pipx uninstall eskit
```

### Development Installation (virtual environment)

Deactivate and remove the virtual environment:

```bash
deactivate
rm -rf .venv
```

If installed into an active virtual environment:

```bash
pip uninstall eskit
```

> Removing ESKit does not automatically remove local workspaces (e.g. `.eskit/` cache directories or archives) created by `eskit init`. Remove them manually if no longer needed.

---

## Command Overview

#### Initialize ESKit

```bash
eskit init
```

This creates an initial config file.

#### Initialize Demo
```bash
eskit init --demo
```

This initializes with a demo cache file to explore the tool.

### Select a Host

```bash
eskit host show
eskit host set prod
eskit host get
```

### Show ESKit Status

```bash
eskit status
```
- Data Source: Config | Cache
This command shows the host information, including the Elasticsearch cluster information in cache.

### Pull Metadata

```bash
eskit pull
```
- Data Source: Elasticsearch

---

## View Metadata
```bash
eskit cat <repo/snap/index/ilm>
```
- Data Source: Cache
- Operation Type: View

This shows the metadata in cache.

## Repository Workflow

Create a repository:

```bash
eskit repo create backup-repo \
  --location /data/snapshots
```
- Data Destination: Elasticsearch
- Operation Type: Mutating

Show repository or snapshot information:

```bash
eskit repo show backup-repo
eskit repo show backup-repo/snapshot1
```
- Data Source: Cache
- Operation Type: View

Delete a repository:

```bash
eskit repo delete backup-repo
```
- Data Destination: Elasticsearch
- Operation Type: Mutating | Destructive

---

## Snapshot Workflow

Create a snapshot:

```bash
eskit snap create backup-repo/nightly-2026.06.01
```
- Data Destination: Elasticsearch
- Operation Type: Mutating
- You can use **--index** option to speicify which indices to include.
> ⚠️ **Wildcard Note**\
> You may use a wildcard in the index name, but I observed that Elasticsearch would include hidden indices that match the expression. You may exclude such indices during restoration by explicitly specifying the index name.
- You can use **--wait** option to wait for the snapshot creation to be completed.

Restore a snapshot:

```bash
eskit snap restore backup-repo/nightly-2026.06.01
```
- Data Destination: Elasticsearch
- Operation Type: Mutating
- You can use **--wait** option to wait for the snapshot creation to be completed.
- You can use **--ilm <policy_name>** to assing new ilm policy.
- You can use **--remove-ilm** to remove the original ilm.


Delete a snapshot:

```bash
eskit snap delete backup-repo/nightly-2026.06.01
```
- Data Destination: Elasticsearch
- Operation Type: Mutating | Destructive


Show repository or snapshot information:

```bash
eskit snap show backup-repo/snapshot1
```
- Data Source: Cache
- Operation Type: View
- Equivalent to the repo show with snapshot name 

---

## Index Workflow

Create an index:

```bash
eskit index create test-index
```
- Data Destination: Elasticsearch
- Operation Type: Mutating

Delete an index:

```bash
eskit index delete test-index
```
- Data Destination: Elasticsearch
- Operation Type: Mutating | Destructive

Show index information:

```bash
eskit index show test-index
```
- Data Source: Elasticsearch
- Operation Type: View

Check index status (after restoring snapshot):

```bash
eskit index status test-index
```
- Data Source: Elasticsearch
- Operation Type: View

---

## Reindex Workflow

Start a reindex operation:

```bash
eskit reindex source-index destination-index
```
- Data Source: Elasticsearch
- Operation Type: Mutating

Check jobs:

```bash
eskit job list
```
- Data Source: Cache
- Operation Type: View

Show a job:

```bash
eskit job show <job-id>
```
- Data Source: Cache
- Operation Type: View

Check the Elasticsearch task status:

```bash
eskit task get <task-id>
```
- Data Source: Elasticsearch
- Operation Type: View

---

## Archive Workflow

Archive Config:
```json
{
"host": "RemoteHost",
...
"archives":[
  {"type": "snapshot", "name": "snapshots", "remote_src":"/home/zach/snapshots", "local_dst": "snapshots",
  }
            ]
...
}
```
- Remote host is resolved automatically.

Synchronize data with a remote host incrementally:

```bash
eskit archive pull <archive-name>
```
- Data Source: Remote Host
- Operation Type: Mutating(local host archive)
- Use --contents option to synchronize only the contents to avoid creating the top-level folder.

Synchronize data with a remote host by mirroring:

```bash
eskit archive sync <archive-name>
```
- Data Source: Remote Host
- Operation Type: Mutating(local host archive) | Destructive(local host archive)
- Use --contents option to synchronize only the contents to avoid creating the top-level folder.

Transfer data to another host or within the local host:
```bash
eskit archive push <archive-name> --dst <target location>
```
- Data Source: Local Archive
- Operation Type: Mutating(target location) | Destructive(target location)
- Use --contents option to synchronize only the contents to avoid creating the top-level folder.
- This operation performs mirroring, which could delete the target location's data depending on the archive updates on the local host.
- Target location format:
For a Remote Host:
```bash
<ESKit Host Name>:<path>
e.g. VM-Host:/home/mike/snapshot
```
For a local location:
```bash
<path>
e.g. /home/mike/snapshot
```
ESKit resolved the hostname based on the host configuration.

List archive cache:
```bash
eskit archive list
```
- Data Source: Cache
- Operation Type: View

Show specific archive in cache:
```bash
eskit archive show <archive-name>
```
- Data Source: Cache
- Operation Type: View

### Elasticsearch Compatibility Overview

| Artifact              | Older → Newer Version                            | Newer → Older Version   |
| --------------------- | ------------------------------------------------ | ----------------------- |
| Live data directory   | Usually supported                                | Generally not supported |
| Snapshot repository   | Often supported within documented version limits | Generally not supported |
| Lucene index segments | Typically readable by newer versions             | Frequently unsupported  |

> **Note:** Elasticsearch upgrades should generally be treated as one-way operations. Once a newer version writes data, metadata, or snapshots, older versions may no longer be able to read or restore them.

> Version information is available in the host version, snapshot, and index cache which can be used to determine compatibility for different Elasticsearch cluster. 

### Elasticsearch Index Version IDs

ESKit caches the raw `index.version.created` value reported by Elasticsearch. This value is an internal Elasticsearch version identifier and may not directly correspond to the semantic version string.

Example:

```json
{
  "version": {
    "created": 9023001
  }
}
```

For the official mapping between version identifiers and Elasticsearch releases, refer to:

https://github.com/elastic/elasticsearch/blob/main/server/src/main/resources/org/elasticsearch/index/IndexVersions.csv

ESKit currently stores the raw version identifier as the source of truth and does not perform version resolution or compatibility analysis.

---

## ILM Workflow

Shows the ilm policy information.

```bash
eskit ilm show <policy-name>
```
- Data Source: Cache
- Operation Type: View

---

## Local Host Workflow

An optional local Elasticsearch cluster can be deployed on the ESKit host to inspect and restore snapshot archives.

A sample docker-compose.yml is located at:
```bash
<root_dir>/docker
```

The local host config can be defined as:
```json
{
  "name": "LocalHost",
  "localhost": true
}
```
ESKit treats the local host as another configured host and executes Elasticsearch commands directly on the local machine instead of through SSH.

Please note that ESKit does not manage the Elasticsearch cluster itself, so make sure to set up the repo config in the Dockerfile and specify the physical location of the repo to be managed or updated, depending on your environment. 

---

## Output Views

Views provide reusable output projections for commands that return metadata.
> **Note:** Views and Fields options are available for **JSON** output only for commands which accepts **--json** option.  

Example:

```json
{
  "views": {
    "snapshot-basic": [
      "snapshot",
      "state",
      "start_time",
      "end_time"
    ]
  }
}
```

Usage:

```bash
eskit cat snap --view snapshot-basic --json
```

Multiple views may be specified:

```bash
eskit cat snap \
  --view snapshot-basic \
  --view snapshot-stats  --json
```

Additional fields can be included:

```bash
eskit cat snap \
  --view snapshot-basic \
  --fields duration_in_millis  --json
```

Please check the command argument to see whether the --view or --fields options are supported.
Also, the config file in the demo or template shows some sample view configurations.

#### Example:
Before applying the view:
```bash
eskit cat index  --json
```
```json
[
  ...
  {
    "health": "yellow",
    "status": "open",
    "index": "metric-2026.05.18",
    "uuid": "o0C_RTpaSJme0se-n3LWkQ",
    "pri": "1",
    "rep": "1",
    "docs.count": "169875",
    "docs.deleted": "0",
    "store.size": "127mb",
    "pri.store.size": "127mb",
    "dataset.size": "127mb"
  }
  ...
]
```

After applying the view:
```json
"cat-index-basic":[
    "index",
    "health",
    "status",
    "docs$count",
    "store$size"
]
```
* Please note that if the fields contain the period "." in the name, please replace it with "$".
```bash
eskit cat index --view cat-index-basic --json
```
```json
[
  ...
  {
    "index": "metric-2026.05.18",
    "health": "yellow",
    "status": "open",
    "docs.count": "169875",
    "store.size": "127mb"
  }
  ...
]
```

---

## Safety Features

### Push Protection

Hosts may be marked as protected:

```json
{
  "name": "prod",
  "push-protected": true
}
```

Mutating operations require:

```bash
--push
```

Example:

```bash
eskit repo create backup-repo \
  --push
```

### Dry Run

Preview requests without executing them:

```bash
eskit snap create backup-repo/test \
  --dry-run
```

### Delete Confirmation

Destructive operations require confirmation unless:

```bash
--force
```

is specified.

---

## Configuration

Create:

```text
.eskit/config.json
```

Example:

```json
{
  "hosts": [
    {
      "name": "prod",
      "ip": "10.0.0.10",
      "push-protected": true,
      "ssh": {
        "user": "elastic",
        "identity": "~/.ssh/id_ed25519"
      }
    }
  ]
}
```

---

## Operation Workflow Example
This is how I use the eskit to perform my repository/snapshot workflow for my other project.

##### 1. Double-check which host I am working on.
```
eskit host get
eskit host set <host>
```
##### 2. Check the status of the host that I would like to operate on.
```bash
eskit status
```
##### 3. Pull the latest information.
```bash
eskit pull
```
##### 4. Check available indices
```bash
eskit cat index
```
##### 5. Create a snapshot
```bash
eskit snap create --index *2026.05.31* daily_repo/2026.05.31
```
- Wildcard is supported.
- The mutating operation will automatically update the cache after successful execution.

##### 6. Verify the created snapshot with the intended indices and state, etc.
```bash
eskit repo show daily_repo/2026.05.31 --view snapshot-basic
or
eskit cat snap --view snapshot-basic # returns list of snapshots
```
- You may need to wait until the **state** becomes **SUCCESS** by pulling data again.
- Optionally, you can use "view" to control what information is returned.

##### 7. Synchronize the snapshot from the host to my other host for restoration.

Newly created command can be used to perform the syncronization from the ESKit host and a remote host instead of using rysnc command directly.

```bash
eskit archive pull snapshots --contents
```

> ⚠️ **Archive/Rsync Note**\
> After a successful archive/rsync operation, you may need to delete the repository on the destination host side to reflect the update. That's the behavior I observed so far. Although the repository is deleted, snapshots remain.
> ```bash
> eskit repo delete <repo>
> eskit repo create <repo> --location abc
> ```

##### 8. Restore the snapshot for my other host.
* Make sure to change the host if you are operating on a single folder for multiple hosts.
```bash
eskit host set <host>
```
```bash
eskit snap restore daily_repo/2026.05.31
```

##### 9. Check the index status for restore completion.
```bash
eskit index status logs-2026.05.31
```
It will display data such as "bytes_percent" and "stage" to verify the restoration status.

Typical workflow ends here, but I ran one more step to reindex the restored index.

##### 10. Run the reindex command
For my specific use case, I will change the index's timestamp format.
```bash
eskit reindex -m timestamp-mapping logs-2026.05.31 logs-2026.05.31-ts-format-fix
```
Since reindexing can take time, it's requested without waiting for the job to complete. The command will create a cache file for a job/task and output a job ID that can be used to retrieve the job information in the cache. e.g. host/cache/jobs/job_id.json.

- Currently, eskit doesn't support updating job status since it's created, so you would need to use a command to get the status.

```bash
eskit task get iJB85gfpT2uErgzlMvmJbA:2176368  
```
You can check "status.total", "status.created", and "completed" to see progress.

##### 11. Once completed and verified, I will delete the original index.
```bash
eskit index delete logs-2026.05.31
```

---

## CLI Output Contract

ESKit separates command results from operational logs.

### Output Streams

| Stream | Purpose | Examples |
|---|---|---|
| stdout | Command result | table output, JSON output, command data |
| stderr | Operational logs | connection details, execution progress, warnings, errors |

### Output Modes

#### Human-readable (default)

Designed for interactive terminal use.

```bash
eskit cat index
```

```bash
Health  Name               Docs     Size      Version  Policy  Age    Remaining  Created At         
------  -----------------  -------  --------  -------  ------  -----  ---------  -------------------
green   log-2026.05.17     835,694  342.8 MB  9060001  (none)  (n/a)  (n/a)      2026-06-25 17:00:16
yellow  metric-2026.05.15  171,310  145.8 MB  9039003  (none)  (n/a)  (n/a)      2026-05-11 17:01:02
yellow  metric-2026.05.16  172,334  148.8 MB  9060001  (none)  (n/a)  (n/a)      2026-06-24 21:14:24
yellow  metric-2026.05.18  169,875  127.0 MB  9039003  (none)  (n/a)  (n/a)      2026-05-10 17:00:49

(Data Sources: Cache)
```

---

``` bash
eskit host show
```

``` bash

Host Configuration
------------------

General
-------
Name  DemoHost1
IP    192.0.2.10

SSH
---
User         demo-user
Port         22
Use sshpass  

Elastic
-------
User  elastic
Port  

Archives
--------
Name       Type      Type                  Type       
---------  --------  --------------------  -----------
snapshots  snapshot  /home/zach/snapshot   snapshots  
test       snapshot  /home/zach/rsynctest  ./rsynctest

(Data Sources: Config)
```

> **Note:** **JSON** output format is available for commands which accepts **--json** option.  


## Resource Schema Architecture

Early versions of ESKit treated each command independently. Core functions returned raw Elasticsearch responses or cached data, and each command implemented its own projection, formatting, and rendering logic.

As support for more Elasticsearch resources (indices, repositories, snapshots, etc.) was added, the same problems repeatedly appeared:

- Selecting which fields to retrieve
- Selecting which fields to display
- Converting Elasticsearch field names into human-readable labels
- Formatting common data types (sizes, dates, booleans, integers)
- Keeping machine-readable JSON output separate from human-friendly output

Rather than solving these problems separately for each command, ESKit models resources explicitly using **Resource Schemas** and **Display Schemas**.

---

### Resource Schema

Each Elasticsearch resource is described by a `Schema`.

For example:

```python
INDEX_SCHEMA = Schema([
    Field(("health",)),
    Field(("status",)),
    Field(("index",)),
    Field(("docs", "count"), type=FieldType.INTEGER),
    Field(("store", "size"), type=FieldType.SIZE),
])
```

A Resource Schema defines:

- which fields belong to the resource
- how nested fields are represented
- the semantic type of each field

The schema becomes the single source of truth for the core layer.

---

### Display Schema

Presentation is defined independently from the resource itself.

```python
INDEX_DISPLAY = DisplaySchema([
    DisplayField(("health",), label="Health"),
    DisplayField(("status",), label="Status"),
    DisplayField(("index",), label="Name"),
    DisplayField(("docs", "count"), label="Docs"),
    DisplayField(("store", "size"), label="Size"),
])
```

The Display Schema controls:

- column order
- labels
- visibility

without affecting the underlying resource definition.

This cleanly separates business data from presentation.

---

### Typed Formatting

Fields are formatted according to their semantic type rather than by individual commands.

Examples include:

- Integer
- Size
- Boolean
- DateTime
- List Preview

Instead of each command implementing its own formatting rules, formatting is shared across all resources.

---

### Normalization

Elasticsearch APIs return different response structures.

For example, repositories are returned as:

```json
{
  "repo1": {...},
  "repo2": {...}
}
```

while snapshots are grouped by repository:

```json
{
  "repo1": {
    "snapshots": [...]
  }
}
```

Before rendering, ESKit normalizes these responses into a consistent list of resource objects.

This allows every renderer to operate on the same abstraction regardless of the original Elasticsearch API.

---

### Rendering Pipeline

```
Elasticsearch API
        │
        ▼
 Normalize
        │
        ▼
 Resource Objects
        │
        ▼
 Display Schema
        │
        ▼
 Generic Renderer
        │
        ├── Human-readable table
        └── Raw JSON
```

The renderer no longer knows anything about Elasticsearch APIs or specific resource types.

---

## Benefits

This architecture significantly reduces duplication and makes new commands easier to implement.

Supporting a new resource typically consists of:

1. Define a Resource Schema.
2. Normalize the Elasticsearch response (if necessary).
3. Define a Display Schema.
4. Reuse the generic renderer.

Most new commands no longer require custom rendering logic.

---

## Design Philosophy

The guiding principle is:

> **Core owns data. Presentation owns appearance.**

The core layer understands Elasticsearch resources.

The presentation layer decides how those resources should be displayed.

This separation keeps the implementation simple while allowing the same resource definitions to be reused across multiple output formats.

---

## Evolution

This architecture was **not designed upfront**.

It emerged naturally as ESKit evolved from a collection of Elasticsearch utilities into a reusable management toolkit. As additional commands were implemented, common patterns around field selection, formatting, and rendering became apparent. Rather than continuing to duplicate these patterns, they were consolidated into a schema-based architecture.

The result is a system that is easier to extend, easier to maintain, and provides a consistent user experience across all commands.

```
                 Resource Schema
                 ┌──────────────┐
                 │ Field        │
                 │ FieldType    │
                 └──────┬───────┘
                        │
                 Resource Object
                        │
                        ▼
                Display Schema
                 ┌──────────────┐
                 │ Label        │
                 │ Order        │
                 │ Visibility   │
                 └──────┬───────┘
                        │
                        ▼
                 Generic Renderer
```

---

## Limitations
- This tool has been tested with the Elasticsearch/Kibana version of 9.2.3.


---

## Future Updates and Improvements
- Automatic snapshot compatibility validation.
- Continuous task monitoring/polling.
- Streaming logs for long-running operations.
- Shell interactive mode.

---

## Project Goals

ESKit is intended to remain:

- Lightweight
- Scriptable
- SSH-first
- Dependency-light
- Focused on operational workflows rather than full Elasticsearch administration

The goal is not to replace Kibana or official Elasticsearch tooling, but to provide a fast command-line workflow for snapshot, restore, and migration tasks.

## Roadmap

Planned or under consideration:

- Centralized Logging and Logging level feature
- Enhanced error checking and operation pre-flight checker
- Optional desktop UI for management workflows

## License

This project is licensed under the MIT License. See the LICENSE file for details.

