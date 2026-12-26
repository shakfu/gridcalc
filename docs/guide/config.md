# Configuration

An optional `gridcalc.toml`, looked up in `$PWD` first and then `$XDG_CONFIG_HOME/gridcalc/` (default `~/.config/gridcalc/`):

```toml
sandbox = true             # AST validation of formulas + code blocks
width   = 12               # default column width: an integer, 4 to 40
format  = "G"              # default cell format: L R I G D $ % or *

[keys.grid]
next_sheet  = ["Tab", "F4"]
prev_sheet  = ["S-Tab", "F3"]
cursor_left = ["Left", "h"]
cursor_down = ["Down", "j"]
cursor_up   = ["Up", "k"]
cursor_right= ["Right", "l"]
```

An invalid `width` or `format` prints a warning and keeps the default. The codes are described in [Formatting](formatting.md).

A fuller annotated example ships in the repository as [`gridcalc.toml.example`](https://github.com/shakfu/gridcalc/blob/main/gridcalc.toml.example).

## Agent

`agent_provider` (`"openrouter"`, `"openai"`, `"anthropic"`, `"local"` or `"acp"`), `agent_model`, `agent_url` (for `"local"`) and `agent_command` (for `"acp"`) choose the agent behind the [agent panel](ask.md#set-up), until you choose another in the panel.

## Keybindings

Every TUI context (`grid`, `entry`, `visual`, `cmdline`, `search`) is rebindable. User bindings fire **before** the hardcoded fallback chain, so binding `Tab` to `next_sheet` replaces its default cursor-right meaning rather than racing it.

See [Keybindings](../keybindings.md) for the keyspec grammar (`Tab`, `S-Tab`, `C-x`, `C-Right`, `F3`, and so on), the action registry, and the combinations that are rejected.

## Sandboxing

`sandbox = true` (the default) enables AST validation of formulas and code blocks: dunder access, dangerous attributes and builtins, methods that write a file (`to_csv`, `tofile`, `savefig`, ...), and blocked imports are rejected before anything executes. Setting `sandbox = false`, or the environment variable `GRIDCALC_SANDBOX=0`, turns it off.

`sandbox`, `module_facades`, `editor`, `allowed_modules` and the `agent_*` settings are read only from the user config. A `$PWD/gridcalc.toml` that sets them is ignored for those keys, with a warning: launching in a directory is not consent to its security policy or commands.

`module_facades = true` (the default) hands `numpy` and the stdlib modules on the safe list to a workbook as facades: `np.array` and `np.linalg.solve` work, and unlisted names such as `np.lib`, `np.ma` or `np.load` raise `AttributeError`. Set `module_facades = false` to get the whole module. A whole module reaches every module it imported, including `os` and `subprocess`, so the trust prompt then lists it as unrestricted. With `sandbox = false` modules are whole regardless. The web view reads only the `agent_*` settings from the config, and always uses facades.

What the sandbox does and does not stop is in [Security](security.md).
