# Ask an agent

Ask an AI model to read or change the open workbook, or to write and run an optimization model, from a panel beside the grid.

- **Desktop app:** **Data > Ask an Agent**, or `Ask an agent` in the Ctrl-K palette.
- **Terminal:** `:ask`, or `:ask <message>`.

Two kinds of agent can answer:

- **gridcalc's own**, on a model from OpenRouter, OpenAI, Anthropic or your own server. It has gridcalc's tools only.
- **One you already have**, such as Claude Code or opencode, over the [Agent Client Protocol](https://agentclientprotocol.com) (ACP). It keeps its own tools.

To work the other way round, from the agent's own window, see [AI agents (MCP)](mcp.md).

gridcalc's own agent is the safer default. Use your own to work on an existing subscription, or when the task also needs your files.

For example:

```
:ask build a 5-year loan schedule for 250,000 at 4.5%, with the inputs in B1:B3
:ask why is D14 an error?
:ask write a model that picks the cheapest supplier for each part, and run it
```

In a sheet it builds, the agent is told to:

- give each input its own labelled cell;
- make headings bold, and format money, percentages and dates;
- fit the columns.

Ask for another style if you want one.

## Set up

Choose a provider:

| `agent_provider` | Needs | Default model |
|---|---|---|
| `"openrouter"` (default) | `OPENROUTER_API_KEY` | `anthropic/claude-haiku-5.5` |
| `"openai"` | `pip install 'gridcalc[extras]'` and `OPENAI_API_KEY` | `gpt-6-luna` |
| `"anthropic"` | `pip install 'gridcalc[extras]'` and `ANTHROPIC_API_KEY`, or a sign-in | `claude-haiku-5-5` |
| `"local"` | A server that offers OpenAI chat completions | the server's, if it accepts `default` |
| `"acp"` | `agent_command` | the agent's own |

Put a key in the environment before starting gridcalc, which does not store it:

```sh
export OPENROUTER_API_KEY=...
```

### Change the provider or model

- **Desktop app:** at the top of the panel. In a conversation, press **New** first. An empty model field uses the default.
- **Terminal:** `:provider <name> [model]`. It starts a new conversation if it changes anything. Without a model it uses the last one chosen for that provider; `default` returns to the default.

```
:provider openai
:provider anthropic claude-sonnet-5-6
```

gridcalc suggests the provider's models: in the desktop app as you type in the model field, in the terminal with Tab after `:provider openai `. It asks the provider the first time you do so in a session. Any other name can still be typed.

- **OpenRouter:** only models that can use tools, which the agent needs.
- **OpenAI and local servers:** all their models, including those that cannot use tools.
- **ACP:** what the agent offers, once it has answered a message.

`:model` is a different command: it edits the sheet's [optimization model](models.md).

gridcalc remembers the choice for later sessions, with the last model chosen for each provider. It is kept in `~/.local/state/gridcalc/ask.json`, or under `$XDG_STATE_HOME`.

The user config, `~/.config/gridcalc/gridcalc.toml`, sets what is used before you choose:

```toml
agent_provider = "anthropic"
agent_model    = "claude-sonnet-5-6"
```

Changing `agent_provider` or `agent_model` there discards the remembered choices. `agent_model` and `agent_url` apply only to the provider in the config.

These settings are ignored in a `gridcalc.toml` in the current directory, since they decide what runs and who receives the workbook's text.

### Anthropic sign-in

Instead of a key, the `anthropic` package can use a browser sign-in:

```sh
ant auth login   # or set ANTHROPIC_API_KEY, ant CLI: https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart
```

### A server of your own

For example llama.cpp or Ollama:

```toml
agent_provider = "local"
agent_url      = "http://localhost:11434/v1"   # default: http://localhost:8080/v1
agent_model    = "name-the-server-uses"
```

A server that needs a key reads it from `LOCAL_API_KEY`.

### An agent you already have

`agent_command` is the command that starts the agent as an ACP server:

```toml
agent_provider = "acp"
agent_command  = "opencode acp"
```

| Agent | Command | Checked with |
|---|---|---|
| [opencode](https://opencode.ai) | `opencode acp` | 2.6.7 |
| Claude Code | `claude-agent-acp`, from `npm install -g @agentclientprotocol/claude-agent-acp` | 0.119.2 |

- Once `agent_command` is set, `:provider acp` also switches to it, and `:provider acp <model>` picks one of its models.
- Sign in to the agent in a terminal first. The panel cannot do it.
- gridcalc gives the agent its tools for this workbook. You need no MCP setup or **Agent access** setting.
- **The agent can use its own tools, such as a shell, without asking you.** gridcalc cannot prevent it. Text in a workbook could direct it, so set the agent's own permissions first.
- When the agent does ask, the panel shows the request. You can allow it once or refuse.
- It starts in an empty temporary folder. Files it makes there are kept.
- Not available on Windows yet.

### Which model

Small models often fail. See the [comparison](https://github.com/shakfu/gridcalc/blob/main/docs/dev/builtin-agent.md#which-models-can-use-it).

## What it can do

- **Your messages, the selected range's address and the cells the agent reads go to the provider.** The panel names it.
- The agent edits the open workbook. gridcalc's tools cannot save it, open files or run commands. An ACP agent's own tools can.
- One undo takes back a whole turn. If you edit during a turn, your edits keep their own undo steps.
- If a cell changed after the agent read the workbook, its edit is refused, and it must look again.
- Each new model text is shown to you before it runs. An unanswered question is a refusal after two minutes.
- A PYTHON-mode workbook cannot be used, since its formulas are code.
- Opening another workbook ends the conversation. Conversations are not saved.

An optimal status shows only that the model as written was solved. Ask the agent to list its constraints and compare them with your problem.

## Stop

Stop ends the reply and any running model. Another tool finishes first. Edits already made stay; undo takes them back.

When a provider limits requests, gridcalc's own agent waits as long as the provider asks, up to two minutes, or retries for about one minute. The panel says so.

A turn of gridcalc's own agent also ends after 100 tool calls, or when the model makes the same call five times. An ACP agent that does not stop within five seconds is ended; the next message starts it again, without the earlier conversation.

The panel shows the cost when the provider reports it. OpenAI and Anthropic do not.

## Terminal keys

| Key | Action |
|---|---|
| Enter | Send |
| Esc | Return to the grid; the agent keeps working. `:ask` returns to the panel |
| Ctrl-C | Stop the agent; when it is idle, close the panel |
| Ctrl-N | New conversation |
| Ctrl-U | Clear the message |
| Up, Down, PgUp, PgDn | Scroll |

`:cancel` stops the agent from the grid. The first `:ask <message>` waits for Enter, so that you see where messages go; later ones are sent at once. While you type in a cell or answer a prompt, the agent waits to edit.

The panel takes two fifths of the screen, or all of it below 68 columns.
