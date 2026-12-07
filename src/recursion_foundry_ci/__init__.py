"""recursion-foundry-ci: fail-closed foundry harness engine for autonomous software factories."""

# Defined before submodule imports so client modules can derive shared
# constants (e.g. the default User-Agent in _http.py) from it without an
# initialization-order hazard.
__version__ = "0.2.0"

from recursion_foundry_ci.config import Config, ConfigError, load_config  # noqa: E402

__all__ = ["Config", "ConfigError", "load_config", "__version__"]
