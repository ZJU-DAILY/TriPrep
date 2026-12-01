"""Start the local multi-protocol LLM gateway."""

import sys
from pathlib import Path

from config import ConfigError, load_gateway_config
from llm_gateway.server import serve

GATEWAY_CONFIG_PATH = Path(__file__).resolve().parents[1] / "configs/gateway.toml"


def main() -> int:
    try:
        config = load_gateway_config(GATEWAY_CONFIG_PATH)
        serve(config)
    except (ConfigError, OSError) as exc:
        print(f"gateway: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
