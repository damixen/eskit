"""Native operator commands for configured MCP servers."""

from argparse import ArgumentParser
from contextlib import contextmanager, suppress
from dataclasses import asdict, replace
import json
import logging
import math
from pathlib import Path
import sys

from eskit.command.builder import set_cli_only
from eskit.data_policy import DisclosureDestination, SourceKind, SourceRef, mcp_header_names
from eskit.events.bus import EventBus
from eskit.events.generated import EventEmitter
from eskit.events.disclosure import EventDisclosure
from eskit.exit_code import ExitCode
from eskit.tool_lifecycle import ToolLifecycle


def add_mcp_commands(subparsers, *, default_config: str) -> None:
    group = set_cli_only(subparsers.add_parser("mcp", help="Inspect or invoke configured MCP tools."))
    commands = group.add_subparsers(dest="mcp_command", required=True)
    trace_options = ArgumentParser(add_help=False)
    trace_options.add_argument("--trace", action="store_true", help="Write a JSONL trace of instrumented operations.")
    trace_options.add_argument("--trace-path", help="Trace file path when --trace is enabled.")
    trace_options.add_argument(
        "--trace-protocol", action="store_true",
        help="Include observed MCP messages, including log notifications, in the trace.",
    )
    trace_options.add_argument("--trace-network", action="store_true",
                               help="Include MCP HTTP exchange metadata in the trace.")
    for command, help_text in (
        ("list", "List servers from local configuration."),
        ("status", "Check connectivity and protocol negotiation."),
        ("tools", "Discover eligible tools."),
        ("show", "Show a selected tool's registered contract."),
        ("call", "Validate, confirm and invoke a selected tool."),
    ):
        parser = commands.add_parser(
            command, help=help_text, description=help_text,
            parents=[] if command == "list" else [trace_options],
        )
        parser.set_defaults(function=cmd_mcp, progress=False, log_level=None, show_logs=False, trace_logs=False, trace_protocol=False, trace_network=False)
        parser.add_argument("-c", "--config", default=default_config, help="ESKit configuration file.")
        parser.add_argument("-j", "--json", action="store_true", help="Output in JSON format.")
        if command == "list":
            parser.set_defaults(trace=False, trace_path=None)
        else:
            parser.add_argument("server", help="Configured server ID.")
        if command in ("show", "call"):
            parser.add_argument("tool", help="Exact original remote tool name.")
        if command == "call":
            parser.add_argument("--progress", action="store_true", help="Display progress during tool execution.")
            parser.add_argument("--log-level", choices=(
                "debug", "info", "notice", "warning", "error", "critical", "alert", "emergency",
            ), help="Request a server log level during tool execution.")
            parser.add_argument("--show-logs", action="store_true", help="Display MCP server logs.")
            parser.add_argument("--trace-logs", action="store_true", help="Include MCP server logs in the trace.")
            parser.add_argument(
                "--args", required=True,
                help="JSON argument object. Shell history and process listings can expose values.",
            )
            parser.add_argument(
                "-v", "--verbose", action="store_true", help="Enable verbose logging"
            )
            parser.add_argument(
                "-d", "--debug", action="store_true", help="Enable debug logging"
            )


def _arguments(source: str) -> dict:
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("duplicate key")
            result[key] = value
        return result

    def finite(value):
        result = float(value)
        if not math.isfinite(result):
            raise ValueError("nonfinite number")
        return result

    value = json.loads(source, object_pairs_hook=pairs, parse_float=finite, parse_constant=finite)
    if not isinstance(value, dict):
        raise ValueError("expected object")
    json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
    return value


def _registered(manager, server_id, server, *, events: EventEmitter, call_id: str | None):
    from eskit.ai.context import ContextToolBuilder, NativeContextLoader
    from eskit.ai.mcp_context import MCPContextLoader

    loader = MCPContextLoader({server_id: server}, manager, events=events, call_id=call_id)
    builder = ContextToolBuilder(NativeContextLoader({"commands": {}}), [loader])
    activation = builder.add_context(server["context"])
    return builder.get_context(), activation


def _tool_contract(definition):
    return {
        "name": definition.name,
        "description": definition.description,
        "input_schema": definition.input_schema,
        "output_schema": definition.output_schema,
        "annotations": (
            definition.annotations.model_dump(by_alias=True, exclude_none=True)
            if definition.annotations is not None else None
        ),
    }


