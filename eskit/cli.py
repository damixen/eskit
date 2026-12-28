#!/usr/bin/env python3
import argparse
import json
import logging
import shutil
import time
import sys
from typing import Any
from pathlib import Path
from venv import logger
from dataclasses import dataclass
from contextlib import suppress
from copy import deepcopy
from functools import partial
from eskit.core.host import get_current_host_name
from eskit.version import __version__, get_git_info
from eskit.log import configure_logging
from eskit.exit_code import ExitCode
from eskit.result import ResultCode, Result, result_to_ai_response
from eskit.resource_type import ResourceType
from eskit.utils.paths import CACHE_ROOT, ensure_root, root_dir, DEMO_DIR
from eskit.version import __cache_format_version__
from eskit.utils.config import data_policy_selections, load_config, parse_mcp_servers
from eskit.config.types import Config
from eskit.error import ConfigError, ESKitError, ConfigNotFoundError, CurrentHostNotFoundError
from eskit.cache.store import check_cache_version
from eskit.command.builder import describe_parser, set_cli_only
from eskit.utils.input import confirm_delete
from eskit.data_policy import DisclosureDestination, PolicyRegistry, SourceKind, SourceRef, mcp_header_names
from eskit.events.bus import EventBus
from eskit.events.disclosure import EventDisclosure, INDEPENDENT_SOURCES
from eskit.events.ai_cli_listener import AICLIListener
from eskit.events.generated import EventEmitter
from eskit.ai.response import ToolCall
from eskit.events.ai_tracer import AITracer
from eskit.events.registry import EventRegistry
from eskit.ai.options import AgentOptions
from eskit.projection import (
    project,
    build_field_list,
    normalize_projection,
    ProjectionStats,
)

DEFAULT_CONFIG = ".eskit/config.json"
CACHE_ROOT = Path(".eskit")
CURRENT_HOST = ".current_host"

logger = logging.getLogger("eskit")


@dataclass(slots=True)
class RenderOptions:
    output_format: str
    fields: str | None
    views: list[dict] | None
    flat: bool
    view_config: Any


@dataclass
class CommandContext:
    config: Config
    host: str | None
    render: RenderOptions
    command: str
    dry_run: bool | None
    force: bool | None
    confirmed: bool | None


def print_dry_run():
    print("\n*Dry Run*\n")


def print_preview():
    print("\n*Preview*\n")


def print_host(host):
    print(f"\n=== ESKit HOST: {host} ===\n")


def get_current_host():
    with open(CACHE_ROOT / CURRENT_HOST, "r", encoding="utf-8") as f:
        for line in f:
            return line


def check_host_name(host):
    if host is None:
        # TODO: add HostNotFoundError error class
        raise SystemExit(
            "Host not found. Please specify the host or set the host by the host set command."
        )
    return


def _validate_session_host(config: Config, host: str) -> None:
    if not any(entry["name"] == host for entry in config.get("hosts", [])):
        raise ConfigError("The requested host is not configured for this AI session.")


def load_command_context(args, skip_get_current_host=False, *, policy_registry=None) -> CommandContext:

    config: Config = {
        "hosts": [],
        "views": {},
        "reindex-configs": [],
        "ai": dict,
    }
    session_config = getattr(args, "_ai_session_config", None)
    config_path = getattr(args, "config", None)

    if session_config is not None:
        config = session_config
    elif config_path:
        try:
            config = load_config(config_path, policy_registry=policy_registry)
        except FileNotFoundError as e:
            raise ConfigNotFoundError(args.config) from e

    host = getattr(args, "host", "")
    if not skip_get_current_host:
        if not host:
            try:
                host = get_current_host()
            except FileNotFoundError as e:
                raise CurrentHostNotFoundError(str(CACHE_ROOT / CURRENT_HOST)) from e
        if session_config is not None:
            _validate_session_host(config, host)

    output_format = "table"
    projection_supported = False
    if getattr(args, "json", False):
        output_format = "json"
        projection_supported = True

    fields = getattr(args, "fields", None)
    views = getattr(args, "view", None)
    flat = getattr(args, "flat", False)

    if not projection_supported and (fields or views or flat):
        fields = None
        views = None
        flat = False
        logger.warning(
            "Warning: --fields and --view are only supported with --json and have been ignored."
        )

    dry_run = getattr(args, "dry_run", None)
    force = getattr(args, "force", None)
    confirmed = getattr(args, "confirmed", None)

    context = CommandContext(
        config=config,
        host=host,
        render=RenderOptions(
            output_format=output_format,
            fields=fields,
            views=views,
            flat=flat,
            view_config=config.get("views"),
        ),
        command=args.function.__name__,
        dry_run=dry_run,
        force=force,
        confirmed=confirmed,
    )

    return context


def cmd_show_host(args):
    from eskit.core.host import get_host

    try:
        context = load_command_context(args)
    except ESKitError as e:
        logger.error("%s", e)
        return Result.fail(ResultCode.INTERNAL_ERROR, "Failed to load context.")

    result = get_host(context.host, context.config)
    result.command_context = context

    if result.code == ResultCode.SUCCESS:
        return result

    if result.code == ResultCode.NOT_FOUND:

        resouce = "host"
        name = context.host
        target = result.get_resource_target()

        if target:
            resouce = target.resource
            name = target.name

        logger.error(
            "Resource:%s Name:%s not found.",
            resouce,
            name,
        )

    elif result.code == ResultCode.INVALID_ARGUMENT:
        argument = result.get_argument()
        if argument:
            logger.error(
                "Invalid argument name:%s valiue:%s", argument.name, argument.value
            )
        else:
            logger.error("Invalid argument.")

    else:
        logger.error("Failed to get host:%s", result.message)

    return result


def cmd_set_host(args):
    from eskit.core.host import set_current_host_name

    try:
        context = load_command_context(args)
    except ESKitError as e:
        logger.error("%s", e)
        return Result.fail(ResultCode.INTERNAL_ERROR, "Failed to load context.")

    host = args.host
    result = set_current_host_name(host)
    result.command_context = context

    if result.success:
        return result

    logger.error("Failed to set host:%s", result.message)
    return result


def cmd_get_host(args):

    try:
        context = load_command_context(args, skip_get_current_host=True)
    except ESKitError as e:
        logger.error("%s", e)
        return Result.fail(ResultCode.INTERNAL_ERROR, "Failed to load context.")

    result = get_current_host_name()
    result.command_context = context

    if result.success:
        return result

    logger.error("No current host set.")
    return result


def cmd_list_jobs(args):
    from eskit.core.job import get_list

    try:
        context = load_command_context(args)
    except ESKitError as e:
        logger.error("%s", e)
        return Result.fail(ResultCode.INTERNAL_ERROR, "Failed to load context.")

    result = get_list(context.host, args.local)
    result.command_context = context

    if result.success:
        # print(json.dumps(result.value, indent=2))
        return result

    logger.error("Failed to list jobs.")
    return result


def cmd_read_job(args):

    from eskit.core.job import get

    try:
        context = load_command_context(args)
    except ESKitError as e:
        logger.error("%s", e)
        return Result.fail(ResultCode.INTERNAL_ERROR, "Failed to load context.")

    result = get(context.host, args.job_search_id)
    result.command_context = context

    if result.success:
        return result

    if result.code == ResultCode.NOT_FOUND:
        name = args.job_search_id

        logger.error("Job: %s not found.", name)
    else:
        logger.error("Failed to list jobs.")

    return result


def cmd_status(args):

    from eskit.core.status import get_status

    try:
        context = load_command_context(args)
    except ESKitError as e:
        logger.error("%s", e)
        return Result.fail(ResultCode.INTERNAL_ERROR, "Failed to load context.")

    result = get_status(context.host, context.config)
    result.command_context = context

    return result


def cmd_pull(args):
    from eskit.core.metadata import pull_metadata

    try:
        context = load_command_context(args)
    except ESKitError as e:
        logger.error("%s", e)
        return Result.fail(ResultCode.INTERNAL_ERROR, "Failed to load context.")

    result = pull_metadata(context.config, context.host, args.kind)
    result.command_context = context

    if result.success:
        return result

    logger.error("Failed to pull metadata for the current host.")
    return result


def cmd_cat2(args):
    from eskit.core.metadata import get_metadata

    try:
        context = load_command_context(args)
    except ESKitError as e:
        logger.error("%s", e)
        return Result.fail(ResultCode.INTERNAL_ERROR, "Failed to load context.")

    if not check_cache_version(context.host):
        logger.warning(
            "Cache format version doesn't match. Please pull the cache again."
        )

    result = get_metadata(context.host, args.kind)
    result.command_context = context

    mapping = {
        "repo": "cat_repository",
        "snap": "cat_snapshot",
        "index": "cat_index",
        "ilm": "cat_ilm",
    }
    cmd = mapping[args.kind]
    result.command_context.command = cmd

    if result.success:
        return result

    resource = ResourceType.CACHE
    name = context.host

    logger.error(
        "Failed to get resource:%s for host:%s.",
        resource,
        name,
    )

    return result


def cmd_repo_show2(args):

    name = args.name

    from eskit.core.repo import get

    try:
        context = load_command_context(args)
    except ESKitError as e:
        logger.error("%s", e)
        return Result.fail(ResultCode.INTERNAL_ERROR, "Failed to load context.")

    result = get(context.host, name)
    result.command_context = context

    if result.success:
        cmd = "show_repository"

        result_context = result.context
        if result_context and result_context["resource_type"] == ResourceType.SNAPSHOT:
            cmd = "show_snapshot"

        result.command_context.command = cmd
        return result

    logger.error("Repository:%s not found.", name)
    return result


