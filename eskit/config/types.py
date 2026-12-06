from typing import Literal, NotRequired, TypedDict


class HostConfig(TypedDict):
    name: str
    ip: str
    ssh: dict
    elastic: dict
    push_protected: bool
    data_policy: NotRequired[str]


class ReindexConfig(TypedDict):
    name: str
    mappings: dict

class AIModelOptionsConfig(TypedDict):
    context_size: int | None
    max_output_tokens: int | None

class AIModelConfig(TypedDict):
    name: str
    options: AIModelOptionsConfig

class AIConfig(TypedDict):
    models: list[AIModelConfig]

class MCPToolFilter(TypedDict, total=False):
    include: list[str]
    exclude: list[str]


class MCPConfirmationConfig(TypedDict, total=False):
    policy: Literal["strict", "trusted"]
    pre_confirmed: list[str]
    require_confirmation: list[str]


DEFAULT_MAX_RESULT_BYTES = 262144


class MCPServerConfig(MCPConfirmationConfig):
    context: str
    description: str
    url: str
    enabled: NotRequired[bool]
    transport: NotRequired[str]
    headers: NotRequired[dict[str, str]]
    max_tools: NotRequired[int]
    max_result_bytes: NotRequired[int]
    filter: NotRequired[MCPToolFilter]
    data_policy: NotRequired[str]


Config = TypedDict(
    "Config",
    {
        "hosts": list[HostConfig],
        "views": dict,
        "reindex-configs": list[ReindexConfig],
        "ai": AIConfig,
        "mcp_servers": NotRequired[dict[str, MCPServerConfig]],
    },
)

class FileStat(TypedDict):
    name: str
    mode: str
    owner: str
    group: str
    mtime_ms: int
    atime_ms: int
    ctime_ms: int
    mtime_iso: str
    atime_iso: str
    ctime_iso: str
    size: int
