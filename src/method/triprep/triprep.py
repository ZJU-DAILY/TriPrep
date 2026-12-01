"""Task-profile-based Tri-Loop Collaboration with a physical execution scheduler."""

from config import (ConfigError, expect_keys, require_positive_int, require_reasoning_effort,
                    require_string, require_table)
from method.triprep.scheduler import ExecutionScheduler
from method.triprep.run_log import TriPrepRunLogger
from method.triprep.latency import summarize
from method.triprep.profile_graph import save_json


def validate_config(config):
    expect_keys(config, {"model", "profiler", "profiler_subagent", "synthesizer", "validator", "tools", "llm_retry", "scheduler", "ablation"}, "TriPrep config")
    model = require_table(config, "model", "model")
    expect_keys(model, {"name", "reasoning_effort", "context_limit_tokens", "tokenizer"}
                | ({"reasoning_context", "prompt_cache_key", "prompt_cache_options",
                    "max_tokens"} & model.keys()), "model")
    require_string(model, "name", "model.name")
    require_reasoning_effort(model, "reasoning_effort", "model.reasoning_effort")
    require_positive_int(model, "context_limit_tokens", "model.context_limit_tokens")
    if "max_tokens" in model:
        require_positive_int(model, "max_tokens", "model.max_tokens")
    require_string(model, "tokenizer", "model.tokenizer")
    if "reasoning_context" in model and require_string(model, "reasoning_context", "model.reasoning_context") not in {"auto", "current_turn", "all_turns"}:
        raise ConfigError("model.reasoning_context must be auto, current_turn or all_turns")
    if "prompt_cache_key" in model:
        require_string(model, "prompt_cache_key", "model.prompt_cache_key")
    if "prompt_cache_options" in model:
        cache = require_table(model, "prompt_cache_options", "model.prompt_cache_options")
        if not cache:
            raise ConfigError("model.prompt_cache_options must be a non-empty table")
    if model["tokenizer"] != "reported_usage" and (len(model["tokenizer"].split("/")) != 2 or any(p in {"", ".", ".."} or "\\" in p for p in model["tokenizer"].split("/"))):
        raise ConfigError("model.tokenizer must be a Hugging Face owner/model identifier or reported_usage")
    for role in ("profiler", "profiler_subagent", "synthesizer", "validator"):
        keys = {"reasoning_effort"} | ({"source_preview_rows"} if role == "profiler" else set()) | ({"max_steps", "max_parallel"} if role.endswith("_subagent") or role == "validator" else set())
        section = expect_keys(require_table(config, role, role), keys, role)
        require_reasoning_effort(section, "reasoning_effort", role + ".reasoning_effort")
        if role == "profiler":
            require_positive_int(section, "source_preview_rows", "profiler.source_preview_rows")
        if role.endswith("_subagent") or role == "validator":
            for key in ("max_steps", "max_parallel"):
                require_positive_int(section, key, role + "." + key)
    for section, keys in {
        "tools": {"source_timeout_ms", "test_timeout_ms", "pipeline_timeout_ms", "max_result_chars"},
        "llm_retry": {"max_attempts", "initial_backoff_ms"},
    }.items():
        data = expect_keys(require_table(config, section, section), keys, section)
        for key in keys:
            require_positive_int(data, key, f"{section}.{key}")
    scheduler = expect_keys(require_table(config, "scheduler", "scheduler"),
                            {"enabled", "concurrency", "prediction", "llm_workers", "execution_workers",
                             "max_idle_reminders"}, "scheduler")
    for key in ("enabled", "concurrency", "prediction"):
        if type(scheduler[key]) is not bool:
            raise ConfigError(f"scheduler.{key} must be boolean")
    for key in ("llm_workers", "execution_workers", "max_idle_reminders"):
        require_positive_int(scheduler, key, f"scheduler.{key}")
    ablation = expect_keys(require_table(config, "ablation", "ablation"),
                           {"without_profiler", "without_validator"}, "ablation")
    for key in ablation:
        if type(ablation[key]) is not bool:
            raise ConfigError(f"ablation.{key} must be boolean")


def triprep(task, client, config):
    logger = TriPrepRunLogger(task.log_dir(), metadata=dict(task_id=task.get()["task_id"], method="triprep",
                                                       model=config["model"]["name"], reasoning_effort=config["model"]["reasoning_effort"],
                                                       scheduler=config["scheduler"], ablation=config["ablation"]))
    logger.log_state("run_started", dict(task_id=task.get()["task_id"], scheduler=config["scheduler"], ablation=config["ablation"]))
    try:
        try:
            pipeline = ExecutionScheduler(task, client, config, logger).run()
        finally:
            save_json(task.log_dir() / "latency.json", summarize(logger.iter_records()))
        task.submit(pipeline)
        logger.log_state("submission_finished", dict(pipeline_path=str(pipeline)))
    finally:
        logger.close()