def cmd_snap_show(args):

    name = args.name
    repo, sep, snap = name.partition("/")

    if not (repo and snap):
        logger.error("Snapshot name needs to be in format of <repository>/<snapshot>.")
        return Result.fail(
            ResultCode.INVALID_ARGUMENT,
            "Snapshot name needs to be in format of <repository>/<snapshot>.",
        )

    return cmd_repo_show2(args)


def cmd_delete_repo(args):

    name = args.name
    dry_run = args.dry_run
    force = args.force

    from eskit.core.repo import delete, repository_exists

    try:
        context = load_command_context(args)
    except ESKitError as e:
        logger.error("%s", e)
        return Result.fail(ResultCode.INTERNAL_ERROR, "Failed to load context.")

    result = repository_exists(context.host, name)
    if result.code != ResultCode.SUCCESS:
        return result

    confirmed = False
    if not args.force and not args.dry_run:
        confirmed = confirm_delete("repository", name)
        context.confirmed = confirmed
        if not confirmed:
            return Result.fail(ResultCode.CANCELED, "Cannot confirm the action.")

    result = delete(context.config, context.host, name, dry_run, force)
    result.command_context = context

    if result.success:
        return result

    if result.code == ResultCode.NOT_FOUND:
        logger.error("Repository:%s not found.", name)
    else:
        logger.error("Failed to delete repository:%s.", name)
    return result


def cmd_create_repo(args):

    name = args.name
    dry_run = args.dry_run
    repo_type = args.type
    location = args.location

    from eskit.core.repo import create

    try:
        context = load_command_context(args)
    except ESKitError as e:
        logger.error("%s", e)
        return Result.fail(ResultCode.INTERNAL_ERROR, "Failed to load context.")

    result = create(context.config, context.host, name, repo_type, location, dry_run)
    result.command_context = context

    if result.success:
        return result

    if result.code == ResultCode.ALREADY_EXISTS:
        logger.error("Repository:%s already exists.", name)
    else:
        logger.error("Failed to create repository:%s", name)
    return result


def cmd_reindex_mapping(args):
    try:
        context = load_command_context(args)
    except ESKitError as e:
        logger.error("%s", e)
        return Result.fail(ResultCode.INTERNAL_ERROR, "Failed to load context.")

    result = Result.ok(context.config["reindex-configs"])
    result.command_context = context

    return result


def cmd_create_snapshot(args):

    from eskit.core.snap import create

    try:
        context = load_command_context(args)
    except ESKitError as e:
        logger.error("%s", e)
        return Result.fail(ResultCode.INTERNAL_ERROR, "Failed to load context.")

    name = args.name
    result = create(
        context.config,
        context.host,
        name,
        args.index,
        args.include_global_state,
        args.ignore_unavailable,
        args.dry_run,
        args.wait,
    )
    result.command_context = context

    if result.success:
        return result

    if result.code == ResultCode.INVALID_ARGUMENT:
        argument = result.get_argument()
        if argument:
            logger.error(
                "Invalid argument name:%s value:%s", argument.name, argument.value
            )
            logger.error(
                "Please make sure the snapshot name include repository name. <repository>/<name>."
            )
        else:
            logger.error("Invalid argument.")
    elif result.code == ResultCode.ALREADY_EXISTS:
        logger.error("Snapshot:%s already exists.", name)

    return result


def cmd_delete_snapshot(args):

    from eskit.core.snap import delete, snapshot_exists

    try:
        context = load_command_context(args)
    except ESKitError as e:
        logger.error("%s", e)
        return Result.fail(ResultCode.INTERNAL_ERROR, "Failed to load context.")

    name = args.name

    result = snapshot_exists(context.host, name)
    if result.code != ResultCode.SUCCESS:
        return result

    confirmed = False
    if not args.force and not args.dry_run:
        confirmed = confirm_delete("snapshot", name)
        context.confirmed = confirmed
        if not confirmed:
            return Result.fail(ResultCode.CANCELED, "Cannot confirm the action.")

    result = delete(context.config, context.host, name, args.dry_run, args.force)
    result.command_context = context

    if result.success:
        return result

    if result.code == ResultCode.NOT_FOUND:
        logger.error("Snapshot:%s not found.", name)
    else:
        logger.error("Failed to delete snapshot.")

    logger.error(
        "Please make sure the snapshot name include repository name. <repository>/<name>."
    )
    return result


def cmd_restore_snapshot(args):

    from eskit.core.snap import restore

    try:
        context = load_command_context(args)
    except ESKitError as e:
        logger.error("%s", e)
        return Result.fail(ResultCode.INTERNAL_ERROR, "Failed to load context.")

    name = args.name

    result = restore(
        context.config,
        context.host,
        name,
        args.index,
        args.dry_run,
        args.ilm,
        args.remove_ilm,
        args.wait,
    )
    result.command_context = context

    if result.success:
        return result

    logger.error("Failed to restore snapshot:%s", name)
    return result


def cmd_restore_status(args):

    from eskit.core.index import status

    try:
        context = load_command_context(args)
    except ESKitError as e:
        logger.error("%s", e)
        return Result.fail(ResultCode.INTERNAL_ERROR, "Failed to load context.")

    index = args.index
    result = status(context.config, context.host, index)
    result.command_context = context

    if result.success:
        return result
    else:
        logger.error("Failed to get restore status for index:%s", index)

    return result


def cmd_delete_index(args):

    from eskit.core.index import delete, index_exists

    try:
        context = load_command_context(args)
    except ESKitError as e:
        logger.error("%s", e)
        return Result.fail(ResultCode.INTERNAL_ERROR, "Failed to load context.")

    index = args.index

    result = index_exists(context.host, index)
    if not result.success:
        return Result.fail(ResultCode.NOT_FOUND, "Resource not found.")

    confirmed = False
    if not args.force and not args.dry_run:
        confirmed = confirm_delete("index", args.index)
        context.confirmed = confirmed
        if not confirmed:
            return Result.fail(ResultCode.CANCELED, "Cannot confirm the action.")

    result = delete(context.config, context.host, args.index, args.dry_run, args.force)
    result.command_context = context

    if result.success:
        return result

    if result.code == ResultCode.NOT_FOUND:
        logger.error("Index:%s not found.", index)
    else:
        logger.error("Failed to delete index:%s", index)

    return result


def cmd_create_index(args):

    from eskit.core.index import create

    try:
        context = load_command_context(args)
    except ESKitError as e:
        logger.error("%s", e)
        return Result.fail(ResultCode.INTERNAL_ERROR, "Failed to load context.")

    index = args.index

    result = create(
        context.config, context.host, args.index, args.mapping, args.dry_run
    )
    result.command_context = context

    if result.success:
        return result

    if result.code == ResultCode.ALREADY_EXISTS:
        logger.error("Index:%s already exists.", index)

    return result


def cmd_show_index(args):

    index = args.index

    from eskit.core.index import get

    try:
        context = load_command_context(args)
    except ESKitError as e:
        logger.error("%s", e)
        return Result.fail(ResultCode.INTERNAL_ERROR, "Failed to load context.")

    result = get(context.config, context.host, index)
    result.command_context = context

    if result.success:
        return result

    if result.code == ResultCode.NOT_FOUND:
        logger.error("Index:%s not found.", index)

    logger.error("Failed to get index:%s.", index)
    return result


def cmd_reindex(args):

    from eskit.core.index import reindex

    try:
        context = load_command_context(args)
    except ESKitError as e:
        logger.error("%s", e)
        return Result.fail(ResultCode.INTERNAL_ERROR, "Failed to load context.")

    src_index = args.src
    dst_index = args.dst
    result = reindex(
        context.config,
        context.host,
        src_index,
        dst_index,
        args.mapping,
        args.dry_run,
    )
    result.command_context = context

    if result.success:
        logger.info("Reindex started successfully.")
        return result

    if result.code == ResultCode.ALREADY_EXISTS:
        logger.error("Index:%s already exists.", dst_index)
        if args.mapping:
            logger.error("Mapping cannot be changed on existing index.")
    else:
        logger.error("Failed to create job.")
        if result.value:
            print(json.dumps(result.value, indent=2))

    return result


def cmd_get_task(args):
    from eskit.core.task import get

    try:
        context = load_command_context(args)
    except ESKitError as e:
        logger.error("%s", e)
        return Result.fail(ResultCode.INTERNAL_ERROR, "Failed to load context.")

    task_id = args.task_id
    result = get(context.config, context.host, task_id)
    result.command_context = context

    if result.success:
        return result
    else:
        logger.error("Task:%s not found.", task_id)
        return result


