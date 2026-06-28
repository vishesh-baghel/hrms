# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

Frappe HR (`hrms`) is a Frappe Framework app for HR & Payroll. It is **not** a standalone project — it runs inside a [Frappe bench](https://frappeframework.com/docs) and requires `frappe` and `erpnext` (see `required_apps` in `hrms/hooks.py`). Most backend commands must be run from the bench directory (`~/frappe-bench`), not this repo root. The repo is the app source that gets symlinked into `bench/apps/hrms`.

## Commands

Backend (run from the bench dir, e.g. `cd ~/frappe-bench`):

```sh
bench start                                          # run all dev services
bench --site <site> install-app hrms                 # install the app on a site
bench --site <site> migrate                          # apply schema/patch changes after pulling
bench --site <site> run-tests --app hrms             # run all app tests
bench --site <site> run-tests --module hrms.hr.doctype.leave_application.test_leave_application  # single test module
bench --site <site> run-tests --module <...> --test <test_method_name>   # single test
bench build --app hrms                               # build all bundled JS/CSS assets
bench --site <site> set-config allow_tests true      # required before running tests on a site
```

CI runs tests sharded with `bench --site test_site run-parallel-tests --app hrms --total-builds N --build-number K --lightmode`.

Frontend (run from this repo root; these are Node/Vite apps):

```sh
yarn dev-pwa        # dev server for the PWA (frontend/)
yarn dev-roster     # dev server for the shift roster SPA (roster/)
yarn build          # build both PWA and roster into hrms/public/ and copy entry HTML to hrms/www/
```

Lint/format (via pre-commit — `pre-commit install` then runs on commit):
- Python: **ruff** (lint + format). Config in `pyproject.toml`: tab indentation, double quotes, line-length 110, target py310. Import sections are ordered frappe → erpnext → hrms.
- JS/TS/Vue/CSS/SCSS: **prettier** (note `frontend/` is excluded from prettier).
- Commits use commitlint (`commitlint.config.js`) and **cannot be made directly to `develop`** (pre-commit `no-commit-to-branch`).

## Architecture

### Backend (`hrms/`)
Frappe app organized around **doctypes** (models). Two business modules declared in `hrms/modules.txt`: **HR** (`hrms/hr/`) and **Payroll** (`hrms/payroll/`). Each doctype lives in `hrms/<module>/doctype/<name>/` with a consistent layout: `<name>.json` (schema/metadata), `<name>.py` (server controller class), `<name>.js` (desk client script), `test_<name>.py`, and often `test_records.json`, list/dashboard/calendar JS.

`hrms/hooks.py` is the central wiring file and the best starting point for understanding cross-cutting behavior:
- **`override_doctype_class`** — replaces erpnext/frappe doctype classes with HR variants in `hrms/overrides/` (e.g. `Employee` → `EmployeeMaster`, `Timesheet`, `Payment Entry`, `Project`). This is how HR extends ERPNext docs without forking them.
- **`doc_events`** — hooks server-side validate/submit/cancel handlers onto both HR and ERPNext doctypes (expense claim ↔ payment entry/journal entry integration lives here).
- **`scheduler_events`** — cron-like background jobs (auto attendance, leave allocation/encashment, reminders, interview/job-opening lifecycle).

Other backend layers:
- `hrms/controllers/` — shared logic reused across doctypes (employee onboarding/boarding, reminders).
- `hrms/api/` — `@frappe.whitelist()` endpoints consumed by the frontend SPAs (e.g. `roster.py`, `system_settings.py`, `oauth.py`).
- `hrms/overrides/` — the override classes referenced by `override_doctype_class` plus dashboard/payment-entry/project extensions.
- `hrms/mixins/` — mixin classes (appraisal logic, PWA notifications).
- `hrms/regional/india/` and `hrms/regional/united_arab_emirates/` — country-specific payroll/tax logic.
- `hrms/patches/` (+ `patches.txt`) — data migrations run by `bench migrate`.
- `hrms/utils/`, `hrms/hr/utils.py` — shared helpers (holiday list caching, hierarchy charts).

### Frontend (two separate Vue 3 SPAs, not part of the Python package)
- **`frontend/`** — the PWA / mobile app. Vue 3 + Ionic + `frappe-ui` + Tailwind, built with Vite. Data access in `frontend/src/data/` uses frappe-ui resources; views in `frontend/src/views/`.
- **`roster/`** — the shift scheduling SPA. Vue 3 + TypeScript + `frappe-ui` + Tailwind/Vite.
- Both build with `--base=/assets/hrms/<app>/` and copy their `index.html` into `hrms/www/` so Frappe serves them as website routes (`hrms.html`, `roster.html`). `frappe-ui` is also present as a git submodule (`frappe-ui/`, see `.gitmodules`).

## Conventions

- The default branch is `develop`; PRs target it. Translations live under `hrms/locale/` and `*.po`/`*.pot` changes are usually automated (crowdin) — don't hand-edit.
- When adding/altering a doctype field, the source of truth is the doctype's `.json`; schema changes are applied to a site via `bench migrate`, and data backfills go through `hrms/patches/` registered in `patches.txt`.
- Tests are standard Frappe `unittest`-style (`FrappeTestCase`) and rely on `test_records.json` fixtures next to each doctype.
