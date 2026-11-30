"""recursion-foundry-ci: fail-closed foundry harness engine for autonomous software factories."""

from recursion_foundry_ci.config import Config, ConfigError, load_config

__all__ = ["Config", "ConfigError", "load_config", "__version__"]
__version__ = "0.1.0"
