# netatmo-mcp

An MCP server that lets an AI assistant control a Netatmo heating system (Smart Thermostat and radiator valves): room temperatures, whole-home mode, weekly schedules, and actions timed for later, such as "switch back to the normal schedule on the 29th at 18:00".

It is a remote MCP server (Streamable HTTP at `/mcp`) with OAuth. Sign-in goes through GitHub, and only the GitHub accounts you list are let in. It was built for ChatGPT's custom connectors and works with any MCP client that supports OAuth with dynamic client registration.

The server keeps its own Netatmo login and stores nothing about your home in this repository: all configuration comes from a `.env` file on the machine that runs it.

## Tools

| Tool | What it does |
|---|---|
| `get_status` | Every room's temperature, target and mode, the boiler, the home mode, the active schedule and the schedule block running now |
| `list_schedules`, `get_schedule` | The schedules, each zone's temperature per room, and the weekly timetable |
| `get_room_history` | A room's measured temperature and target over the last hours |
| `set_room_temperature` | A manual temperature in rooms, a group, or all rooms, for some hours or until a time |
| `rooms_back_to_schedule` | End manual temperatures |
| `set_home_mode` | `schedule`, `away` or `frost_guard`, optionally until a time |
| `switch_schedule` | Make another schedule the active one |
| `create_schedule` | A new schedule as a copy of an existing one, with changes; it is not activated |
| `update_schedule` | Change zone temperatures, the weekly timetable, the away temperature or the name |
| `delete_schedule` | Delete a schedule that is not active |
| `schedule_action` | Run one of the actions above later, once |
| `list_scheduled_actions`, `cancel_scheduled_action` | See and cancel timed actions |

Schedules are edited within the zones they already have (Netatmo's Comfort, Comfort +, Eco, Night); creating new zones is not supported.

### Timed actions

`schedule_action` stores the action on the server, and a background loop runs it at its time. The arguments are checked when the action is created. If Netatmo cannot be reached, the action is retried every 5 minutes for an hour. If the server was down at the planned time, the action runs as soon as the server is back. With `NTFY_URL` set, a notification is sent when an action has run or failed.

## Setup

You need a machine that is always on, a public HTTPS address for it, a GitHub OAuth app and a Netatmo developer app.

1. **Netatmo app.** At [dev.netatmo.com](https://dev.netatmo.com/apps), create an app and generate a token with the scopes `read_thermostat` and `write_thermostat`. Note the client ID, client secret and refresh token. Use an app that no other program uses: two programs on one Netatmo app invalidate each other's login.
2. **GitHub OAuth app.** At GitHub → Settings → Developer settings → OAuth Apps, create an app with the callback URL `https://<your-address>/auth/callback`. Note the client ID and a client secret.
3. **Configure.** Copy `.env.example` to `.env` and fill it in. `ALLOWED_GITHUB_LOGINS` decides who gets in.
4. **Run.**

   ```sh
   docker compose up -d --build
   ```

   The container listens on `127.0.0.1:3200`. Put a reverse proxy with TLS in front of it; `deploy/nginx.conf.example` is a starting point.
5. **Connect the assistant.** Add a custom connector (in ChatGPT: Settings → Connectors, with developer mode on) with the URL `https://<your-address>/mcp` and OAuth as the authentication. The first use opens the GitHub sign-in.

State lives in the `data` volume: the Netatmo tokens, the timed actions, registered OAuth clients, and a copy of every schedule before it is changed or deleted.

## Security

- Every request needs a token issued after a GitHub sign-in by an account in `ALLOWED_GITHUB_LOGINS`. Other GitHub accounts can complete the sign-in, but all their requests are refused.
- The server refuses to start without the GitHub settings. `AUTH_DISABLED=1` exists for local tests only and is rejected together with an `https://` `PUBLIC_URL`.
- Anyone who gets in can change your heating. Keep the allowed list short, and keep `.env` and the `data` volume private: they hold the Netatmo login and the signing key.
- Temperatures are limited to 7° to 30°.

## Development

```sh
uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python -r requirements.txt
.venv/bin/python tests/test_server.py   # every tool against an in-memory fake of Netatmo's API
.venv/bin/python tests/test_auth.py     # the owner-only login check
```

The tests need no network and no credentials.
