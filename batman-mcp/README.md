# batman-mcp

An [MCP](https://modelcontextprotocol.io) server for **BATMAN**, runtime security for
machine-learning APIs. It lets an AI assistant investigate attacks on your models.

Ask things like:

- "What attacked my models in the last 24 hours?"
- "Why was request `req_...` blocked? Could it be a false positive?"
- "Is anyone rotating session ids on one API key?"
- "Write an incident report for this session."

## Set up

You need Python 3.10+ and a BATMAN account on a server that supports access tokens.

**1. Install**

```bash
pip install batman-mcp
```

**2. Create an access token**

```bash
batman-mcp token --base-url https://your-batman-api.example
```

It asks for your BATMAN login and prints a read-only token that lasts 90 days.

**3. Add the server to your MCP client**

Claude Code:

```bash
claude mcp add batman -e BATMAN_BASE_URL=https://your-batman-api.example -e BATMAN_ACCESS_TOKEN=bm_pat_... -- batman-mcp
```

Claude Desktop and most others, in the JSON configuration file:

```json
{
  "mcpServers": {
    "batman": {
      "command": "batman-mcp",
      "env": {
        "BATMAN_BASE_URL": "https://your-batman-api.example",
        "BATMAN_ACCESS_TOKEN": "bm_pat_..."
      }
    }
  }
}
```

If the client cannot find `batman-mcp`, use the full path to it.

## Tools

| Tool | What it does |
|---|---|
| `get_security_overview` | Traffic, actions and threats, compared with the previous period |
| `find_suspicious_activity` | Ranks sessions or API keys by flagged requests |
| `search_threats` | Filters flagged requests |
| `explain_threat` | Shows why one request was flagged |
| `investigate_session` | Totals and recent threats for one session |
| `list_models`, `list_api_keys`, `get_upstream` | Show your configuration |
| `analyze_input` | Runs detection on sample rows. Needs `BATMAN_API_KEY` |

There are also three prompts (`triage_threats`, `incident_report`, `protect_model`) and
a resource, `batman://policy`, that explains how decisions are made.

### Allowing changes

Changes are off by default. To turn them on, create a token with `--write` **and** set
`BATMAN_MCP_ALLOW_WRITES=1`. This adds `label_threat`, `create_project`,
`register_model`, `configure_upstream`, `test_upstream` and `revoke_api_key`.

Revoking a key or changing an upstream affects live traffic. Keep your client's approval
prompt switched on for those two.

## Settings

| Variable | Purpose |
|---|---|
| `BATMAN_BASE_URL` | BATMAN API URL. Required |
| `BATMAN_ACCESS_TOKEN` | `bm_pat_...` token. Required |
| `BATMAN_API_KEY` | `bm_live_...` key. Enables `analyze_input` |
| `BATMAN_MCP_ALLOW_WRITES` | Set to `1` to enable changes |

## Security

- The tools never show API keys or upstream credentials, and never ask for them. Create
  keys and enter credentials in the dashboard.
- Session ids and notes can be written by an attacker. They are cleaned and shortened,
  and the assistant is told to treat them as data. That lowers the risk of prompt
  injection but does not remove it, which is why changes are off by default.
- BATMAN does not store raw model inputs, so the assistant cannot see them.
- Detection data is sent to whichever AI model your client uses.

## License

MIT
