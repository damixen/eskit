import json
from urllib.parse import urlsplit
from typing import TypeGuard

from eskit.data_policy import PolicyRegistry, PolicyResolutionError, PolicyResolutionReason, SourceKind, SourceRef
from eskit.error import ConfigError
from eskit.config.types import DEFAULT_MAX_RESULT_BYTES, Config, MCPServerConfig


def get_view_configs(config, views):
    views_config = config.get("views", {})
    out = []
    for name in views:
        if name not in views_config:
            raise ConfigError(f"view not found: {name}")
        out.extend(views_config[name])
    return out


def get_reindex_mapping(config, name):
    reindex_configs = config.get("reindex-configs")
    if not reindex_configs:
        return None
    for c in reindex_configs:
        if c["name"] == name:
            return c["mappings"]
    return None


def _data_policy_name(entry, location: str, registry: PolicyRegistry) -> str | None:
    if "data_policy" not in entry:
        return None
    try:
        return registry.lookup(entry["data_policy"]).name
    except PolicyResolutionError as error:
        problem = (
            "must be a nonempty string" if error.reason is PolicyResolutionReason.INVALID_POLICY
            else "must name a registered data policy"
        )
        raise ConfigError(f"{location}.data_policy {problem}.") from None


def data_policy_selections(config: Config, registry: PolicyRegistry) -> dict[SourceRef, str]:
    """Validate source identities and collect explicit selections, including disabled servers."""
    if not isinstance(config, dict):
        raise ConfigError("ESKit configuration must be a JSON object.")
    hosts = config.get("hosts", [])
    if not isinstance(hosts, list):
        raise ConfigError("hosts must be an array.")
    selections = {}
    names = set()
    for index, host in enumerate(hosts):
        path = f"hosts[{index}]"
        if not isinstance(host, dict):
            raise ConfigError(f"{path} must be an object.")
        name = host.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ConfigError(f"{path}.name must be a nonempty string.")
        if name in names:
            raise ConfigError(f"{path}.name duplicates another host.")
        names.add(name)
        if (policy := _data_policy_name(host, path, registry)) is not None:
            selections[SourceRef(SourceKind.HOST, name)] = policy

    servers = config.get("mcp_servers", {})
    if not isinstance(servers, dict):
        raise ConfigError("mcp_servers must be an object.")
    for index, (name, server) in enumerate(servers.items(), start=1):
        path = f"mcp_servers entry {index}"
        if not isinstance(name, str) or not name.strip():
            raise ConfigError("mcp_servers keys must be nonempty strings.")
        if not isinstance(server, dict):
            raise ConfigError(f"{path} must be an object.")
        if (policy := _data_policy_name(server, path, registry)) is not None:
            selections[SourceRef(SourceKind.MCP_SERVER, name)] = policy
    return selections


def load_config(path, *, policy_registry: PolicyRegistry | None = None) -> Config:
    duplicates = []

    def decode_object(pairs):
        obj = {}
        repeated = set()
        for key, value in pairs:
            if key in obj:
                repeated.add(key)
            obj[key] = value
        if repeated:
            duplicates.append((obj, repeated))
        return obj

    with open(path, "r", encoding="utf-8") as f:
        config = json.load(f, object_pairs_hook=decode_object)
    if isinstance(config, dict):
        servers = config.get("mcp_servers")
        for obj, repeated in duplicates:
            if obj is config and "mcp_servers" in repeated:
                raise ConfigError("Configuration contains duplicate mcp_servers sections.")
            if obj is servers:
                raise ConfigError("mcp_servers contains duplicate server IDs.")
    data_policy_selections(config, policy_registry if policy_registry is not None else PolicyRegistry())
    return config


def is_tool_name_list(value: object) -> TypeGuard[list[str]]:
    return isinstance(value, list) and all(
        isinstance(name, str) and bool(name.strip()) for name in value
    )