def _diagnostics(disclosure, source, destination, message=None, external_error=None):
    if message is None and external_error is None:
        return None, None
    view = disclosure.disclose_payload(
        {"message": message, "external_error_message": external_error.message if external_error is not None else None},
        (source,), destination, surface="diagnostics",
    )
    data = view.data or {}
    message_view = data.get("message")
    error_view = data.get("external_error_message")
    if message is not None:
        message = message_view if type(message_view) is str else "MCP details withheld by data policy."
    if external_error is not None:
        external_error = replace(external_error, message=(
            error_view if type(error_view) is str else "External error details withheld by data policy."
        ))
    return message, external_error


def _call_outcome(invocation, disclosure, source, *, as_json):
    from eskit.ai.mcp_execution import MCPExecutionStatus
    from eskit.processing import ProcessingStatus

    execution = invocation.execution
    processing = invocation.processing
    accepted = processing is not None and processing.status is ProcessingStatus.ACCEPTED
    if execution.status is MCPExecutionStatus.CANCELED:
        exit_code = ExitCode.CANCELED
    elif execution.status is MCPExecutionStatus.SUCCESS and accepted:
        exit_code = ExitCode.SUCCESS
    else:
        exit_code = ExitCode.FAILURE
    destination = DisclosureDestination.CLI_RESULT if as_json else DisclosureDestination.CLI_TRANSCRIPT
    message, external_error = _diagnostics(disclosure, source, destination, execution.message, execution.external_error)
    diagnostic = message
    if processing and not accepted:
        diagnostic = processing.message or diagnostic
    if execution.status is MCPExecutionStatus.REMOTE_ERROR and not diagnostic:
        diagnostic = "The MCP tool reported an error."
    return exit_code, {
        "execution": {
            "status": execution.status.value,
            "server_id": execution.server_id,
            "tool_name": execution.remote_tool_name,
            "reason": execution.reason,
            "message": message,
            "invocation_attempts": execution.invocation_attempts,
            "permitted_requests": execution.permitted_requests,
            "cleanup_reason": execution.cleanup_reason,
            **({"external_error": {
                "code": external_error.code,
                "message": external_error.message,
            }} if external_error is not None else {}),
        },
        "processing": {
            "status": processing.status.value, "reason": processing.reason,
            "message": processing.message, "result": processing.data if accepted else None,
            **({"transformation": asdict(invocation.transformation)}
               if accepted and invocation.transformation is not None else {}),
        } if processing is not None else None,
    }, diagnostic


def _catalog_outcome(data, source, disclosure):
    view = disclosure.disclose_payload({"data": data}, (source,), DisclosureDestination.CLI_RESULT)
    if view.data is None or type(view.data.get("data")) is not type(data):
        return _failure("disclosure_failed", "MCP catalog disclosure failed.")
    return ExitCode.SUCCESS, {"data": view.data["data"]}, None


def _run_remote(
    args, servers, manager, submitted, *, policy_registry, selections, disclosure, lifecycle: ToolLifecycle, events: EventEmitter,
):
    from eskit.ai.context import ActivationStatus

    if args.mcp_command == "status":
        client = manager.connect(args.server)
        return ExitCode.SUCCESS, {"data": {
            "server": args.server, "connected": True, "protocol_version": client.protocol_version,
        }}, None

    call_id = lifecycle.call_id if args.mcp_command == "call" else None
    snapshot, activation = _registered(
        manager, args.server, servers[args.server], events=events, call_id=call_id,
    )
    if activation.status is not ActivationStatus.LOADED:
        message, _ = _diagnostics(
            disclosure, lifecycle.source,
            DisclosureDestination.CLI_RESULT if args.json else DisclosureDestination.CLI_TRANSCRIPT,
            activation.message,
        )
        return _failure(activation.reason or "discovery_failed", message or "MCP discovery failed.")

    names = {
        binding.remote_tool_name: generated
        for generated, binding in snapshot.bindings.items() if binding.server_id == args.server
    }
    if args.mcp_command == "tools":
        return _catalog_outcome(
            [{"name": name, "description": snapshot.mcp_definition(generated).description}
             for name, generated in names.items()],
            lifecycle.source, disclosure,
        )

    generated = names.get(args.tool)
    if generated is None:
        return _failure("tool_not_registered", "The requested MCP tool is not in the selected catalog.")
    if args.mcp_command == "show":
        return _catalog_outcome(
            _tool_contract(snapshot.mcp_definition(generated)), lifecycle.source, disclosure,
        )

    from eskit.ai.mcp_confirmation import confirm_mcp_invocation
    from eskit.ai.mcp_invocation import execute_and_process_mcp_tool

    if args.log_level is not None and not manager.get(args.server).supports_request_log_level:
        with suppress(OSError, ValueError):
            print("Remote log levels are unsupported by this MCP protocol. Collecting unsolicited logs.",
                  file=sys.stderr)
    lifecycle.tool_name = snapshot.bindings[generated].remote_tool_name
    invocation = execute_and_process_mcp_tool(
        snapshot, servers, manager, generated, submitted,
        confirm=lambda request: confirm_mcp_invocation(request, output=sys.stderr),
        disclosure_registry=policy_registry, disclosure_selections=selections, lifecycle=lifecycle, events=events,
        progress=args.progress,
    )
    if args.debug and invocation.execution.diagnostic is not None:
        from eskit.render.mcp import render_response_diagnostic

        _, error = _diagnostics(
            disclosure, lifecycle.source, DisclosureDestination.CLI_TRANSCRIPT,
            external_error=invocation.execution.external_error,
        )
        render_response_diagnostic(invocation.execution.diagnostic, error)
    return _call_outcome(invocation, disclosure, lifecycle.source, as_json=args.json)


