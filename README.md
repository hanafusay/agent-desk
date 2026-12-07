# decision-inbox

A local web app that collects the decisions your AI agents need from you in one queue.
Agents register a card over HTTP. You pick an option on your PC or phone.
Five seconds later the decision goes back to the agent that asked.

The app uses only the Python standard library and stores cards in SQLite.
It listens on the loopback address only.
The UI is in Japanese.

## Why

When several agents work in parallel, each one stops and asks in its own chat.
Questions get buried, and you answer the same kind of question in different places.
decision-inbox gives every agent the same card format and gives you one list to work through.

## Run

Python 3.10 or later is required. There are no dependencies to install.

```sh
python3 serve.py
```

Open http://127.0.0.1:18780/.
Binding to anything other than `127.0.0.1`, `localhost` or `::1` is refused at startup.

To use the queue from your phone, publish the port inside your private network instead of binding to another address.
With Tailscale, for example:

```sh
tailscale serve --bg --https=18780 http://127.0.0.1:18780
```

Add the host name you open it with to `DECISION_INBOX_ALLOWED_HOSTS`, without scheme or port, for example `my-mac.example.ts.net`.
The startup log lists the accepted host names.

| Environment variable | Default | Meaning |
|---|---|---|
| `HOST` | `127.0.0.1` | Bind address (loopback only) |
| `PORT` | `18780` | Bind port |
| `DECISION_INBOX_DB` | `~/.local/state/decision-inbox/decision_inbox.sqlite3` | SQLite file |
| `DECISION_INBOX_GRACE_SECONDS` | `5.0` | Undo window before a decision is sent |
| `DECISION_INBOX_DELIVERY_MODE` | `live` | `live` sends replies. `dry-run` (or `mock`) skips `t3` and `tmux` replies and the issue hook. `file` replies are still written |
| `DECISION_INBOX_ALLOWED_HOSTS` | unset | Comma-separated host names accepted in addition to the loopback names |
| `DECISION_INBOX_ISSUE_HOOK` | unset | Command to run after a reply for cards that carry `issue_id` |
| `DECISION_INBOX_ISSUE_LABEL` | `Issue` | Name shown in the UI for the linked issue |
| `T3_BIN` | `t3` | `t3` CLI used for `reply_to.kind = "t3"` |
| `DECISION_INBOX_QUIET` | unset | `1` turns off request logs |

Keep your own settings outside this repository, for example in the environment of the service manager that starts `serve.py`.

## Security

There is no authentication. Anyone who can reach the port can read every card and decide on it.
If you publish the port inside a private network, everyone on that network gets the same access.
Requests whose `Host` header is not a loopback name or a name in `DECISION_INBOX_ALLOWED_HOSTS` are refused, which blocks DNS rebinding.
Writes that carry an `Origin` header are accepted only when the origin matches the `Host` header, so pages served by other sites or other ports cannot decide on cards.
Requests without an `Origin` header, such as those from `curl` or the CLI, are accepted.
Links whose scheme can run script (`javascript:`, `data:`, `vbscript:`) are shown as text.
A `file` reply writes to whatever path the registering agent names.
Run it only on a machine and network where you trust every user and every agent.

## Register a card

```sh
curl -X PUT http://127.0.0.1:18780/api/cards/release-date \
  -H 'Content-Type: application/json' \
  -d @card.json
```

```json
{
  "project": "Example App",
  "context": "The weekly release is paused until the login bug fix is merged.",
  "recommendation": "Merge the fix first and resume the release on 2026-12-10.",
  "issues": [
    {
      "question": "When should the weekly release resume?",
      "recommendation": "2026-12-10",
      "sub_issues": ["The fix is verified by 2026-12-09"]
    }
  ],
  "options": [
    {"id": "approve", "label": "As recommended", "effect": "Merge the fix and resume on 2026-12-10"},
    {"id": "hold", "label": "Hold", "effect": "Stop and wait for further instructions"}
  ],
  "deadline": "2026-12-10",
  "priority": "high",
  "sources": [{"label": "Bug report", "url": "https://example.com/issues/42"}],
  "reply_to": {"kind": "t3", "thread_id": "your-thread-id"},
  "created_by": "release-agent"
}
```

