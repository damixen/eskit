"""Normalize complete supported event payloads without invoking object serializers."""

from dataclasses import fields
from functools import cache
from math import isfinite
from types import MemberDescriptorType

from eskit.ai.response import LLMResponse, ToolCall
from eskit.ai.tool import ToolDefinition
from eskit.resource_type import ResourceType
from eskit.result import Argument, DataSource, ResourceTarget, Result, ResultCode


@cache
def _command_types() -> tuple[type, type]:
    # CLI imports the event consumers, so resolve these types at use time.
    from eskit.cli import CommandContext, RenderOptions

    return CommandContext, RenderOptions


@cache
def _provider_models():
    from anthropic import types as anthropic_types
    from anthropic._models import BaseModel as AnthropicModel
    from ollama import Message
    from pydantic import BaseModel

    # Exact classes exported by the installed SDK, not arbitrary model subclasses.
    models = tuple(
        cls for cls in vars(anthropic_types).values()
        if isinstance(cls, type) and issubclass(cls, AnthropicModel)
    )
    return (*models, Message, Message.ToolCall, Message.ToolCall.Function), vars(BaseModel)


def _declared_fields(value, cls) -> dict:
    names = tuple(field.name for field in fields(cls))
    if cls is _command_types()[1]:
        descriptors = {name: vars(cls)[name] for name in names}
        if any(type(descriptor) is not MemberDescriptorType for descriptor in descriptors.values()):
            raise ValueError("Unsupported event payload slot.")
        return {name: descriptor.__get__(value) for name, descriptor in descriptors.items()}
    stored = object.__getattribute__(value, "__dict__")
    if stored.keys() != set(names):
        raise ValueError("Unsupported state on an event payload object.")
    return stored


def _provider_fields(value, descriptors) -> dict:
    # Read Pydantic's stored public field and extra dictionaries directly.
    # Private SDK state and computed properties are outside the public model.
    stored = descriptors["__dict__"].__get__(value)
    extra = descriptors["__pydantic_extra__"].__get__(value)
    if extra is not None:
        if type(extra) is not dict or not stored.keys().isdisjoint(extra):
            raise ValueError("Invalid public provider model fields.")
        return {**stored, **extra}
    return stored


def _copy(value, *, normalize: bool):
    cls = type(value)
    if cls is str:
        value.encode("utf-8", errors="strict")
        return value
    if value is None or cls is bool or cls is int or (cls is float and isfinite(value)):
        return value
    if cls is list or (normalize and cls is tuple):
        return [_copy(item, normalize=normalize) for item in value]
    if cls is dict:
        if any(type(key) is not str for key in value):
            raise ValueError("Event payload keys must be strings.")
        return {_copy(key, normalize=normalize): _copy(item, normalize=normalize) for key, item in value.items()}
    if normalize:
        if cls is ResultCode:
            return object.__getattribute__(value, "_name_")
        if cls is ResourceType or cls is DataSource:
            return _copy(object.__getattribute__(value, "_value_"), normalize=True)
        if any(cls is candidate for candidate in (
            LLMResponse, ToolCall, ToolDefinition, Result, Argument, ResourceTarget, *_command_types(),
        )):
            return _copy(_declared_fields(value, cls), normalize=True)
        models, descriptors = _provider_models()
        if any(cls is model for model in models):
            return _copy(_provider_fields(value, descriptors), normalize=True)
    raise ValueError("Unsupported event payload value.")


def normalize_payload(data: dict) -> dict:
    if type(data) is not dict:
        raise ValueError("Event payload must be an object.")
    return _copy(data, normalize=True)


def copy_normalized_payload(data: dict) -> dict:
    """Copy policy output using only strict JSON primitives and containers."""
    if type(data) is not dict:
        raise ValueError("Event payload must be an object.")
    return _copy(data, normalize=False)
