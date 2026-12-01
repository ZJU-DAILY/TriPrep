"""Read and validate experiment and gateway configuration files."""

from __future__ import annotations

import math
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any


class ConfigError(ValueError):
    """Raised when a configuration file is missing or invalid."""


BUILTIN_UPSTREAM_BASE_URLS = {
    "openai": "https://api.openai.com/v1",
    "openrouter": "https://openrouter.ai/api/v1",
    "anthropic": "https://api.anthropic.com/v1",
    "deepseek": "https://api.deepseek.com",
    "bailian": "https://dashscope.aliyuncs.com/compatible-mode/v1",
    "ollama": "http://127.0.0.1:11434/v1",
}
UPSTREAM_PROTOCOLS = {"chat_completions", "responses", "anthropic_messages"}


def load_toml(path: str | Path) -> dict[str, Any]:
    """Read one TOML file without merging it with any other source."""

    config_path = Path(path)
    if not config_path.is_file():
        raise ConfigError(f"config file not found: {config_path}")
    try:
        with config_path.open("rb") as handle:
            data = tomllib.load(handle)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"invalid TOML in {config_path}: {exc}") from exc
    return data


def expect_keys(data: Any, expected: set[str], label: str) -> dict[str, Any]:
    """Require one table to contain exactly the declared fields."""

    if not isinstance(data, dict):
        raise ConfigError(f"{label} must be a table")
    missing = sorted(expected - set(data))
    unknown = sorted(set(data) - expected)
    if missing:
        raise ConfigError(f"{label} is missing field(s): {', '.join(missing)}")
    if unknown:
        raise ConfigError(f"{label} has unknown field(s): {', '.join(unknown)}")
    return data


def require_table(data: dict[str, Any], key: str, label: str) -> dict[str, Any]:
    value = data.get(key)
    if not isinstance(value, dict):
        raise ConfigError(f"{label} must be a table")
    return value


def require_string(data: dict[str, Any], key: str, label: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{label} must be a non-empty string")
    return value


def require_reasoning_effort(data: dict[str, Any], key: str, label: str) -> str:
    """Accept a non-empty effort, or empty string to omit the request field."""

    value = data.get(key)
    if not isinstance(value, str):
        raise ConfigError(f"{label} must be a string")
    if value != "" and not value.strip():
        raise ConfigError(
            f"{label} must be empty or a non-whitespace effort value"
        )
    return value


def require_positive_int(data: dict[str, Any], key: str, label: str) -> int:
    value = data.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ConfigError(f"{label} must be a positive integer")
    return value


def require_positive_number(data: dict[str, Any], key: str, label: str) -> float:
    value = data.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"{label} must be a positive number")
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise ConfigError(f"{label} must be a positive number")
    return number


def load_shared_config(path: str | Path) -> dict[str, Any]:
    """Read and strictly validate the shared experiment configuration."""

    data = expect_keys(
        load_toml(path),
        {"llm", "experiment", "simulator", "timeouts"},
        "shared config",
    )

    llm = expect_keys(
        require_table(data, "llm", "llm"),
        {"base_url", "api_key"},
        "llm",
    )
    base_url = require_string(llm, "base_url", "llm.base_url")
    if not base_url.startswith(("http://", "https://")):
        raise ConfigError("llm.base_url must start with http:// or https://")
    require_string(llm, "api_key", "llm.api_key")

    experiment = expect_keys(
        require_table(data, "experiment", "experiment"),
        {"batch_name", "max_parallel_cases"},
        "experiment",
    )
    batch_name = require_string(experiment, "batch_name", "experiment.batch_name")
    if (
        batch_name != batch_name.strip()
        or batch_name in {".", ".."}
        or len(batch_name.encode("utf-16-le")) // 2 > 255
        or re.search(r'[<>:"/\\|?*\x00-\x1f]', batch_name)
        or batch_name.endswith((".", " "))
        or re.fullmatch(
            r"(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|COM[1-9¹²³]|LPT[1-9¹²³])(?:\..*)?",
            batch_name,
            re.I,
        )
    ):
        raise ConfigError("experiment.batch_name must be a valid single directory name")
    require_positive_int(
        experiment,
        "max_parallel_cases",
        "experiment.max_parallel_cases",
    )

    simulator = require_table(data, "simulator", "simulator")
    simulator = expect_keys(
        simulator,
        {"model", "reasoning_effort", "timing"} | ({"max_attempts"} & simulator.keys()),
        "simulator",
    )
    if "max_attempts" in simulator:
        require_positive_int(simulator, "max_attempts", "simulator.max_attempts")
    require_string(simulator, "model", "simulator.model")
    require_reasoning_effort(
        simulator,
        "reasoning_effort",
        "simulator.reasoning_effort",
    )
    timing = expect_keys(
        require_table(simulator, "timing", "simulator.timing"),
        {"reading_wpm", "typing_wpm", "thinking_ms", "option_select_ms"},
        "simulator.timing",
    )
    for key in ("reading_wpm", "typing_wpm"):
        require_positive_number(timing, key, f"simulator.timing.{key}")
    for key in ("thinking_ms", "option_select_ms"):
        require_positive_int(timing, key, f"simulator.timing.{key}")

    timeouts = expect_keys(
        require_table(data, "timeouts", "timeouts"),
        {"task_timeout_ms"},
        "timeouts",
    )
    require_positive_int(timeouts, "task_timeout_ms", "timeouts.task_timeout_ms")

    return data


@dataclass(frozen=True)
class UpstreamConfig:
    """One configured upstream endpoint and the models it serves."""

    name: str
    base_url: str
    protocol: str
    api_key: str
    timeout_seconds: float
    models: tuple[str, ...]
    aliases: dict[str, str]
    user_agent: str | None