def _init(args, is_demo):

    try:
        context = load_command_context(args, skip_get_current_host=True)
    except ESKitError as e:
        logger.error("%s", e)
        return Result.fail(ResultCode.INTERNAL_ERROR, "Failed to load context.")

    if CACHE_ROOT.exists():
        return Result.fail(
            ResultCode.ALREADY_EXISTS,
            "The cache folder already exists.",
            context={"resource": ResourceType.CACHE, "name": ".eskit"},
        )

    ensure_root()

    # write config for startup
    config = {"hosts": []}
    config_path = root_dir() / "config.json"
    with open(config_path, "w", encoding="utf-8") as f:
        json.dump(config, f, indent=2)

    # print(".eskit and .eskit/config.json created.")

    if is_demo:
        shutil.copytree(
            f"{DEMO_DIR}/{__cache_format_version__}", root_dir(), dirs_exist_ok=True
        )
        # print(f"demo/{__cache_format_version__} copied to .eskit folder.")

    result = Result.ok(
        value={"resource": ResourceType.CACHE, "name": config_path, "demo": is_demo},
        command_context=context,
    )

    return result


def cmd_init(args):

    result = _init(args, args.demo)
    if result.success:
        return result

    if result.code == ResultCode.ALREADY_EXISTS:
        logger.error(".eskit folder already exists.")
        if args.demo:
            logger.error("If you want to reset demo, please remove the folder first.")
    else:
        logger.error("Failed to initialize ESKit.")
    return result


def cmd_list_archives(args):

    from eskit.core.archive import get_list

    try:
        context = load_command_context(args)
    except ESKitError as e:
        logger.error("%s", e)
        return Result.fail(ResultCode.INTERNAL_ERROR, "Failed to load context.")

    result = get_list(context.host)
    result.command_context = context

    if result.success:
        return result

    logger.error("Failed to get archive list.")
    return result


def cmd_pull_archive(args):
    from eskit.core.archive import pull

    try:
        context = load_command_context(args)
    except ESKitError as e:
        logger.error("%s", e)
        return Result.fail(ResultCode.INTERNAL_ERROR, "Failed to load context.")

    dry_run = args.dry_run
    preview = args.preview
    name = args.name
    contents = args.contents

    result = pull(
        context.config,
        context.host,
        name,
        contents,
        dry_run,
        False,
        False,
        preview,
    )
    result.command_context = context

    if result.success:
        return result

    if result.code == ResultCode.NOT_FOUND:
        logger.error("Archive:%s not found.", name)
    else:
        logger.error("Failed to pull archive:%s", result.message)

    return result


def cmd_sync_archive(args):
    from eskit.core.archive import pull

    try:
        context = load_command_context(args)
    except ESKitError as e:
        logger.error("%s", e)
        return Result.fail(ResultCode.INTERNAL_ERROR, "Failed to load context.")

    host_name = context.host
    dry_run = args.dry_run
    preview = args.preview
    name = args.name
    contents = args.contents

    result = pull(
        context.config,
        host_name,
        name,
        contents,
        dry_run,
        False,
        True,
        preview,
    )
    result.command_context = context

    if result.success:
        return result

    if result.code == ResultCode.NOT_FOUND:
        logger.error("Archive:%s not found.", name)
    else:
        logger.error("Failed to sync archive:%s", result.message)

    return result


def cmd_push_archive(args):
    from eskit.core.archive import push

    try:
        context = load_command_context(args)
    except ESKitError as e:
        logger.error("%s", e)
        return Result.fail(ResultCode.INTERNAL_ERROR, "Failed to load context.")

    result = push(
        context.config,
        context.host,
        args.name,
        args.dst,
        args.contents,
        args.dry_run,
        args.preview,
    )
    result.command_context = context

    name = args.name
    if result.success:
        return result

    if result.code == ResultCode.NOT_FOUND:
        logger.error("Archive:%s not found.", name)
    else:
        logger.error("Failed to push archive:%s", result.message)

    return result


def cmd_show_archive(args):
    from eskit.core.archive import get

    try:
        context = load_command_context(args)
    except ESKitError as e:
        logger.error("%s", e)
        return Result.fail(ResultCode.INTERNAL_ERROR, "Failed to load context.")

    archive_name = args.name
    result = get(context.host, archive_name)
    result.command_context = context

    if result.success:
        return result

    if result.code == ResultCode.NOT_FOUND:
        logger.error("Archive %s not found.", archive_name)
    else:
        logger.error("Failed to get archive:%s", result.message)
    return result


def cmd_show_ilm(args):
    from eskit.core.ilm import get

    try:
        context = load_command_context(args)
    except ESKitError as e:
        logger.error("%s", e)
        return Result.fail(ResultCode.INTERNAL_ERROR, "Failed to load context.")

    ilm_name = args.name
    result = get(context.host, ilm_name)
    result.command_context = context

    if result.success:
        return result

    if result.code == ResultCode.NOT_FOUND:
        result_ctx = result.context
        if result_ctx:
            resource_type = result_ctx["resource_type"]
            if resource_type == ResourceType.CACHE:
                logger.error("ILM cache not found. Please pull.")
        logger.error("ILM %s not found.", ilm_name)
    else:
        logger.error("Failed to get archive:%s", result.message)

    return result


def resolve_projection_key(tool_call: ToolCall) -> str:
    if tool_call.name == "cat":
        return f"cat-{tool_call.arguments['kind']}"

    return tool_call.name.replace("_", "-")


from dataclasses import replace


def project_tool_result(
    tool_call: ToolCall,
    result: Result,
    options: AgentOptions,
    events: EventEmitter,
    *,
    sources: tuple[SourceRef, ...] = (),
    disclosure: EventDisclosure | None = None,
) -> Result:

    key = resolve_projection_key(tool_call)
    fields = options["tool_call_projections"].get(key)

    if fields is None:
        return result

    projection_stats = ProjectionStats()
    projected_result = replace(
        result,
        value=project(result.value, fields, projection_stats=projection_stats),
        projected=True,
    )
    if disclosure is None or disclosure.allows_legacy_transcript(sources):
        print("projection_stats:", projection_stats)
    events.tool_result_projected(
        tool_call.name,
        key,
        fields,
        projected_result.value,
        projection_stats.to_dict(),
        **({"sources": sources} if sources else {}),
    )

    return projected_result


_CONTEXT_ACTIVATION_REASONS = frozenset({
    "activation_unavailable", "attempt_limit", "authentication_rejected", "connect_timeout", "connection_unavailable",
    "disabled_context", "discovery_failed", "duplicate_remote_tool", "duplicate_tool",
    "http_rejected", "initialization_failed", "invalid_bindings", "invalid_tool_name",
    "invalid_tool_schema", "listing_timeout", "mcp_error", "missing_credential",
    "overview_collision", "page_limit", "repeated_cursor", "reserved_namespace",
    "runtime_start_failed", "service_unavailable", "stale_registration", "tls_error",
    "unknown_context", "wrong_context_type",
})


def _context_activation_reason(outcome):
    if outcome.reason in _CONTEXT_ACTIVATION_REASONS:
        return outcome.reason
    return "activation_failed"


def _context_activation_summary(outcomes):
    from eskit.ai.context import ActivationStatus

    summary = {"loaded_contexts": [], "already_active_contexts": []}
    categories = {
        ActivationStatus.LOADED: "loaded_contexts",
        ActivationStatus.ALREADY_ACTIVE: "already_active_contexts",
        ActivationStatus.UNKNOWN: "unknown_contexts",
        ActivationStatus.UNAVAILABLE: "unavailable_contexts",
        ActivationStatus.FAILED: "failed_contexts",
        ActivationStatus.BLOCKED: "blocked_contexts",
    }
    failures = 0
    for context, outcome in outcomes:
        value = context
        if outcome.status not in {ActivationStatus.LOADED, ActivationStatus.ALREADY_ACTIVE}:
            failures += 1
            value = {"context": context, "reason": _context_activation_reason(outcome)}
            if outcome.attempts_remaining is not None:
                value["attempts_remaining"] = outcome.attempts_remaining
        summary.setdefault(categories[outcome.status], []).append(value)
    summary["status"] = (
        "success" if not failures else
        "partial_success" if failures < len(outcomes) else
        "failure"
    )
    return summary


def _reject_ai_tool(tool_call, events, message):
    events.tool_call(tool_call.name, {})
    response = result_to_ai_response(Result.fail(ResultCode.INVALID_ARGUMENT, message))
    events.tool_result(tool_call.name, response)
    return response


def _has_ai_configuration_override(arguments):
    return any(
        name == "config" or name.startswith("-c")
        or (name.startswith("--c") and "--config".startswith(name.partition("=")[0]))
        for name in arguments
    )


def execute_command(
    tool_call: ToolCall, tools, events: EventEmitter, context_builder, options: AgentOptions,
    *, disclosure: EventDisclosure | None = None, session_config: Config | None = None,
    canonical_executor=None,
):
    """Dispatch a provider response only through the tools offered for that turn."""
    if tool_call is None:
        return None
    if tool_call.name == "mcp":
        return _reject_ai_tool(tool_call, events, "The standalone MCP command is unavailable to the provider.")
    if canonical_executor is None and _has_ai_configuration_override(tool_call.arguments):
        return _reject_ai_tool(tool_call, events, "Configuration is controlled by the AI session.")
    if not any(tool.name == tool_call.name for tool in tools):
        return _reject_ai_tool(tool_call, events, "Tool was not offered for this turn.")
    if canonical_executor is not None:
        snapshot = context_builder.get_context()
        if not any(tool.name == tool_call.name for tool in snapshot.provider_tools):
            return _reject_ai_tool(tool_call, events, "Tool is unavailable to the provider.")
        response = canonical_executor(tool_call, events, context_builder, options)
        binding = snapshot.bindings.get(tool_call.name)
        if binding is not None:
            outcome = json.loads(response)
            value = outcome["value"]
            source = value.get("source")
            if source == {"type": "mcp", "server_id": binding.server_id, "tool_name": binding.remote_tool_name}:
                events.tool_result(
                    tool_call.name,
                    {"code": outcome["code"], "message": outcome["message"],
                     "execution_status": value["execution_status"], "admission_status": value["admission_status"]},
                    sources=(SourceRef(SourceKind.MCP_SERVER, binding.server_id),),
                )
        return response
    return _execute_local_ai_tool(
        tool_call, tools, events, context_builder, options, disclosure=disclosure, session_config=session_config,
    )