| Field | Required | Meaning |
|---|---|---|
| `project` | yes | Product or project name |
| `context` | yes | What this is about, in words the decider knows |
| `recommendation` | yes | The agent's conclusion and the reason |
| `issues[]` | yes | The question, with an optional `recommendation`, `sub_issues[]` and `options[]` |
| `options[]` | yes | `{id, label, effect}`. `effect` says what the agent does after this choice |
| `reply_to` | yes | Where the decision goes. See below |
| `created_by` | yes | Name of the agent that registered the card |
| `title` | no | Defaults to the first sentence of `context` |
| `deadline` | no | `YYYY-MM-DD` |
| `priority` | no | `high` or `normal` |
| `sources[]` | no | URL strings or `{label, url}` |
| `outbound[]` | no | `{channel, to, body}` for anything that will be sent to a third party. The decider must confirm the full text |
| `issue_id`, `issue_url` | no | A linked ticket. `issue_url` is shown as a link, and `issue_id` is passed to the issue hook |

Every card also gets a last option, `__other__`, which requires a note.
A `PUT` with the same key replaces the card and reopens it, unless a decision on the card is waiting to be sent.

## Writing good cards

- Ask for one decision per card. When there are two questions, register two cards so each can be answered on its own.
- Put the recommendation first and say why. The decider should be able to answer from the card alone.
- Give every option an `effect` that says what will happen next.
- Link materials with URLs the decider can open on a phone. A local file path cannot be opened from another device.
- Put anything that will be sent to another person in `outbound`, with the recipient and the full text.
- Only ask for decisions that belong to the person. Choices the agent can make and undo by itself do not belong in the queue.
- Use a stable key per decision so that an update replaces the card instead of adding a duplicate.

## Replies

A decision is sent when the undo window ends. The reply text is:

```text
[decision-inbox] key=release-date
判断: As recommended（option=approve）
補足: <note, when given>
承認文案ハッシュ: <sha256 of outbound, when present>
```

| `reply_to.kind` | Fields | Delivery |
|---|---|---|
| `t3` | `thread_id` | `t3 thread send <thread_id> -` with the reply on stdin |
| `file` | `path` | Writes the decision as JSON to `path` |
| `tmux` | `target` | Accepted, but live delivery is not implemented yet. In `live` mode the card fails with an error |

A failed reply leaves the card in `failed` with the error. Retry it from the UI or the CLI.

### Issue hook

Set `DECISION_INBOX_ISSUE_HOOK` to an executable to update a linked ticket after the reply is sent.
The hook runs as `<hook> <issue_id>` only for cards that carry `issue_id`.
A non-zero exit marks the card `failed`. A retry then reruns only the hook, so the agent does not get the reply twice.
Without a hook, the linked ticket is shown in the UI and left as it is.
`GET /api/health` reports `issue_hook: true` when a hook is set, and the startup log prints its path.

## API and CLI

| Action | HTTP | CLI |
|---|---|---|
| Create or replace | `PUT /api/cards/{key}` | `bin/decision-inbox put card.json --key <key>` |
| List | `GET /api/cards?state=open,decided,failed` | `bin/decision-inbox ls` |
| Show | `GET /api/cards/{key}` | `bin/decision-inbox show <key>` |
| Decide | `POST /api/cards/{key}/decide` | (from the UI) |
| Undo within the window | `POST /api/cards/{key}/undo` | |
| Retry a failed reply | `POST /api/cards/{key}/retry` | `bin/decision-inbox retry <key>` |
| Withdraw | `POST /api/cards/{key}/withdraw` | `bin/decision-inbox withdraw <key>` |
| Delete | `DELETE /api/cards/{key}` | |
| Health | `GET /api/health` | |

The CLI reads `DECISION_INBOX_URL` or `--url` for the server address.

## Tests

```sh
python3 -m unittest discover -s tests -v
```

## License

MIT
