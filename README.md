# TriPrep: Towards Efficient Interactive Data Preparation via Multi-Agent Collaboration

[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

Official implementation of **TriPrep**, a multi-agent framework for interactive natural-language-driven automatic data preparation (NL-driven ADP).

<p align="center">
  <img src="assets/architecture.png" alt="Overview of TriPrep Architecture" width="100%">
</p>

## Overview

**TriPrep** decouples pipeline correctness from execution latency via a two-layer architecture:

- **Correctness-Oriented Logical Layer (`COLL`)**:
  - **Tri-Loop Collaboration**: Coordinates three role-specialized agents—**Profiler** (source inspection and interactive clarification), **Validator** (independent synthetic validation construction), and **Synthesizer** (pipeline synthesis and targeted repair)—through pairwise feedback loops around a shared DAG-structured **Task Profile**.
  - **Cross-Agent Integrity Control**: Regulates read/write access across descending integrity levels (Evidence $\lambda=2$, Task Profile $\lambda=1$, Validations & Pipeline $\lambda=0$) and isolates validation from synthesis to limit error propagation.
- **Latency-Optimized Physical Layer (`LOPL`)**:
  - **Progressive Inter-Agent Concurrency**: Publishes task profile edits as immutable snapshots so all three agents run concurrently and revise only dependency-affected artifacts.
  - **Predictive Execution**: Checkpoints execution state while awaiting user responses and advances isolated speculative branches for candidate clarification options, adopting matching branches immediately upon confirmation.

## Main Results on RADP

Summary of TriPrep performance across all 508 tasks of the **RADP** benchmark (at standardized 100 tokens/s LLM throughput):

| Backbone LLM | RADP (All, 508) ACC / Latency | RADP-P (255) ACC / Latency | RADP-E (89) ACC / Latency | RADP-A (164) ACC / Latency |
| --- | :---: | :---: | :---: | :---: |
| **GPT-6.1-Sol** | **98.23%** / 11.14 s | **97.25%** / 10.22 s | **97.75%** / 12.18 s | **100.00%** / 12.31 s |
| **GPT-6.1-Terra** | **94.69%** / 8.08 s | **91.76%** / 8.00 s | **95.51%** / 7.59 s | **98.78%** / 9.03 s |
| **Qwen-3.8-Flash** | **85.43%** / 85.70 s | **77.65%** / 86.26 s | **80.90%** / 73.97 s | **100.00%** / 102.15 s |

## RADP Benchmark

**RADP** (**R**equirement-**A**ware **D**ata **P**reparation) comprises 508 real-world data preparation tasks organized into three subsets:

| Subset | Source Benchmark | Cases | Avg. Source Tables | Avg. Target Tables |
| --- | --- | ---: | ---: | ---: |
| **RADP-P** | PrepBench | 255 | 2.60 | 1.30 |
| **RADP-E** | ELT-Bench | 89 | 7.18 | 1.90 |
| **RADP-A** | Auto-Pipeline | 164 | 2.62 | 1.00 |
| **RADP (All)** | — | **508** | **3.41** | **1.31** |

Because the full source tables total ~15.3 GiB (~16.4 GB), RADP is distributed separately rather than committed directly to Git:

- **Download RADP**: [`RADP.tar.gz` (Google Drive, 3.33 GiB)](https://drive.google.com/file/d/1EiQ_ELLB7yFJwJPYFlYh4_AFZnlkwl8p)
- **SHA-256**: `90df59d74a22080c074d9d51491493c6910c534ad1751a21e84932078517c1d3`

Extract `RADP.tar.gz` into `src/` so the cases reside under `src/cases/` (see [`src/cases/README.md`](src/cases/README.md) for CLI download and layout details):

```bash
tar -xzf /path/to/RADP.tar.gz -C src
```

## Installation

### Prerequisites

- **OS**: Linux (tested on Ubuntu 22.04/24.04), macOS, or Windows
- **Python**: 3.11+
- **Git**: required on `PATH` for immutable Task Profile snapshot versioning (`git --version`)

### Setup

```bash
# Ubuntu / Debian (if git is not installed)
sudo apt-get update && sudo apt-get install -y git

# Clone the repository
git clone https://github.com/ZJU-DAILY/TriPrep.git
cd TriPrep

# Create environment and install Python dependencies
conda create -n triprep python=3.11 -y
conda activate triprep
pip install -r requirements.txt
```

## Configuration

### 1. Configure the Local LLM Gateway

Copy the gateway template and enter your API key(s):

```bash
cp configs/gateway.example.toml configs/gateway.toml
```

Edit `configs/gateway.toml` to configure one or more upstreams. Built-in providers (`openai`, `openrouter`, `anthropic`, `deepseek`, `bailian`, `ollama`) use standard public base URLs; you can also define any custom OpenAI-compatible upstream by specifying `base_url` and `protocol` (`chat_completions`, `responses`, or `anthropic_messages`).

> **Note:** `configs/gateway.toml` is ignored by `.gitignore` so API keys are never committed.

### 2. Reference Experiment Configuration

Model identifiers follow the `<upstream>:<model>` format matching `configs/gateway.toml`:

- `configs/triprep/config.toml`: Shared gateway URL, batch name, case parallelism, user simulator model/timing parameters, and per-case timeout (`task_timeout_ms`).
- `configs/triprep/triprep.toml`: Backbone model, per-agent settings, tool limits, `LOPL` scheduler switches (`concurrency`, `prediction`), and `COLL` ablation switches (`without_profiler`, `without_validator`).

The default reference configuration pairs `openai:gpt-6.1-sol` (method backbone in `configs/triprep/triprep.toml`) with `openrouter:gemini-3.8-flash` (user simulator in `configs/triprep/config.toml`). If you use a single provider, update both model fields to match your configured upstream.

> **Note on user response timing:** During live runs, the user simulator returns immediately after model generation and logs every question, option list, and answer in `events.jsonl`. `result/<batch_name>/report.md` reports live wall-clock interaction latency and end-to-end time; `[simulator.timing]` (`reading_wpm`, `typing_wpm`, `thinking_ms`, `option_select_ms`) configures the standardized human response-time formula implemented in `src/simulator/timing.py` for post-hoc timing analysis on recorded logs.

## Usage

### 1. Start the Local Gateway

In one terminal:

```bash
python src/gateway.py
```

The gateway listens on `127.0.0.1:8765` by default and handles concurrency limiting, speculative request cancellation, and upstream protocol adaptation.

### 2. Run TriPrep

In another terminal:

```bash
# Run TriPrep on specific cases
python src/experiment.py --config-dir configs/triprep --case 0001 0002

# Run TriPrep on the full RADP benchmark
python src/experiment.py --config-dir configs/triprep
```

### 3. Two-Stage Execution & Resumption

Pipeline generation and checklist evaluation can be run together (default) or separately:

```bash
# Stage 1: generate pipelines only (requires gateway)
python src/experiment.py --config-dir configs/triprep --stage generate

# Stage 2: execute and evaluate saved pipelines against RADP checklists (no LLM calls)
python src/experiment.py --config-dir configs/triprep --stage evaluate

# Re-evaluate previously generated pipelines
python src/experiment.py --config-dir configs/triprep --stage evaluate --reevaluate
```

Re-running the same command automatically reuses completed `PASS`/`FAIL` cases in `result/<batch_name>/` and resumes only unfinished cases. Summary metrics and per-case check results are written to `result/<batch_name>/report.md` and `result/<batch_name>/case_details.md`.

### 4. Ablation Switches

To run the `COLL` and `LOPL` ablations from the paper, toggle the corresponding flags in `configs/triprep/triprep.toml` (and set a distinct `batch_name` in `configs/triprep/config.toml`):

- **w/o Profiler**: `[ablation] without_profiler = true`
- **w/o Validator**: `[ablation] without_validator = true`
- **w/o concurrency**: `[scheduler] concurrency = false`
- **w/o prediction**: `[scheduler] prediction = false`

## Repository Structure

```text
TriPrep/
├── assets/
│   └── architecture.png            # Two-layer architecture diagram (COLL + LOPL)
├── configs/
│   ├── gateway.example.toml        # Sanitized LLM gateway configuration template
│   └── triprep/                    # Reference TriPrep configuration
│       ├── config.toml
│       └── triprep.toml
├── src/
│   ├── gateway.py                  # Local multi-protocol LLM gateway entry point
│   ├── experiment.py               # Experiment runner CLI entry point
│   ├── config.py                   # Configuration parser and validator
│   ├── cases/                      # Place downloaded RADP benchmark cases here
│   ├── method/
│   │   ├── registry.py             # Method registry (TriPrep)
│   │   └── triprep/                # TriPrep implementation (COLL + LOPL + prompts)
│   ├── runtime/                    # Case runner, batch state, process tree, progress UI
│   ├── simulator/                  # Interactive user simulator backed by user profiles
│   ├── evaluator/                  # Executable checklist evaluator and report writer
│   ├── llm_client/                 # Shared LLM client with call logging and request cancellation
│   └── llm_gateway/                # Chat Completions / Responses / Messages gateway
├── requirements.txt
├── LICENSE
└── README.md
```

## License

This repository is released under the [MIT License](LICENSE).