def execute_canonical_tool(
    tool_call: ToolCall, events: EventEmitter, context_builder, options: AgentOptions,
    *, disclosure: EventDisclosure | None = None, session_config: Config | None = None,
    mcp_servers=None, mcp_manager=None, policy_registry=None, policy_selections=None,
    model_sources: tuple[SourceRef, ...] = (),
):
    """Execute an internal canonical call against the latest session snapshot."""
    from eskit.ai.context import MCP_TOOL_PREFIX

    snapshot = context_builder.get_context()
    name = tool_call.name
    binding = snapshot.bindings.get(name)
    tools = snapshot.tools
    registered = any(tool.name == name for tool in tools)
    if binding is not None or name.startswith(MCP_TOOL_PREFIX):
        if not registered:
            return _reject_canonical_mcp("unregistered_tool")
        if binding is None:
            return _reject_canonical_mcp("invalid_binding")
        return _execute_canonical_mcp(
            tool_call, snapshot, binding, events, mcp_servers or {}, mcp_manager,
            disclosure=disclosure, policy_registry=policy_registry, policy_selections=policy_selections,
        )
    if not registered:
        return _reject_ai_tool(tool_call, events, "Tool is not registered.")
    return _execute_local_ai_tool(
        tool_call, tools, events, context_builder, options, disclosure=disclosure, session_config=session_config,
        model_sources=model_sources,
    )


def _reject_canonical_mcp(reason):
    from eskit.ai.mcp_ai_response import mcp_execution_to_ai_response
    from eskit.ai.mcp_execution import MCPExecutionResult, MCPExecutionStatus

    return mcp_execution_to_ai_response(
        MCPExecutionResult(MCPExecutionStatus.REJECTED, reason=reason, failure_stage="input"),
    )


def _execute_canonical_mcp(
    tool_call, snapshot, binding, events, servers, manager, *, disclosure, policy_registry, policy_selections,
):
    from eskit.ai.mcp_ai_response import admit_mcp_ai_result, mcp_execution_to_ai_response
    from eskit.ai.mcp_confirmation import confirm_mcp_invocation
    from eskit.ai.mcp_invocation import process_mcp_source_result
    from eskit.ai.mcp_execution import MCPExecutionResult, MCPExecutionStatus, execute_mcp_tool
    from eskit.tool_lifecycle import ToolLifecycle, elapsed_ms

    definition = snapshot.mcp_definition(tool_call.name)
    if definition is None or definition.name != binding.remote_tool_name or binding.registration is None:
        return _reject_canonical_mcp("invalid_binding")
    server = servers.get(binding.server_id)
    entry = snapshot.external_overview.get(binding.server_id, {})
    if (
        server is None or server.get("enabled", True) is not True
        or entry.get("metadata", {}).get("context") != server.get("context")
        or server.get("context") not in snapshot.active_contexts
    ):
        return _reject_canonical_mcp("ineligible_server")
    if manager is None:
        return mcp_execution_to_ai_response(MCPExecutionResult(
            MCPExecutionStatus.INVOCATION_FAILED, server_id=binding.server_id,
            remote_tool_name=binding.remote_tool_name, reason="client_unavailable", failure_stage="authorization",
        ))

    lifecycle = ToolLifecycle(
        implementation="mcp", source=SourceRef(SourceKind.MCP_SERVER, binding.server_id),
        tool_name=binding.remote_tool_name,
    )
    identity = dict(
        call_id=lifecycle.call_id, implementation=lifecycle.implementation, server_id=lifecycle.server_id,
        tool_name=lifecycle.tool_name, sources=lifecycle.sources,
    )
    events.tool_call_started(**identity)
    result = execute_mcp_tool(
        snapshot, servers, manager, tool_call.name, tool_call.arguments,
        confirm=lambda request: confirm_mcp_invocation(request, output=sys.stderr),
        lifecycle=lifecycle, events=events, disclosure_registry=policy_registry,
        disclosure_selections=policy_selections, preview_disclosure=disclosure,
    )
    processing = process_mcp_source_result(
        result, snapshot, servers, tool_call.name, lifecycle=lifecycle, events=events, deduplicate_text=False,
    )
    if processing is not None:
        processing = admit_mcp_ai_result(
            processing, result, server, lifecycle=lifecycle, events=events,
            selections=policy_selections, disclosure=disclosure,
        )
    response = mcp_execution_to_ai_response(result, processing)
    exit_class = {
        MCPExecutionStatus.SUCCESS: "success",
        MCPExecutionStatus.CANCELED: "canceled",
    }.get(result.status, "failure")
    events.tool_call_completed(
        **identity, exit_class=exit_class, execution_status=result.status.value,
        processing_status=processing.status.value if processing is not None else None,
        processing_reason=processing.reason if processing is not None else None,
        cleanup_reason=result.cleanup_reason, duration_ms=elapsed_ms(lifecycle.started),
    )
    return response


def _execute_local_ai_tool(
    tool_call: ToolCall,
    tools,
    events: EventEmitter,
    context_builder,
    options: AgentOptions,
    *,
    disclosure: EventDisclosure | None = None,
    session_config: Config | None = None,
    model_sources: tuple[SourceRef, ...] = (),
):

    if tool_call:
        if _has_ai_configuration_override(tool_call.arguments):
            return _reject_ai_tool(tool_call, events, "Configuration is controlled by the AI session.")

        if tool_call.name in {"wait_tool", "add_context"}:
            events.tool_call(tool_call.name, tool_call.arguments)
        ai_ret = None
        sources = ()
        if tool_call.name == "ask_user":
            # Input owns the prompt. Observers can fail independently of the interaction.
            with suppress(Exception):
                events.tool_call(tool_call.name, tool_call.arguments)
            question = tool_call.arguments.get("question")
            from eskit.render.mcp import terminal_text
            from eskit.sensitive_data import MARKER

            if isinstance(question, str):
                with suppress(Exception):
                    events.user_input_requested(question, sources=model_sources)
                if disclosure is not None:
                    view = disclosure.disclose_payload(
                        {"message": question}, model_sources, DisclosureDestination.CLI_TRANSCRIPT,
                    )
                    question = (view.data or {}).get("message")
            if not isinstance(question, str) or question.strip() in {"", MARKER}:
                message = "The question could not be displayed. No input was collected."
                with suppress(Exception):
                    events.tool_result(
                        tool_call.name, {"code": "OPERATION_BLOCKED", "message": message},
                        sources=INDEPENDENT_SOURCES,
                    )
                return result_to_ai_response(Result.fail(ResultCode.OPERATION_BLOCKED, message))
            ai_ret = input(terminal_text(question, multiline=True) + "\n> ")
            with suppress(Exception):
                events.user_input_received(ai_ret)
            with suppress(Exception):
                events.tool_result(tool_call.name, ai_ret)
            return ai_ret
        elif tool_call.name == "wait_tool":
            duration = tool_call.arguments["duration"]
            events.function_call_started("wait", "core", tool_call.arguments)
            if duration:
                time.sleep(duration)
            else:
                time.sleep(10)
            sources = INDEPENDENT_SOURCES
            events.function_call_completed("wait", "core", "waited", sources=sources)
            ret = {"success": True, "code": "SUCCESS", "message": "", "value": "waited"}
            ai_ret = "waited"
        elif tool_call.name == "add_context":
            outcomes = [
                (context, context_builder.add_context(context, model_requested=True))
                for context in sorted(set(tool_call.arguments["contexts"]))
            ]
            ai_ret = json.dumps(_context_activation_summary(outcomes))
        else:
            from eskit.ai.tool import to_argparse

            try:
                parser = build_parser(ai_dispatch=True)
                command_ir = describe_parser(parser)
                args = to_argparse(tool_call, command_ir["commands"], tools)

                if session_config is None:
                    raise ValueError("Native AI dispatch requires an initialized session configuration.")
                parsed_args = parser.parse_args(args)
                if getattr(parsed_args, "command", None) == "mcp":
                    raise ValueError("MCP CLI commands are unavailable to AI dispatch.")
                host = getattr(parsed_args, "host", None)
                if host is not None:
                    _validate_session_host(session_config, host)
                parsed_args._ai_session_config = deepcopy(session_config)
            except (ConfigError, ValueError) as error:
                parsed_args = None
                eskit_ret = Result.fail(ResultCode.INVALID_ARGUMENT, str(error))

            arguments = tool_call.arguments if parsed_args is not None else {}
            events.tool_call(tool_call.name, arguments)
            events.function_call_started(tool_call.name, "eskit", arguments)
            if parsed_args is not None:
                try:
                    eskit_ret = parsed_args.function(parsed_args)
                    # These handlers read only the host in the context they used.
                    if (
                        parsed_args.function in (cmd_cat2, cmd_show_index, cmd_repo_show2)
                        and eskit_ret.command_context
                        and eskit_ret.command_context.host
                    ):
                        sources = (SourceRef(SourceKind.HOST, eskit_ret.command_context.host),)

                    from eskit.utils.config import project_security_context

                    if eskit_ret.command_context and eskit_ret.command_context.config:
                        eskit_ret.command_context.config = project_security_context(
                            eskit_ret.command_context.config, eskit_ret.command_context.host
                        )
                except ValueError as error:
                    eskit_ret = Result.fail(ResultCode.INVALID_ARGUMENT, str(error))

            output_mode = tool_call.output_mode
            if eskit_ret.command_context:
                if output_mode == "rendered":
                    eskit_ret.command_context.render.output_format = "table"
                elif output_mode == "rendered_json":
                    eskit_ret.command_context.render.output_format = "json"

            events.function_call_completed(tool_call.name, "eskit", eskit_ret,
                                           **({"sources": sources} if sources else {}))

            if not eskit_ret.success:
                ai_ret = result_to_ai_response(eskit_ret)
            else:
                eskit_ret = project_tool_result(
                    tool_call, eskit_ret, options, events, sources=sources, disclosure=disclosure,
                )
                if output_mode == "rendered" or output_mode == "rendered_json":
                    from eskit.render.renderer import render_result_to_string

                    ai_ret = render_result_to_string(parsed_args, eskit_ret)

                elif output_mode == "projected":
                    from eskit.render.renderer import projected_result_to_string

                    ai_ret = projected_result_to_string(eskit_ret)

                else:
                    ai_ret = result_to_ai_response(eskit_ret)

        events.tool_result(tool_call.name, ai_ret, **({"sources": sources} if sources else {}))

        return ai_ret

    return result_to_ai_response(
        Result.fail(code=ResultCode.INTERNAL_ERROR, message="failed to execute tool.")
    )


