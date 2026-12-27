# Neteye — Claude Code Instructions

## Project Overview

Neteye is a Flask-based web application for managing network devices. It provides a GUI and REST API for registering devices, executing commands via SSH, parsing outputs with ntc-templates, and tracking change history.

## Tech Stack

- **Backend**: Python 3.11+, Flask 3.x, SQLAlchemy 2.x (via Flask-SQLAlchemy)
- **Auth**: Flask-Security-Too 5.x (argon2 password hashing, token auth for API)
- **Config**: Dynaconf (settings.toml + .env + settings.local.toml)
- **History/Versioning**: SQLAlchemy-Continuum
- **SSH**: Netmiko, Scrapli, NAPALM
- **Templates**: Jinja2, CoreUI (Bootstrap admin template)
- **Testing**: pytest

## Directory Structure

```
neteye/                  # Flask application package
  blueprints.py          # bp_factory() — creates all Blueprints
  extensions.py          # Flask extension instances (db, security, settings, ...)
  <resource>/            # One directory per resource (node, interface, cable, ...)
    models.py            # SQLAlchemy model
    routes.py            # Blueprint routes
    schemas.py           # Marshmallow schema (REST API serialization)
    forms.py             # WTForms form
  api/                   # Flask-RESTX API namespace definitions
  history/               # @record_history decorator and history models
  lib/utils/             # Shared utilities (report_exception, log filters, ...)
  security/              # Flask-Security-Too setup and user/role models
manage.py                # Entry point: python manage.py
settings.toml            # Default config (do NOT edit directly)
.env                     # Secrets — git-ignored, never commit
settings.local.toml      # Local overrides — git-ignored, never commit
```

## Common Commands

```shell
# Run application
python manage.py

# Run tests
ENV_FOR_DYNACONF=testing python -m pytest

# Run tests with coverage
ENV_FOR_DYNACONF=testing python -m pytest --cov=neteye --cov-report=term-missing
```

## Configuration (3-file pattern)

| File | Purpose | Git-tracked |
|------|---------|-------------|
| `.env` | Secrets (SECRET_KEY, ADMIN_PASSWORD, credentials) | No — never commit |
| `settings.toml` | Application defaults | Yes — do not edit directly |
| `settings.local.toml` | Local overrides (DB path, timeouts, etc.) | No — never commit |

- Access config in code: `from neteye.extensions import settings`
- Environment variables with `NETEYE_` prefix override any setting (e.g. `NETEYE_PORT=8080`)
- Copy `.env.example` → `.env` and fill in values before first run

### Adding a setting

- **Reuse first**: if an existing setting already means the same thing (e.g. a wait derived from the existing connection and command timeouts), compute from it instead of adding a new one.
- **Add one when nothing fits**: a value that depends on the environment (links, device load, site policy) must be a setting, not a hard-coded constant. "Avoid new settings" is not a reason to hard-code it.
- **Where**: default in `settings.toml` (with a comment saying what it bounds and when to change it) and the same default plus a `Validator` in `neteye/lib/utils/dynaconf_validators.py`. Build objects that use it in `neteye/extensions.py`.
- **Name**: prefix with the component it belongs to (`NETMIKO_`, `SCRAPLI_`, `PING_`, `CONNECTION_POOL_`), then what it acts on, then the kind of value (`_TIMEOUT`, `_MAX_...`). The name alone must say what is checked or limited: `CONNECTION_POOL_IS_ALIVE_TIMEOUT`, not `ALIVE_CHECK_TIMEOUT`.

## Testing

- Test environment uses `[testing]` section in `settings.toml` (SQLite at `/tmp/neteye_test.db`, CSRF disabled)
- Always prefix test runs with `ENV_FOR_DYNACONF=testing`
- `conftest.py` provides `app`, `auth_client`, `db` and `client` fixtures — do not recreate them in tests

## Architecture Patterns

**Blueprint factory** — never instantiate Blueprint directly:
```python
from neteye.blueprints import bp_factory
bp = bp_factory("myresource")  # neteye/blueprints.py
```