@dataclass(frozen=True)
class GatewayConfig:
    host: str
    port: int
    max_concurrent_requests: int
    upstreams: tuple[UpstreamConfig, ...]

    @property
    def models(self) -> tuple[str, ...]:
        names: list[str] = []
        for upstream in self.upstreams:
            names.extend(f"{upstream.name}:{model}" for model in upstream.models)
            names.extend(f"{upstream.name}:{alias}" for alias in upstream.aliases)
        return tuple(names)

    def resolve_model(self, model: str) -> tuple[UpstreamConfig, str]:
        upstream_name, separator, upstream_model = model.partition(":")
        if not separator or not upstream_name or not upstream_model:
            raise KeyError(model)
        for upstream in self.upstreams:
            if upstream.name != upstream_name:
                continue
            if upstream_model in upstream.aliases:
                return upstream, upstream.aliases[upstream_model]
            if upstream_model in upstream.models:
                return upstream, upstream_model
            break
        raise KeyError(model)


def _parse_upstream_models(raw: Any, label: str) -> tuple[str, ...]:
    if not isinstance(raw, list) or not raw:
        raise ConfigError(f"{label} must be a non-empty array")
    if any(not isinstance(name, str) or not name.strip() for name in raw):
        raise ConfigError(f"{label} must contain non-empty strings")
    if len(raw) != len(set(raw)):
        raise ConfigError(f"{label} must not contain duplicates")
    return tuple(raw)


def _parse_aliases(raw: Any, label: str, models: tuple[str, ...]) -> dict[str, str]:
    if not isinstance(raw, dict):
        raise ConfigError(f"{label} must be a table")
    aliases: dict[str, str] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not key.strip():
            raise ConfigError(f"{label} keys must be non-empty strings")
        if not isinstance(value, str) or not value.strip():
            raise ConfigError(f"{label}.{key} must be a non-empty string")
        if key in models:
            raise ConfigError(f"{label}.{key} duplicates a model name")
        if key == value:
            raise ConfigError(f"{label}.{key} must differ from its target")
        if value not in models:
            raise ConfigError(
                f"{label}.{key} target {value!r} is not in this upstream's models"
            )
        aliases[key] = value
    return aliases


def _parse_upstream(name: str, raw: Any) -> UpstreamConfig:
    label = f"upstreams.{name}"
    if not isinstance(raw, dict):
        raise ConfigError(f"{label} must be a table")
    default_base_url = BUILTIN_UPSTREAM_BASE_URLS.get(name)
    allowed = {
        "base_url",
        "protocol",
        "api_key",
        "timeout_seconds",
        "models",
        "aliases",
        "user_agent",
    }
    required = {"protocol", "api_key", "timeout_seconds", "models"}
    if default_base_url is None:
        required.add("base_url")

    missing = sorted(required - set(raw))
    unknown = sorted(set(raw) - allowed)
    if missing:
        raise ConfigError(f"{label} is missing field(s): {', '.join(missing)}")
    if unknown:
        raise ConfigError(f"{label} has unknown field(s): {', '.join(unknown)}")

    if "base_url" in raw:
        base_url = require_string(raw, "base_url", f"{label}.base_url").rstrip("/")
    else:
        assert default_base_url is not None
        base_url = default_base_url.rstrip("/")
    if not base_url.startswith(("http://", "https://")):
        raise ConfigError(f"{label}.base_url must start with http:// or https://")

    protocol = require_string(raw, "protocol", f"{label}.protocol")
    if protocol not in UPSTREAM_PROTOCOLS:
        allowed_protocols = ", ".join(sorted(UPSTREAM_PROTOCOLS))
        raise ConfigError(
            f"{label}.protocol must be one of: {allowed_protocols}"
        )

    user_agent: str | None = None
    if "user_agent" in raw:
        user_agent = require_string(raw, "user_agent", f"{label}.user_agent")

    models = _parse_upstream_models(raw["models"], f"{label}.models")
    aliases = (
        _parse_aliases(raw["aliases"], f"{label}.aliases", models)
        if "aliases" in raw
        else {}
    )

    return UpstreamConfig(
        name=name,
        base_url=base_url,
        protocol=protocol,
        api_key=require_string(raw, "api_key", f"{label}.api_key"),
        timeout_seconds=require_positive_number(
            raw,
            "timeout_seconds",
            f"{label}.timeout_seconds",
        ),
        models=models,
        aliases=aliases,
        user_agent=user_agent,
    )


def load_gateway_config(path: str | Path) -> GatewayConfig:
    """Read and strictly validate the gateway configuration."""

    data = expect_keys(
        load_toml(path),
        {"listen", "upstreams"},
        "gateway config",
    )
    listen = expect_keys(
        require_table(data, "listen", "listen"),
        {"host", "port", "max_concurrent_requests"},
        "listen",
    )
    upstreams_table = require_table(data, "upstreams", "upstreams")
    if not upstreams_table:
        raise ConfigError("upstreams must contain at least one upstream")

    port = require_positive_int(listen, "port", "listen.port")
    if port > 65535:
        raise ConfigError("listen.port must not exceed 65535")

    upstreams = tuple(
        _parse_upstream(name, raw) for name, raw in upstreams_table.items()
    )
    return GatewayConfig(
        host=require_string(listen, "host", "listen.host"),
        port=port,
        max_concurrent_requests=require_positive_int(
            listen, "max_concurrent_requests", "listen.max_concurrent_requests"
        ),
        upstreams=upstreams,
    )