def resolve_tool_call_projections(args, views):
    projections = {}

    for entry in args.tool_call_views or []:
        key, view_name = entry.split(":", 1)
        if not view_name:
            logger.warning("Empty view name. Skipping...")
            continue
        projections[key] = normalize_projection(
            build_field_list(views, [view_name], None)
        )

    for entry in args.tool_call_fields or []:
        key, fields = entry.split(":", 1)
        if not fields:
            logger.warning("Empty fields. Skipping...")
            continue
        projections[key] = normalize_projection(build_field_list(views, None, fields))

    return projections


class _StartupContextFailure(Exception):
    """Exit the manager scope with a primary startup activation failure."""


def cmd_ai(args, *, event_disclosure: EventDisclosure | None = None, policy_registry: PolicyRegistry | None = None):
    from contextlib import nullcontext

    from eskit.ai.context import (
        ActivationStatus, ContextActivation, ContextToolBuilder, NATIVE_CONTEXTS, NativeContextLoader,
    )
    from eskit.render.mcp import terminal_text
    policies = policy_registry if policy_registry is not None else PolicyRegistry()
    try:
        trace_network = getattr(args, "trace_network", False)
        trace_protocol = getattr(args, "trace_protocol", False)
        if not args.trace and (trace_network or trace_protocol):
            flag = "--trace-network" if trace_network else "--trace-protocol"
            raise ConfigError(f"{flag} requires --trace.")
        app_context = load_command_context(args, policy_registry=policies)
        mcp_servers = parse_mcp_servers(app_context.config, NATIVE_CONTEXTS, policy_registry=policies)
        policy_selections = data_policy_selections(app_context.config, policies)
        if policy_selections and event_disclosure is not None:
            raise ConfigError("Configured data policies cannot be combined with an injected event disclosure.")
        mcp_contexts = {server["context"]: name for name, server in mcp_servers.items()}
        enabled = frozenset(server["context"] for server in mcp_servers.values() if server["enabled"])
    except ESKitError as error:
        logger.error("%s", error)
        return Result.fail(ResultCode.INTERNAL_ERROR, "Failed to load context.")

    registry = EventRegistry()
    bus = EventBus()
    disclosure = event_disclosure if event_disclosure is not None else EventDisclosure(
        registry=policies, selections=policy_selections,
        sensitive_headers={SourceRef(SourceKind.MCP_SERVER, name): mcp_header_names(server)
                           for name, server in mcp_servers.items()},
    )
    bus.subscribe(AICLIListener(verbose=args.verbose, registry=registry, disclosure=disclosure))
    if args.trace:
        bus.subscribe(AITracer(
            bus.flow_id, Path(args.trace_path) if args.trace_path else None, registry=registry, disclosure=disclosure,
        ))
    events = EventEmitter(bus)

    command_ir = describe_parser(build_parser())

    mcp_activation_started = False

    def observe_activation(event, data):
        nonlocal mcp_activation_started
        if event == "context_activation_started" and data["context"] in enabled:
            mcp_activation_started = True
        getattr(events, event)(data)

    def report_startup_failure(context, outcome, server_id):
        sources = (SourceRef(SourceKind.MCP_SERVER, server_id),) if server_id is not None else ()
        summary = f"Context {context!r} failed to activate ({_context_activation_reason(outcome)})."
        diagnostic = f"{summary} {outcome.message}" if outcome.message else summary
        if outcome.cleanup_failed:
            diagnostic += " MCP cleanup also failed."
        events.error(diagnostic, sources=sources)
        view = disclosure.disclose_payload(
            {"error": diagnostic}, sources, DisclosureDestination.CLI_TRANSCRIPT,
        )
        if view.data is not None and isinstance(view.data.get("error"), str):
            logger.error("%s", terminal_text(view.data["error"]))

    def warn_missing_includes(server_id, missing):
        logger.warning("MCP server %r did not return requested tools: %r", server_id, missing)

    from eskit.clients.mcp_client import MCPClientError

    manager_scope = nullcontext()
    if enabled:
        from eskit.ai.mcp_context import MCPContextLoader
        from eskit.clients.mcp_client_manager import MCPClientManager

        manager_scope = MCPClientManager(
            mcp_servers, events=events,
            **({"trace_network": True} if trace_network else {}),
            **({"trace_protocol": True} if trace_protocol else {}),
        )

    try:
        with manager_scope as manager:
            loaders = [MCPContextLoader(
                mcp_servers, manager, events=events, warn_missing_includes=warn_missing_includes,
            )] if manager else []
            builder = ContextToolBuilder(
                NativeContextLoader(command_ir),
                loaders,
                observe=observe_activation,
            )
            outcomes = []
            startup_failed = False
            for is_mcp, selections in (
                (False, args.contexts),
                (True, getattr(args, "mcp_contexts", None)),
            ):
                for context in sorted(set(selections or ())):
                    server_id = mcp_contexts.get(context)
                    if context in (enabled if is_mcp else NATIVE_CONTEXTS):
                        outcome = builder.add_context(context)
                    elif (is_mcp and context in NATIVE_CONTEXTS) or (not is_mcp and server_id is not None):
                        outcome = ContextActivation(ActivationStatus.FAILED, reason="wrong_context_type")
                    elif server_id is not None:
                        outcome = ContextActivation(ActivationStatus.FAILED, reason="disabled_context")
                    else:
                        outcome = ContextActivation(ActivationStatus.UNKNOWN, reason="unknown_context")
                    outcomes.append((context, outcome))
                    if outcome.status in {ActivationStatus.LOADED, ActivationStatus.ALREADY_ACTIVE}:
                        continue
                    startup_failed = True
                    report_startup_failure(context, outcome, server_id)
                    if not getattr(args, "ignore_context_errors", False):
                        raise _StartupContextFailure("Failed to activate a requested startup context.")
            return _run_ai_session(
                args, app_context, command_ir, builder, events, disclosure=disclosure,
                startup_context_activation=_context_activation_summary(outcomes) if startup_failed else None,
                mcp_servers=mcp_servers, mcp_manager=manager,
                policy_registry=policies, policy_selections=policy_selections,
            )
    except _StartupContextFailure as error:
        for note in getattr(error, "__notes__", ()):
            logger.error("%s", note)
        return Result.fail(ResultCode.INTERNAL_ERROR, str(error))
    except MCPClientError as error:
        logger.error("%s", error)
        events.error(str(error))
        for note in getattr(error, "__notes__", ()):
            events.error(note)
        return Result.fail(ResultCode.INTERNAL_ERROR, str(error))
    except BaseException as error:
        if mcp_activation_started:
            try:
                events.mcp_session_ended(
                    outcome="unexpected_error" if isinstance(error, Exception) else "interrupted",
                )
            except Exception:
                error.add_note("MCP session outcome could not be recorded.")
        raise


def _disclosed_ai_catalog(compiled, disclosure):
    """Disclose each remote entry using its registered or configured source."""
    destination = DisclosureDestination.TRACE
    bindings = compiled.bindings
    tools = []
    for tool in compiled.tools:
        binding = bindings.get(tool.name)
        if binding is None:
            tools.append(tool.to_dict())
            continue
        source = SourceRef(SourceKind.MCP_SERVER, binding.server_id)
        view = disclosure.disclose_payload({"tool": tool.to_dict()}, (source,), destination)
        if view.data is not None and type(view.data.get("tool")) is dict:
            tools.append(view.data["tool"])

    overview = {}
    for name, entry in compiled.external_overview.items():
        source = SourceRef(SourceKind.MCP_SERVER, name)
        view = disclosure.disclose_payload({"entry": entry}, (source,), destination)
        if view.data is not None and type(view.data.get("entry")) is dict:
            overview[name] = view.data["entry"]
    return tools, overview


