"""Configuration file loading for gridcalc.

Lookup order (first found wins, CWD overrides user config):
  1. ./gridcalc.toml
  2. $XDG_CONFIG_HOME/gridcalc/gridcalc.toml  (default: ~/.config/gridcalc/gridcalc.toml)

A CWD config is ignored for the keys in ``USER_ONLY_KEYS``. Starting gridcalc
in a directory is not consent to that directory's security policy or commands.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from gridcalc.keys import CONTEXTS, KNOWN_ACTIONS, ParsedKey, parse_keyspec

# `tomllib` is stdlib from 3.11; below that the `tomli` backport provides the
# same API and is pulled in by an environment marker. Written as a
# `sys.version_info` test rather than try/except because mypy evaluates it
# statically against `python_version` and checks only the matching branch,
# which a runtime ImportError cannot tell it.
if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

CONFIG_FILENAME = "gridcalc.toml"

# Number formats a workbook default can take; the same set `:gf` accepts.
FORMATS = "LRIGD$%*"

# `gridcalc.agent.PROVIDERS`, and an agent the user already has.
AGENT_PROVIDERS = ("openrouter", "openai", "anthropic", "local", "acp")

# `sandbox = false` disables the trust prompt; `editor` is a command `:e` runs;
# `module_facades = false` hands a workbook whole modules; `allowed_modules`
# imports modules, pandas whole, into a new workbook.
# `agent_*` say who receives the workbook text and the API key, or what program runs.
USER_ONLY_KEYS = (
    "sandbox",
    "editor",
    "module_facades",
    "allowed_modules",
    "agent_provider",
    "agent_model",
    "agent_url",
    "agent_command",
)

_KNOWN_KEYS = frozenset({*USER_ONLY_KEYS, "width", "format", "libs", "keys"})


@dataclass
class Config:
    editor: str = ""
    sandbox: bool = True
    module_facades: bool = True
    width: int = 0
    format: str = ""
    libs: list[str] = field(default_factory=list)
    allowed_modules: list[str] = field(default_factory=list)
    # The agent; an empty model or url is the provider's default. The
    # command starts the agent of the "acp" provider.
    agent_provider: str = "openrouter"
    agent_model: str = ""
    agent_url: str = ""
    agent_command: str = ""
    # User keybinding overrides, parsed but not yet resolved against a
    # live curses runtime. Shape: ``{context: {action: [ParsedKey, ...]}}``.
    # An empty list for an action explicitly unbinds it. Only contexts
    # in ``keys.CONTEXTS`` are kept; unknown contexts/actions/specs
    # produce ``warnings`` entries.
    keys: dict[str, dict[str, list[ParsedKey]]] = field(default_factory=dict)
    config_path: str = ""
    warnings: list[str] = field(default_factory=list)


def user_config_dir() -> Path:
    """Return the user-level config directory (XDG_CONFIG_HOME/gridcalc)."""
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg:
        return Path(xdg) / "gridcalc"
    return Path.home() / ".config" / "gridcalc"


def find_config() -> Path | None:
    """Find the first gridcalc.toml in the lookup order."""
    cwd_config = Path.cwd() / CONFIG_FILENAME
    if cwd_config.is_file():
        return cwd_config

    user_config = user_config_dir() / CONFIG_FILENAME
    if user_config.is_file():
        return user_config

    return None


def _is_cwd_config(path: Path) -> bool:
    """Whether ``path`` is the CWD config, and not also the user config."""
    p = path.resolve()
    user = (user_config_dir() / CONFIG_FILENAME).resolve()
    return p == (Path.cwd() / CONFIG_FILENAME).resolve() and p != user


def _parse_config(data: dict[str, Any]) -> Config:
    """Parse a TOML dict into a Config.

    Out-of-range or wrong-type values fall back to defaults; each fallback
    appends a human-readable note to ``cfg.warnings``. Unknown top-level
    keys are likewise warned about (typo guard).
    """
    cfg = Config()

    if "editor" in data:
        if isinstance(data["editor"], str):
            cfg.editor = data["editor"]
        else:
            cfg.warnings.append(f"editor: expected string, got {type(data['editor']).__name__}")

    if "sandbox" in data:
        if isinstance(data["sandbox"], bool):
            cfg.sandbox = data["sandbox"]
        else:
            cfg.warnings.append(f"sandbox: expected bool, got {type(data['sandbox']).__name__}")

    if "module_facades" in data:
        if isinstance(data["module_facades"], bool):
            cfg.module_facades = data["module_facades"]
        else:
            cfg.warnings.append(
                f"module_facades: expected bool, got {type(data['module_facades']).__name__}"
            )

    if "width" in data:
        w = data["width"]
        if not isinstance(w, int) or isinstance(w, bool):
            cfg.warnings.append(f"width: not an integer ({w!r}); using default")
        elif 4 <= w <= 40:
            cfg.width = w
        else:
            cfg.warnings.append(f"width: {w} out of range [4, 40]; using default")

    if "format" in data:
        v = data["format"]
        if isinstance(v, str) and len(v) == 1 and v.upper() in FORMATS:
            cfg.format = v.upper()
        else:
            cfg.warnings.append(f"format: expected one of {' '.join(FORMATS)}, got {v!r}")

    if "libs" in data:
        if isinstance(data["libs"], list):
            cfg.libs = [str(lib) for lib in data["libs"]]
        else:
            cfg.warnings.append(f"libs: expected list, got {type(data['libs']).__name__}")

    if "allowed_modules" in data:
        if isinstance(data["allowed_modules"], list):
            cfg.allowed_modules = [str(m) for m in data["allowed_modules"]]
        else:
            cfg.warnings.append(
                f"allowed_modules: expected list, got {type(data['allowed_modules']).__name__}"
            )

    if "agent_provider" in data:
        if data["agent_provider"] in AGENT_PROVIDERS:
            cfg.agent_provider = data["agent_provider"]
        else:
            cfg.warnings.append(
                f"agent_provider: expected one of {', '.join(AGENT_PROVIDERS)}, "
                f"got {data['agent_provider']!r}"
            )

    for key in ("agent_model", "agent_url", "agent_command"):
        if key in data:
            if isinstance(data[key], str):
                setattr(cfg, key, data[key])
            else:
                cfg.warnings.append(f"{key}: expected string, got {type(data[key]).__name__}")

    if "keys" in data:
        cfg.keys = _parse_keys_table(data["keys"], cfg.warnings)

    unknown = sorted(set(data.keys()) - _KNOWN_KEYS)
    for k in unknown:
        cfg.warnings.append(f"unknown key '{k}'")

    return cfg


def _parse_keys_table(raw: Any, warnings: list[str]) -> dict[str, dict[str, list[ParsedKey]]]:
    """Parse the ``[keys.<context>]`` table.

    Shape on disk::

        [keys.grid]
        next_sheet = ["Tab", "F4"]
        prev_sheet = ["S-Tab"]
        cursor_right = []        # explicit unbind

    Out-of-range or wrong-typed entries are dropped with a warning;
    valid entries pass through. An empty list is preserved verbatim
    (it is the unbind sentinel, consumed by ``keys.merge_user_keymap``).
    """
    out: dict[str, dict[str, list[ParsedKey]]] = {}
    if not isinstance(raw, dict):
        warnings.append(f"keys: expected table, got {type(raw).__name__}")
        return out

    for ctx, table in raw.items():
        if ctx not in CONTEXTS:
            warnings.append(f"keys.{ctx}: unknown context (valid: {sorted(CONTEXTS)})")
            continue
        if not isinstance(table, dict):
            warnings.append(f"keys.{ctx}: expected table, got {type(table).__name__}")
            continue
        ctx_out: dict[str, list[ParsedKey]] = {}
        for action, specs in table.items():
            if action not in KNOWN_ACTIONS[ctx]:
                warnings.append(
                    f"keys.{ctx}.{action}: unknown action "
                    f"(valid: {sorted(KNOWN_ACTIONS[ctx]) or '<none yet>'})"
                )
                continue
            if not isinstance(specs, list):
                warnings.append(
                    f"keys.{ctx}.{action}: expected list of key specs, got {type(specs).__name__}"
                )
                continue
            parsed: list[ParsedKey] = []
            for spec in specs:
                if not isinstance(spec, str):
                    warnings.append(
                        f"keys.{ctx}.{action}: expected string key spec, got {type(spec).__name__}"
                    )
                    continue
                pk, err = parse_keyspec(spec)
                if pk is None:
                    warnings.append(f"keys.{ctx}.{action}: {err}")
                    continue
                parsed.append(pk)
            # Preserve explicit empty list (unbind sentinel); skip a
            # list that became empty only because every entry was
            # invalid -- those already produced warnings, and
            # silently treating them as "unbind" would be surprising.
            if parsed or not specs:
                ctx_out[action] = parsed
        if ctx_out:
            out[ctx] = ctx_out
    return out


def load_config(path: Path | str | None = None) -> Config:
    """Load configuration from a TOML file.

    If path is None, uses the standard lookup order. On a parse error or
    missing file, returns a default Config (with the parse error reported
    via ``cfg.warnings`` and printed to stderr by the caller, if desired).
    """
    if path is None:
        resolved = find_config()
    else:
        resolved = Path(path) if not isinstance(path, Path) else path
        if not resolved.is_file():
            return Config()

    if resolved is None:
        return Config()

    try:
        with open(resolved, "rb") as f:
            data = tomllib.load(f)
    except OSError as exc:
        cfg = Config()
        cfg.config_path = str(resolved)
        cfg.warnings.append(f"could not read {resolved}: {exc}")
        return cfg
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        cfg = Config()
        cfg.config_path = str(resolved)
        cfg.warnings.append(f"TOML parse error in {resolved}: {exc}")
        return cfg

    dropped: list[str] = []
    if _is_cwd_config(resolved):
        dropped = [k for k in USER_ONLY_KEYS if k in data]
        for k in dropped:
            del data[k]
    cfg = _parse_config(data)
    cfg.config_path = str(resolved)
    for k in dropped:
        cfg.warnings.append(f"{k}: ignored in {resolved}; set it in the user config")
    return cfg


def emit_warnings(cfg: Config) -> None:
    """Print any config warnings to stderr. Call once after load_config."""
    for w in cfg.warnings:
        print(f"gridcalc: config warning: {w}", file=sys.stderr)
