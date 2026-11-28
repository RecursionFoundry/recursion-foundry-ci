"""recursion-foundry-ci: zero-dependency autonomous PR loop engine."""

from recursion_foundry_ci.config import Config, ConfigError, load_config

__all__ = ["Config", "ConfigError", "load_config", "__version__"]
__version__ = "0.1.0"