def _run_ai_session(
    args, app_context, command_ir, builder, event_emitter, *, disclosure, startup_context_activation=None,
    mcp_servers=None, mcp_manager=None, policy_registry=None, policy_selections=None,
):
    compiled = builder.get_context()
    optimized_command_ir = compiled.command_ir
    if args.output_command_json:
        tools, overview = _disclosed_ai_catalog(compiled, disclosure)
        with open("tools.json", "w", encoding="UTF-8") as file:
            json.dump(tools, file, indent=2)
        with open(args.output_command_json, "w", encoding="UTF-8") as file:
            json.dump(optimized_command_ir, file)
        with open("external_overview.json", "w", encoding="UTF-8") as file:
            json.dump(overview, file)

    if not args.question:
        return ExitCode.SUCCESS

    client = {"version": __version__, **get_git_info()}

    from eskit.ai.helper import llm_sources, run_agent
    from eskit.ai.options import AgentOptions

    model_config = {}

    ai_config = app_context.config.get("ai")
    if ai_config:
        model_config = next(
            (m for m in ai_config.get("models", []) if m["name"] == args.model),
            {},
        )

    context_size = args.context_size or model_config.get("options", {}).get(
        "context_size"
    )
    max_output_tokens = args.max_output_tokens or model_config.get("options", {}).get(
        "max_output_tokens"
    )

    projections = resolve_tool_call_projections(args, app_context.config.get("views", {}))

    options = AgentOptions(
        count_input_token=args.trace,
        tool_call_output_mode=args.tool_call_output_mode or "raw",
        context_size=context_size,
        max_output_token=max_output_tokens,
        active_contexts=sorted(compiled.active_contexts),
        tool_call_projections=projections,
    )

    if startup_context_activation is not None:
        options["startup_context_activation"] = startup_context_activation

    event_emitter.run_started(
        args.model,
        command_ir,
        optimized_command_ir,
        tools=list(compiled.provider_tools),
        client=client,
        options=options,
    )

    run_agent(
        question=args.question,
        model=args.model,
        context_builder=builder,
        executor=partial(
            execute_command, canonical_executor=partial(
                execute_canonical_tool, disclosure=disclosure, session_config=app_context.config,
                mcp_servers=mcp_servers, mcp_manager=mcp_manager,
                policy_registry=policy_registry, policy_selections=policy_selections,
                model_sources=llm_sources(args.model),
            ),
        ),
        events=event_emitter,
        options=options,
    )

    return ExitCode.SUCCESS


def cmd_describe(args):

    parser = build_parser()

    out_dir = Path("./")
    if args.out_dir:
        out_dir = Path(args.out_dir)

    out_dir.mkdir(exist_ok=True)

    command_json = describe_parser(parser)

    command_ir_path = "command_ir_raw.json"
    if out_dir:
        command_ir_path = out_dir / command_ir_path

    command_ir_path = "command_ir.json"
    if out_dir:
        command_ir_path = out_dir / command_ir_path

    with open(command_ir_path, "w", encoding="UTF-8") as f:
        json.dump(command_json, f)

    from eskit.ai.context import ContextToolBuilder, NativeContextLoader

    builder = ContextToolBuilder(NativeContextLoader(command_json, args.context))
    compiled = builder.get_context()
    optimized_command_ir = compiled.command_ir
    tools = list(compiled.tools)
    active_contexts = set(compiled.active_contexts)

    optimized_command_ir_path = "optimized_command_ir.json"

    if out_dir:
        optimized_command_ir_path = out_dir / optimized_command_ir_path

    with open(optimized_command_ir_path, "w", encoding="UTF-8") as f:
        json.dump(optimized_command_ir, f)

    from eskit.ai.tool import tools_to_json

    tools_path = "tools.json"
    if out_dir:
        tools_path = out_dir / tools_path

    with open(tools_path, "w", encoding="UTF-8") as f:
        f.write(tools_to_json(tools))

    active_context_path = "active_context.txt"
    if out_dir:
        active_context_path = out_dir / active_context_path

    with open(active_context_path, "w", encoding="UTF-8") as f:
        f.write(str(active_contexts))

    return Result.ok(
        f"JSON files created at {command_ir_path}, {optimized_command_ir_path} and {tools_path}."
    )


def cmd_root(args):
    if args.version:
        print(__version__)
    else:
        print("Please use -h/--help for more information.")
    return ExitCode.SUCCESS


def serialize_default(value):
    if callable(value):
        return value.__name__
    return value


def set_metadata(parser, **metadata):
    parser._eskit_metadata = metadata
    return parser


class _AIDispatchParser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        kwargs["add_help"] = False
        super().__init__(*args, **kwargs)

    def error(self, message):
        raise ValueError("Invalid arguments for native AI dispatch.")