def _failure(reason: str, message: str):
    return ExitCode.FAILURE, {"reason": reason, "message": message}, message


@contextmanager
def _suppress_sdk_details():
    # SDK diagnostics can contain malformed remote payloads. The CLI exposes
    # only its own classified errors and does not enable SDK debug output.
    loggers = [logging.getLogger(name) for name in ("mcp", "httpx2", "httpcore")]
    levels = [logger.level for logger in loggers]
    try:
        for logger in loggers:
            logger.setLevel(logging.CRITICAL + 1)
        yield
    finally:
        for logger, level in zip(loggers, levels):
            logger.setLevel(level)


def _prepare(args, policy_registry):
    from eskit.ai.context import NATIVE_CONTEXTS
    from eskit.data_policy import PolicyRegistry
    from eskit.error import ConfigError
    from eskit.utils.config import data_policy_selections, load_config, parse_mcp_servers

    if args.trace_protocol and not args.trace:
        return None, _failure("trace_required_for_protocol", "--trace-protocol requires --trace.")
    if args.trace_network and not args.trace:
        return None, _failure("trace_required_for_network", "--trace-network requires --trace.")
    if args.trace_logs and not args.trace:
        return None, _failure("trace_required_for_logs", "--trace-logs requires --trace.")

    submitted = None
    if args.mcp_command == "call":
        try:
            submitted = _arguments(args.args)
        except (ValueError, UnicodeError, RecursionError):
            return None, _failure("invalid_arguments_json", "Supply a JSON object with unique keys and finite values.")

    try:
        registry = policy_registry if policy_registry is not None else PolicyRegistry()
        config = load_config(args.config, policy_registry=registry)
        servers = parse_mcp_servers(config, NATIVE_CONTEXTS, policy_registry=registry)
        selections = data_policy_selections(config, registry)
    except ConfigError as error:
        return None, _failure("invalid_config", str(error))
    except (OSError, ValueError):
        return None, _failure("invalid_config", "ESKit configuration could not be read as JSON.")

    return (submitted, registry, servers, selections), None


def _run(args, submitted, registry, servers, selections, *, disclosure, lifecycle: ToolLifecycle, events: EventEmitter):
    from eskit.clients.mcp_client import MCPClientError
    from eskit.clients.mcp_client_manager import MCPClientManager

    if args.mcp_command == "list":
        return ExitCode.SUCCESS, {"data": [
            {"server": server_id, "enabled": server["enabled"]}
            for server_id, server in servers.items()
        ]}, None
    if args.server not in servers:
        return _failure("unknown_server", "The requested MCP server is not configured.")
    lifecycle.source = SourceRef(SourceKind.MCP_SERVER, args.server)
    if not servers[args.server]["enabled"]:
        return _failure("disabled_server", "The requested MCP server is disabled.")

    result = None
    call_id = lifecycle.call_id if args.mcp_command == "call" else None
    try:
        with _suppress_sdk_details(), MCPClientManager(
            servers, events=events, call_id=call_id,
            **({"trace_protocol": True} if args.trace_protocol else {}),
            **({"trace_network": True} if args.trace_network else {}),
            **({"collect_logs": True, "log_level": args.log_level}
               if args.show_logs or args.trace_logs or args.log_level is not None else {}),
        ) as manager:
            result = _run_remote(
                args, servers, manager, submitted, policy_registry=registry, selections=selections, disclosure=disclosure,
                lifecycle=lifecycle, events=events,
            )
    except MCPClientError as error:
        if result is None:
            message, _ = _diagnostics(
                disclosure, lifecycle.source,
                DisclosureDestination.CLI_RESULT if args.json else DisclosureDestination.CLI_TRANSCRIPT,
                str(error),
            )
            return _failure(error.reason, message)
        _, payload, diagnostic = result
        cleanup = "MCP session cleanup failed."
        return ExitCode.FAILURE, {**payload, "cleanup_reason": "client_cleanup_failed"}, (
            f"{diagnostic} {cleanup}" if diagnostic else cleanup
        )
    return result