**History recording** — use decorator, not manual calls:
```python
from neteye.history import record_history
@record_history
def update_node(...): ...
```

**Exception handling** — use shared utility:
```python
from neteye.lib.utils.report_exception import report_exception
except Exception as e:
    report_exception(e)
```

## Code Quality Standards

- No `print()` statements — use `logging` module instead
- No raw SQL — use SQLAlchemy ORM or Core expressions
- No secrets in code — use `.env` or `settings.local.toml`
- Type hints are recommended but not required

### Naming Conventions

**Python**
- `snake_case` for functions and variables
- `PascalCase` for classes
- `SCREAMING_SNAKE_CASE` for module-level constants

**JavaScript**
- `camelCase` for variables and functions
- `SCREAMING_SNAKE_CASE` for module-level constants (e.g. `STORAGE_PREFIX`, not `SK`)
- No cryptic abbreviations or single-letter names except loop counters (`i`, `j`) — use descriptive names that make the intent clear without needing a comment

**Names in general (Python and settings)**
- Reuse words the UI and code already use instead of introducing synonyms: the admin page says "Is Alive" and the code has `is_alive()`, so use `is_alive`, not `liveness` or `health`.
- Name what a thing is specific to: a constant used only for one library carries that library's name (`_PARAMIKO_REQUEST_NAME`, `check_libssh2_session`), not a generic one (`_REQUEST`) or an ambiguous one (`SSH2_...` reads as SSH protocol version 2).
- Constants holding a duration or size carry the unit when the surrounding code does not make it obvious (`RECENTLY_VERIFIED_SECONDS`); settings follow the existing settings, which are in seconds without a suffix.
- No bare magic numbers in calls: name them (`keepalive_config(True, _LIBSSH2_KEEPALIVE_INTERVAL)`).

**localStorage keys**
- Prefix with `neteye_<feature>_` to avoid collisions with other libraries (e.g. DataTables uses unprefixed keys)
- Example: `neteye_ping_node_id`, `neteye_ping_src_ip`

### UI changes

- Do not change the meaning or label of an existing UI element (column, button, field) as a side effect of another change. If the old meaning can no longer be computed safely, keep it and compute it a safe way, or ask first (e.g. keep the "Is Alive" column True/False instead of turning it into "In Use").

## Git Workflow

- Run `git checkout -b <branch>` **before** creating any files or directories
- Never commit directly to master
- Branch naming: `fix/`, `feature/`, `refactor/`, `docs/`
- Create a PR and merge into master when done

## Commit Messages

- Do NOT include `Co-Authored-By` lines
- Before committing: show a summary of changes and `git diff`, then wait for user confirmation

## Agent Workflow

Review roles are defined as subagents in `.claude/agents/`. They only read and report; they never edit files. The maintainer makes the final decision.

| Agent | Model | Role |
|-------|-------|------|
| `neteye-network-reviewer` | opus | Network Engineer perspective: real device behavior, ntc-templates fields, interface naming, operational safety |
| `neteye-architect` | opus | Software Engineer perspective: repository-wide consistency, duplication, layering, impact analysis |
| `neteye-critic` | opus | Critical perspective: assumptions, trade-offs, risks, blind spots of the other two |
| `neteye-code-reviewer` | sonnet | Reviews a diff against these rules, security and tests |

- **Design decisions and new-feature proposals**: launch `neteye-network-reviewer`, `neteye-architect` and `neteye-critic` in parallel, then present the options with the recommended one.
- **Before opening a PR**: run `neteye-code-reviewer` on the change.
- **After adding a feature or device type**: run `neteye-architect` once as a consistency audit.
- **Do not launch agents for small fixes** (typos, one-line changes, simple bug fixes). Use your own judgment there.

## Proposing Recommendations

When proposing options, state the recommended option, based on the three perspectives above (the agents' output for design decisions, or your own evaluation for small choices):

1. **Network Engineer perspective**: operational and design considerations
2. **Software Engineer perspective**: code quality, maintainability, security
3. **Critical perspective**: trade-offs, risks, blind spots of the above two

→ **Recommendation**: `<option>` — `<one or two sentence rationale>`