def parse_mcp_servers(
    config: Config, native_contexts: frozenset[str], *, policy_registry: PolicyRegistry | None = None,
) -> dict[str, MCPServerConfig]:
    servers = config.get("mcp_servers", {})
    if not isinstance(servers, dict):
        raise ConfigError("mcp_servers must be an object.")

    parsed: dict[str, MCPServerConfig] = {}
    contexts = set(native_contexts)
    registry = policy_registry if policy_registry is not None else PolicyRegistry()
    for index, (server_id, server) in enumerate(servers.items(), start=1):
        if not isinstance(server_id, str) or not server_id.strip():
            raise ConfigError("mcp_servers keys must be nonempty strings.")
        path = f"mcp_servers[{server_id!r}]"
        if not isinstance(server, dict):
            raise ConfigError(f"{path} must be an object.")

        for field in ("context", "description", "url"):
            value = server.get(field)
            if not isinstance(value, str) or not value.strip():
                raise ConfigError(f"{path}.{field} must be a nonempty string.")

        context = server["context"]
        if context in contexts:
            raise ConfigError(f"{path}.context duplicates a native or MCP context.")
        contexts.add(context)

        enabled = server.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ConfigError(f"{path}.enabled must be a boolean.")
        transport = server.get("transport", "streamable_http")
        if transport != "streamable_http":
            raise ConfigError(f"{path}.transport must be streamable_http.")
        headers = server.get("headers", {})
        if not isinstance(headers, dict) or any(
            not isinstance(name, str) or not isinstance(value, str)
            for name, value in headers.items()
        ):
            raise ConfigError(f"{path}.headers must map strings to strings.")

        max_tools = server.get("max_tools", 50)
        if type(max_tools) is not int or max_tools < 1:
            raise ConfigError(f"{path}.max_tools must be a positive integer.")

        max_result_bytes = server.get("max_result_bytes", DEFAULT_MAX_RESULT_BYTES)
        if type(max_result_bytes) is not int or max_result_bytes < 1:
            raise ConfigError(f"{path}.max_result_bytes must be a positive integer.")

        tool_filter = server.get("filter", {})
        if not isinstance(tool_filter, dict) or tool_filter.keys() - {"include", "exclude"}:
            raise ConfigError(f"{path}.filter must contain only include and exclude lists.")
        for field, names in tool_filter.items():
            if not is_tool_name_list(names):
                raise ConfigError(f"{path}.filter.{field} must be a list of nonempty strings.")

        policy = server.get("policy", "strict")
        if policy not in ("strict", "trusted"):
            raise ConfigError(f"{path}.policy must be strict or trusted.")

        pre_confirmed = server.get("pre_confirmed", [])
        require_confirmation = server.get("require_confirmation", [])
        if not is_tool_name_list(pre_confirmed):
            raise ConfigError(f"{path}.pre_confirmed must be a list of nonempty strings.")
        if not is_tool_name_list(require_confirmation):
            raise ConfigError(f"{path}.require_confirmation must be a list of nonempty strings.")
        if policy == "trusted" and pre_confirmed:
            raise ConfigError(f"{path}.pre_confirmed must be empty under trusted policy.")
        if policy == "strict" and require_confirmation:
            raise ConfigError(f"{path}.require_confirmation must be empty under strict policy.")

        url = server["url"]
        try:
            endpoint = urlsplit(url)
            valid_endpoint = (
                endpoint.scheme in {"http", "https"}
                and endpoint.hostname
                and (endpoint.port is None or endpoint.port > 0)
                and not any(char.isspace() or ord(char) < 32 for char in url)
            )
        except ValueError:
            valid_endpoint = False
        if not valid_endpoint:
            raise ConfigError(f"{path}.url must be a valid HTTP(S) endpoint.")

        data_policy = _data_policy_name(server, f"mcp_servers entry {index}", registry)
        parsed[server_id] = {
            "context": context,
            "description": server["description"],
            "url": url,
            "enabled": enabled,
            "transport": transport,
            "headers": headers.copy(),
            "max_tools": max_tools,
            "max_result_bytes": max_result_bytes,
            "policy": policy,
            "pre_confirmed": pre_confirmed.copy(),
            "require_confirmation": require_confirmation.copy(),
            "filter": {field: names.copy() for field, names in tool_filter.items()},
        }

        if data_policy is not None:
            parsed[server_id]["data_policy"] = data_policy
    return parsed


def get_host_config(config, host_name):
    for h in config.get("hosts", []):
        if h["name"] == host_name:
            return h
    raise SystemExit(f"Host not found: {host_name}")


def is_push_protected(config, host_name):
    host_config = get_host_config(config, host_name)
    return "push-protected" in host_config and host_config["push-protected"]


def project_security_context(
    config: dict,
    host_name: str | None = None,
) -> dict:
    context = {
        "user": {
            "push": config.get("user", {}).get("push", False),
        }
    }

    if host_name is not None:
        host = next(
            (host for host in config.get("hosts", []) if host.get("name") == host_name),
            None,
        )

        if host is not None:
            context["host"] = {
                "name": host.get("name"),
                "push-protected": host.get("push-protected", False),
            }

    return context