def _render_outcome(code: ExitCode, payload: dict, diagnostic: str | None, *, as_json: bool) -> ExitCode:
    from eskit.render.mcp import render_cli_outcome

    status = {ExitCode.SUCCESS: "success", ExitCode.FAILURE: "failure", ExitCode.CANCELED: "canceled"}[code]
    render_cli_outcome(status, {"status": status, **payload}, as_json=as_json, diagnostic=diagnostic)
    return code


def cmd_mcp(args, *, policy_registry=None, bus: EventBus | None = None) -> ExitCode:
    prepared, failure = _prepare(args, policy_registry)
    if failure is not None:
        return _render_outcome(*failure, as_json=args.json)

    submitted, policies, servers, selections = prepared
    tracer = None
    log_listener = None
    progress_listener = None
    disclosure = EventDisclosure(
        registry=policies, selections=selections,
        sensitive_headers={SourceRef(SourceKind.MCP_SERVER, name): mcp_header_names(server)
                           for name, server in servers.items()},
    )
    if args.trace or args.progress or args.show_logs:
        from eskit.events.registry import EventRegistry

        if bus is None:
            bus = EventBus()
        registry = EventRegistry()
    if args.progress:
        from eskit.events.mcp_progress_listener import MCPProgressListener

        progress_listener = MCPProgressListener(sys.stderr if args.json else sys.stdout, registry, disclosure)
        bus.subscribe(progress_listener)

    if args.show_logs:
        from eskit.events.mcp_log_listener import MCPLogListener

        log_listener = MCPLogListener(sys.stderr if args.json else sys.stdout, registry, disclosure)
        bus.subscribe(log_listener)

    if args.trace:
        from eskit.events.ai_tracer import AITracer

        try:
            writer = AITracer(
                bus.flow_id, Path(args.trace_path) if args.trace_path else None,
                registry=registry, disclosure=disclosure,
            )
        except Exception:
            with suppress(OSError, ValueError):
                print("MCP trace initialization failed. Tracing disabled.", file=sys.stderr)
        else:
            from eskit.events.generated import (
                MCP_LOG_DROPPED, MCP_LOG_RECEIVED, MCP_PROTOCOL_CAPTURE_OMITTED,
                MCP_NETWORK_ERROR, MCP_NETWORK_REQUEST, MCP_NETWORK_RESPONSE,
                MCP_PROTOCOL_NOTIFICATION, MCP_PROTOCOL_REQUEST, MCP_PROTOCOL_RESPONSE,
            )

            excluded = set()
            if not args.trace_logs:
                excluded.update((MCP_LOG_DROPPED, MCP_LOG_RECEIVED))
            if not args.trace_network:
                excluded.update((MCP_NETWORK_REQUEST, MCP_NETWORK_RESPONSE, MCP_NETWORK_ERROR))
            if not args.trace_protocol:
                excluded.update((
                    MCP_PROTOCOL_REQUEST, MCP_PROTOCOL_RESPONSE, MCP_PROTOCOL_NOTIFICATION,
                    MCP_PROTOCOL_CAPTURE_OMITTED,
                ))

            def trace_selected(event):
                if event.type_id not in excluded:
                    writer(event)

            tracer = trace_selected
            bus.subscribe(tracer)

    events = EventEmitter(bus, isolate_listener_errors=True)
    try:
        outcome = _run(
            args, submitted, policies, servers, selections,
            disclosure=disclosure, lifecycle=ToolLifecycle(implementation="mcp"), events=events,
        )
    finally:
        if tracer is not None:
            bus.unsubscribe(tracer)
        if progress_listener is not None:
            bus.unsubscribe(progress_listener)
        if log_listener is not None:
            bus.unsubscribe(log_listener)

    return _render_outcome(*outcome, as_json=args.json)