def build_parser(*, ai_dispatch=False):
    parser_type = _AIDispatchParser if ai_dispatch else argparse.ArgumentParser
    p = parser_type(
        prog="eskit",
        description="a light-weight Elasticsearch toolkit for managing repo, snapshots, and index.",
    )

    p.add_argument("--version", action="store_true", help="Show help")
    p.set_defaults(function=cmd_root)

    # common parsers
    common_parser = argparse.ArgumentParser(add_help=False)
    if not ai_dispatch:
        config_argument = common_parser.add_argument(
            "-c",
            "--config",
            default=DEFAULT_CONFIG,
            help="Set config file. Optional as default value is .eskit/config.json",
            type=str,
        )
        set_cli_only(config_argument)
    common_parser.add_argument(
        "--host",
        help="Specify which host to operate. Optional if found in .current_host file.",
        type=str,
    )

    output_parser = argparse.ArgumentParser(add_help=False)
    output_parser.add_argument(
        "-v", "--verbose", action="store_true", help="Enable verbose logging"
    )
    output_parser.add_argument(
        "-d", "--debug", action="store_true", help="Enable debug logging"
    )
    output_parser.add_argument(
        "-j", "--json", action="store_true", help="Output in JSON format"
    )

    # Mutating Operation common
    mutating_parser = argparse.ArgumentParser(add_help=False)
    mutating_parser.add_argument(
        "-dry",
        "--dry-run",
        action="store_true",
        help="Shows only request/command w/o executing it",
    )

    # Destructive Operation common
    destructive_command_parser = argparse.ArgumentParser(add_help=False)
    destructive_command_parser.add_argument(
        "--force",
        action="store_true",
        help=(
            "Administrative override for safety checks. Use only when the user explicitly requests --force. Do not use it as a substitute for user confirmation."
        ),
    )

    # common viewer
    viewer_command_parser = argparse.ArgumentParser(add_help=False)
    viewer_command_parser.add_argument(
        "--view",
        action="append",
        default=[],
        type=str,
        help="Name of view defined in the config.",
    )
    viewer_command_parser.add_argument(
        "--fields",
        type=str,
        help="Fields to retrieve the data in a dictionary. e.g.  settings.index.provided_name as settings['index']['provided_name']",
    )
    viewer_command_parser.add_argument("--flat", action="store_true")

    sub = p.add_subparsers(dest="command")

    if not ai_dispatch:
        from eskit.cli_mcp import add_mcp_commands

        add_mcp_commands(sub, default_config=DEFAULT_CONFIG)

    # Init command
    init = sub.add_parser(
        "init",
        help="Initializes ESKit.",
        parents=[output_parser],
        description="Initializes ESKit",
    )
    init.set_defaults(function=cmd_init)
    init.add_argument(
        "--demo", action="store_true", help="Initialize with demo data set."
    )
    # set_metadata(init, context="common")
    set_metadata(init, context="init")

    # Host commands
    host_parser = sub.add_parser(
        "host", help="Host related commands.", description="Host data related commands."
    )

    # set_metadata(host_parser, context="common")
    set_metadata(host_parser, context="host")

    host_parser_sub = host_parser.add_subparsers(required=True)

    host_show_parser = host_parser_sub.add_parser(
        "show",
        parents=[common_parser, output_parser, viewer_command_parser],
        help="Show available hosts in the config",
        description="Show available hosts in the config",
    )
    host_show_parser.set_defaults(function=cmd_show_host)

    set_metadata(
        host_show_parser,
        risk="read",
    )

    host_set_parser = host_parser_sub.add_parser(
        "set",
        parents=[output_parser],
        help="Set the given host as current host",
        description="Set the given host as current host",
    )
    host_set_parser.add_argument("host", help="Host name", type=str)
    host_set_parser.set_defaults(function=cmd_set_host)
    set_metadata(cmd_set_host, risk="write")

    host_get_parser = host_parser_sub.add_parser(
        "get",
        parents=[output_parser],
        help="Get the current host",
        description="Get the current host",
    )
    host_get_parser.set_defaults(function=cmd_get_host)
    set_metadata(host_get_parser, risk="read")

    #

    # Pull
    pull = sub.add_parser(
        "pull",
        parents=[common_parser, output_parser],
        help="Pulls resource data from the current host into cache.",
        description="Pulls resource data from the current host into cache.",
    )
    pull.add_argument(
        "kind",
        choices=["es", "archive"],
        nargs="*",
        help="Optional kind of cache to pull. es - Elasticsearch Cache, archive - Archive Cache. If omitted, all types are pulled.",
        type=str,
    )
    pull.set_defaults(function=cmd_pull)
    # set_metadata(pull, risk="write", context="common")
    set_metadata(pull, risk="write", context="pull")

    # Cat
    cat = sub.add_parser(
        "cat",
        parents=[common_parser, viewer_command_parser, output_parser],
        help="Show cached information.",
        description="Show cached information.",
    )
    cat.add_argument("kind", choices=["repo", "snap", "index", "ilm"], type=str)
    cat.set_defaults(function=cmd_cat2)

    # set_metadata(cat, risk="read", context="common")
    set_metadata(cat, risk="read", context="cat")

    # Repo sub command
    common_repo_parser = argparse.ArgumentParser(add_help=False)
    common_repo_parser.add_argument(
        "name", help="Name of repo or snapshot. <repo> or <repo>/<snapshot>", type=str
    )

    repo = sub.add_parser(
        "repo",
        help="Repository commands.",
        description="Repository commands.",
    )
    set_metadata(repo, context="repository")

    repo_sub = repo.add_subparsers(required=True)

    repo_show_parser = repo_sub.add_parser(
        "show",
        parents=[
            common_parser,
            common_repo_parser,
            viewer_command_parser,
            output_parser,
        ],
        help="Show repository detials.",
        description="Show repository details.",
    )
    repo_show_parser.set_defaults(function=cmd_repo_show2)

    set_metadata(
        repo_show_parser,
        risk="read",
    )

    repo_create = repo_sub.add_parser(
        "create",
        parents=[common_parser, common_repo_parser, mutating_parser, output_parser],
        help="Create repository.",
        description="Create repository.",
    )
    repo_create.add_argument(
        "--type", default="fs", help="Type of repository. e.g. fs", type=str
    )
    repo_create.add_argument(
        "--location",
        required=True,
        help="Location of the repository to be created. A path to a folder.",
        type=str,
    )
    repo_create.set_defaults(function=cmd_create_repo)

    set_metadata(
        repo_create,
        risk="write",
    )

    repo_delete = repo_sub.add_parser(
        "delete",
        parents=[
            common_parser,
            common_repo_parser,
            mutating_parser,
            destructive_command_parser,
            output_parser,
        ],
        help="Delete repository.",
        description="Delete repository.",
    )
    repo_delete.set_defaults(function=cmd_delete_repo)

    set_metadata(
        repo_delete,
        risk="destructive",
        confirmation=("The user must explicitly confirm the action before execution."),
    )

    # Snapshot Sub Commands
    snap = sub.add_parser(
        "snap",
        help="Snapshot commands",
        description="Snapshot commands",
    )
    set_metadata(snap, context="snapshot")
    snap_sub = snap.add_subparsers(required=True)

    # common snap parser
    common_snap_parser = argparse.ArgumentParser(add_help=False)
    common_snap_parser.add_argument(
        "name", help="Name to snapshot. must be <repo>/<snapshot>", type=str
    )

    # common snapshot index parser
    common_snap_index_parser = argparse.ArgumentParser(add_help=False)
    common_snap_index_parser.add_argument(
        "--index",
        help="Index to add to the snapshot. * is allowed as a wildcard. Multiple indices allowed by comma separated.",
        type=str,
    )
    common_snap_index_parser.add_argument(
        "--include_global_state", default=False, action="store_true"
    )
    common_snap_index_parser.add_argument(
        "--ignore_unavailable", action="store_true", default=True
    )

    snap_create = snap_sub.add_parser(
        "create",
        parents=[
            common_parser,
            common_snap_parser,
            common_snap_index_parser,
            mutating_parser,
            output_parser,
        ],
        help="Create a snapshot.",
        description="Create a snapshot.",
    )
    snap_create.add_argument(
        "--wait",
        help="Wait for snapshot creation to be completed.",
        default=False,
        action="store_true",
    )
    snap_create.set_defaults(function=cmd_create_snapshot)

    set_metadata(
        snap_create,
        risk="write",
    )

    snap_delete = snap_sub.add_parser(
        "delete",
        parents=[
            common_parser,
            common_snap_parser,
            mutating_parser,
            destructive_command_parser,
            output_parser,
        ],
        help="Delete a snapshot.",
        description="Delete a snapshot.",
    )
    snap_delete.set_defaults(function=cmd_delete_snapshot)

    set_metadata(
        snap_delete,
        risk="destructive",
        confirmation=("The user must explicitly confirm the action before execution."),
    )

    snap_restore = snap_sub.add_parser(
        "restore",
        parents=[
            common_parser,
            common_snap_parser,
            common_snap_index_parser,
            mutating_parser,
            output_parser,
        ],
        help="Restore a snapshot.",
        description="Restore a snapshot.",
    )
    snap_restore.add_argument(
        "--wait",
        help="Wait until restoratio is done.",
        default=False,
        action="store_true",
    )
    snap_restore.add_argument("--ilm", help="Override ILM policy.")
    snap_restore.add_argument(
        "--remove-ilm",
        help="Remove the original ILM when restoring.",
        default=False,
        action="store_true",
    )
    snap_restore.set_defaults(function=cmd_restore_snapshot)

    set_metadata(snap_restore, risk="write")

    snap_show_parser = snap_sub.add_parser(
        "show",
        parents=[
            common_parser,
            common_snap_parser,
            viewer_command_parser,
            output_parser,
        ],
        help="Show snapshot details.",
        description="Show a snapshot details.",
    )
    snap_show_parser.set_defaults(function=cmd_snap_show)

    set_metadata(
        snap_show_parser,
        risk="read",
    )

    # Index commands
    common_index_parser = argparse.ArgumentParser(add_help=False)
    common_index_parser.add_argument("index", help="Name of an index.", type=str)

    index_mapper_parser = argparse.ArgumentParser(add_help=False)
    index_mapper_parser.add_argument(
        "-m", "--mapping", help="Name of mapping in the config.", type=str
    )

    index_parser = sub.add_parser(
        "index", help="Index commands.", description="Index commands."
    )
    set_metadata(index_parser, context="index")
    index_sub = index_parser.add_subparsers(required=True)

    index_delete = index_sub.add_parser(
        "delete",
        parents=[
            common_parser,
            common_index_parser,
            mutating_parser,
            destructive_command_parser,
            output_parser,
        ],
        help="Delete an index.",
        description="Delete an index.",
    )
    index_delete.set_defaults(function=cmd_delete_index)

    set_metadata(
        index_delete,
        risk="destructive",
        confirmation=("The user must explicitly confirm the action before execution."),
    )

    index_create = index_sub.add_parser(
        "create",
        parents=[
            common_parser,
            common_index_parser,
            index_mapper_parser,
            mutating_parser,
            output_parser,
        ],
        help="Create an index.",
        description="Create an index.",
    )
    index_create.set_defaults(function=cmd_create_index)

    set_metadata(
        index_create,
        risk="write",
    )

    index_show = index_sub.add_parser(
        "show",
        parents=[
            common_parser,
            common_index_parser,
            viewer_command_parser,
            output_parser,
        ],
        help="Show an index.",
        description="Show an index.",
    )
    index_show.set_defaults(function=cmd_show_index)

    set_metadata(
        index_show,
        risk="read",
    )

    index_status = index_sub.add_parser(
        "status",
        parents=[
            common_parser,
            common_index_parser,
            viewer_command_parser,
            output_parser,
        ],
        help="Show a recovery status of an index.",
        description="Show a recovery status of an index.",
    )
    index_status.set_defaults(function=cmd_restore_status)

    set_metadata(
        index_status,
        risk="read",
    )

    # Reindex Commands
    reindex = sub.add_parser(
        "reindex",
        parents=[common_parser, index_mapper_parser, mutating_parser, output_parser],
        help="Reindex command.",
        description="Reindex command.",
    )
    reindex.add_argument(
        "src",
        help="Source index. it can be multiple by comma separated or * wild card can be used",
        type=str,
    )
    reindex.add_argument("dst", help="destination index", type=str)
    reindex.set_defaults(function=cmd_reindex)

    set_metadata(reindex, risk="write", context="reindex")

    reindex_mapping = sub.add_parser(
        "mapping",
        help="Shows mappings in the config",
        parents=[common_parser, output_parser],
        description="Shows mappings in the config.",
    )
    reindex_mapping.set_defaults(function=cmd_reindex_mapping)

    set_metadata(
        reindex_mapping,
        risk="read",
    )

    task = sub.add_parser(
        "task",
        help="Elasticsearch Task Commands",
        description="Elasticsearch Task Commands.",
    )
    set_metadata(task, context="task")
    task_sub = task.add_subparsers(required=True)

    task_get = task_sub.add_parser(
        "get",
        help="Get task status on elasticsearch",
        parents=[common_parser, output_parser],
        description="Get task status on elasticsearch.",
    )
    task_get.add_argument("task_id", help="elasticsearch task id", type=str)
    task_get.set_defaults(function=cmd_get_task)
    set_metadata(task_get, risk="read")

    job = sub.add_parser(
        "job", help="Job related commands.", description="Job related commands."
    )
    set_metadata(job, context="job")
    job_sub = job.add_subparsers(required=True)
    job_list = job_sub.add_parser(
        "list",
        parents=[common_parser, viewer_command_parser, output_parser],
        help="List jobs.",
        description="List jobs.",
    )
    job_list.add_argument(
        "--local",
        default=False,
        action="store_true",
        help="Show local jobs in .eskit/jobs generated by archive commands.",
    )
    job_list.set_defaults(function=cmd_list_jobs)

    set_metadata(
        job_list,
        risk="read",
    )

    job_show = job_sub.add_parser(
        "show",
        parents=[common_parser, viewer_command_parser, output_parser],
        help="Show job details.",
        description="Show job details.",
    )
    job_show.add_argument(
        "job_search_id",
        help="Job search id / job output file name in the jobs cache",
        type=str,
    )
    job_show.set_defaults(function=cmd_read_job)

    status = sub.add_parser(
        "status",
        parents=[common_parser, output_parser, viewer_command_parser],
        help="Show current ESKit status.",
        description="Show current ESKit status.",
    )
    set_metadata(status, context="status")
    status.set_defaults(function=cmd_status)

    archive_common_parser = argparse.ArgumentParser(add_help=False)
    archive_common_parser.add_argument("name", help="Name of the archive", type=str)

    archive_common_operation_parser = argparse.ArgumentParser(add_help=False)
    archive_common_operation_parser.add_argument(
        "--contents",
        default=False,
        action="store_true",
        help="Copy the contents of the archive directory into the destination, equivalent to using a trailing / on the rsync source path.",
    )
    archive_common_operation_parser.add_argument(
        "--preview",
        action="store_true",
        help="Execute internal commands such as rsync with dry-run mode.",
    )

    # Archive Command
    archive = sub.add_parser(
        "archive",
        help="Archive commands.",
        description="Archive commands.",
    )
    set_metadata(archive, context="archive")
    archive_sub = archive.add_subparsers(required=True)

    archive_list_parser = archive_sub.add_parser(
        "list",
        parents=[common_parser, viewer_command_parser, output_parser],
        description="List archives.",
        help="List archives.",
    )
    archive_list_parser.set_defaults(function=cmd_list_archives)

    set_metadata(
        archive_list_parser,
        risk="read",
    )

    archive_pull_parser = archive_sub.add_parser(
        "pull",
        parents=[
            common_parser,
            mutating_parser,
            archive_common_parser,
            archive_common_operation_parser,
            output_parser,
        ],
        help="Pull an data from the source to local destination defined in the config. This is incremental.",
        description="Pull an data from the source to local destination defined in the config. This is incremental.",
    )
    archive_pull_parser.set_defaults(function=cmd_pull_archive)

    set_metadata(
        archive_pull_parser,
        risk="write",
    )

    archive_sync_parser = archive_sub.add_parser(
        "sync",
        parents=[
            common_parser,
            mutating_parser,
            archive_common_parser,
            archive_common_operation_parser,
            output_parser,
        ],
        help="Sync with a source host with mirroring.",
        description="Sync with a source host with mirroring.",
    )
    archive_sync_parser.set_defaults(function=cmd_sync_archive, risk="destructive")
    set_metadata(archive_sync_parser, risk="destructive")

    archive_push_parser = archive_sub.add_parser(
        "push",
        parents=[
            common_parser,
            mutating_parser,
            archive_common_parser,
            archive_common_operation_parser,
            output_parser,
        ],
        help="Push a local archive with a destination host with mirroring.",
        description="Sync with a destination host with mirroring.",
    )
    archive_push_parser.add_argument(
        "--dst",
        required=True,
        help="Destination host. <eskit_host>:<path> can be used to target remote host. e.g. Host1:/home/user/data.",
    )
    archive_push_parser.set_defaults(function=cmd_push_archive)

    set_metadata(
        archive_push_parser,
        risk="write",
    )

    archive_show_parser = archive_sub.add_parser(
        "show",
        parents=[
            common_parser,
            viewer_command_parser,
            archive_common_parser,
            output_parser,
        ],
        help="Show an archive.",
        description="Show an archive.",
    )
    archive_show_parser.set_defaults(function=cmd_show_archive)

    set_metadata(
        archive_show_parser,
        risk="read",
    )

    # ILM Command

    ilm_common_parser = argparse.ArgumentParser(add_help=False)
    ilm_common_parser.add_argument("name", help="Name of the ilm.", type=str)

    ilm = sub.add_parser(
        "ilm",
        help="Index lifecycle management commands.",
        description="Index lifecycle management commands.",
    )
    set_metadata(ilm, context="ilm")
    ilm_sub = ilm.add_subparsers(required=True)

    ilm_show_parser = ilm_sub.add_parser(
        "show",
        parents=[
            common_parser,
            viewer_command_parser,
            ilm_common_parser,
            output_parser,
        ],
        help="Show lifecycle management commands.",
        description="Show lifecycle management commands.",
    )
    ilm_show_parser.set_defaults(function=cmd_show_ilm)

    set_metadata(
        ilm_show_parser,
        risk="read",
    )

    ai_parser = sub.add_parser(
        "ai",
        help="AI commands.",
        parents=[output_parser, common_parser],
        description="AI commands.",
    )
    set_metadata(ai_parser, context="ai")
    ai_parser.add_argument("question", help="Question to ask to AI.")
    ai_parser.add_argument(
        "--model",
        help="Choose the LLM model to work with.",
        default="claude-haiku-4-5-20251001",
        choices=[
            "claude-haiku-4-5-20251001",
            "claude-sonnet-4-6",
            "claude-sonnet-5",
            "qwen3:4b",
            "qwen3:8b",
            "gemma3:4b",
            "mistral:7b",
            "qwen3:14b",
        ],
    )
    ai_parser.add_argument(
        "--output-command-json", help="A path to output command json."
    )
    ai_parser.add_argument(
        "--trace",
        action="store_true",
        help="Enable AI tracing to write out ai events to a file. Default path is auto generated in .eskit/traces.",
    )
    ai_parser.add_argument("--trace-path", help="Enable AI trace file path.")
    ai_parser.add_argument("--trace-network", action="store_true", help="Include MCP HTTP exchange metadata in the trace.")
    ai_parser.add_argument("--trace-protocol", action="store_true", help="Include observed MCP messages in the trace.")
    from eskit.ai.context import NATIVE_CONTEXTS

    ai_parser.add_argument(
        "--contexts",
        nargs="+",
        metavar="CONTEXT",
        help=f"Select native contexts. Available: {', '.join(sorted(NATIVE_CONTEXTS))}.",
    )
    ai_parser.add_argument(
        "--ignore-context-errors",
        action="store_true",
        help="Continue when a requested startup context cannot be activated.",
    )
    ai_parser.add_argument(
        "--mcp-contexts",
        nargs="+",
        metavar="CONTEXT",
        help="Select enabled MCP contexts from the configuration.",
    )
    ai_parser.add_argument(
        "--tool-call-output-mode",
        help="Sets the tool call output mode. By default it's raw json."
        "The rendered option is the default CLI output where it's user friendly format such as lists and tables."
        "The projected mode is not fully supported. ",
        choices=["raw", "rendered", "rendered_json", "projected"],
    )
    ai_parser.add_argument(
        "--context-size", type=int, default=None, help="num_ctx for Ollama"
    )
    ai_parser.add_argument(
        "--max-output-tokens",
        type=int,
        default=None,
        help="num_predict for Ollama, max_tokens for Claude",
    )
    ai_parser.add_argument(
        "--tool-call-fields",
        action="append",
        default=None,
        metavar="TOOL:FIELDS",
        help=(
            "Select fields returned to the AI for a specific tool call. "
            "Format: <command>[-<subcommand-or-arg>]:<field1>,<field2>,... "
            "Can be specified multiple times. "
            "Example: --tool-call-fields 'cat-index:index,docs$count'"
        ),
    )

    ai_parser.add_argument(
        "--tool-call-views",
        action="append",
        default=None,
        metavar="TOOL:VIEW",
        help=(
            "Apply a named view to the result of a specific tool call. "
            "Format: <command>[-<subcommand-or-arg>]:<view-name>. "
            "Can be specified multiple times. "
            "Example: --tool-call-views cat-index:cat-index-basic"
        ),
    )
    ai_parser.set_defaults(function=cmd_ai)

    describe = sub.add_parser(
        "describe",
        parents=[common_parser, output_parser],
        help="Build command IR",
        description="Build command IR",
    )

    describe.add_argument("--out-dir", help="a directory path for output file.")
    describe.add_argument(
        "--context",
        action="append",
        default=[],
        choices=[
            # "common",
            "init",
            "pull",
            "cat",
            "host",
            "snapshot",
            "index",
            "repository",
            "archive",
            "reindex",
            "ilm",
            "archive",
            "task",
            "job",
            "status",
        ],
    )
    describe.set_defaults(function=cmd_describe)

    return p


def main() -> ExitCode:

    args = build_parser().parse_args()

    from eskit.jobs.job_manager import init

    init(CACHE_ROOT)

    configure_logging(getattr(args, "verbose", False), getattr(args, "debug", False))

    result = args.function(args)
    if isinstance(result, ExitCode):
        return result

    ai_mode = hasattr(args, "ai") or (args.command == "ai")

    from eskit.render.renderer import render_result

    if not ai_mode:
        render_result(args, result)

    if result.code == ResultCode.CANCELED:
        return ExitCode.CANCELED

    if result.code != ResultCode.SUCCESS:
        return ExitCode.FAILURE

    return ExitCode.SUCCESS


if __name__ == "__main__":
    sys.exit(main())