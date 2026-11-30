# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

- Fix: MQTT no longer gives up when the broker is unreachable at startup (issue #3). The server used to try once, log "MQTT connect failed; continuing without MQTT", and run REST-only until restarted by hand. It now connects in the background (`connect_async` plus paho's network thread) and keeps retrying with a 1 to 60 second backoff, at startup and after any later disconnect. On every successful connect or reconnect it publishes the birth message and then republishes the retained state it holds: every known zone state (when zone publishing is on, together with the Home Assistant discovery configs) and the latest arming change of each partition, so subscribers have the current picture even if the broker lost its retained messages. Message handlers are registered whether or not the first attempt succeeds, and the last will is unchanged. An outage is logged once at warning and its retries at debug. Topics, payloads, the REST API and command handling are unchanged.

- Expose which user armed or disarmed: `/partitions` entries gain a `last_arming_change` object (`user_number`, `user_info`, `is_keyfob`, `arming_level`, `arming_level_code`, `at`; `null` until the first change, in memory only). With MQTT enabled the same object is published retained on `{prefix}/partition/{n}/arming_change`. An optional `[users]` section in `config.ini` maps user numbers to display names and adds `user_name`. Existing fields and command handling are unchanged.
- Docs: add `docs-site/docs/ser2net-8o1-wiring.md` (8O1, telnet/RFC2217 ser2net, wiring checklist); link from RFC2217 testing doc.

## [0.15.11] - 2026-03-31

- Serial: automatic reconnect after RFC2217/TCP drops (`SerialException`); retry with backoff, reopen port, re-bootstrap zones and dynamic data (`concord232/concord.py`).
- Docs: README code fence languages; RFC2217 testing guide expanded with troubleshooting for dropped connections and recovery behavior.

## [0.15.10] - 2026-02-27

- Fix: `[tool.setuptools.packages.find]` in `pyproject.toml` ensures `concord232.server` and `concord232.client` sub-packages are included when installed from tarball.

## [0.15.9] - 2026-02-27

- Fix: add `__init__.py` to `concord232/server/` and `concord232/client/` and use `find_packages()` in `setup.py` so sub-packages are installed.

## [0.15.8] - 2026-02-27

- Fix: run.sh bypasses the pip entry point script and calls `concord232.main` directly, eliminating the `ModuleNotFoundError: No module named 'concord232_server'` crash.

## [0.15.7] - 2026-02-27

- Fix: Flask non-daemon thread + serial exception handling so API stays up even when the serial connection fails.

## [0.15.6] - 2026-02-27

- Fix: start Flask API before opening serial port so port 5007 is always reachable even if the serial connection is slow or fails.

## [0.15.5] - 2026-02-27

- Fix: correct `concord232_server` entry point (`concord232.main:main`) so the server starts inside the add-on container.

## [0.15.4] - 2025-02-27

- Add-on: improved DOCS.md (configuration table formatting, Advantech EKI-1511L-A default port 5500). Expose only port 5007; default serial example set to rfc2217.

## [0.15.3] - 2025-02-27

- Fixed `ModuleNotFoundError: No module named 'concord232_server'` in the Home Assistant add-on by correcting the `concord232_server` entry point in pyproject.toml to use `concord232.main:main` instead of the non-existent `concord232_server` module.
- Add-on: expose port 5008 in addition to 5007 so the API is reachable when the add-on is configured to use port 5008.
- Documentation: added "Calling the concord232 API from HA (e.g. rest_command)" to the migration guide (use 127.0.0.1 and the correct port to avoid timeouts when the app runs on the same host as Home Assistant).

## Previous changes (0.15.2 and earlier)

- Migrated all CLI and codebase output from print statements to structured logging using the logging module.
- Updated CLI tests to check stderr for log output instead of stdout, ensuring compatibility with structured logging.
- Implemented test mode support in the CLI and refactored client import logic.
- Updated TODO.md to include new features and codebase improvements.
- Added partition support to the client and updated documentation.
- Added configuration file support for server settings in README and main.py.
- Enhanced development setup by adding pytest-cov to dev dependencies and updated README for coverage badge.
- Improved test coverage and added new tests for message length checks and decoding functions.
- Updated project metadata in pyproject.toml (version bump to 0.15.1, enhanced description, added dependencies).
- Revised README to improve code style, linting, formatting instructions, and included pre-commit setup details.
- Configured Black and isort for code formatting, enhanced CI workflow to include formatting checks, and marked test organization as complete in TODO.md.
- Added CLI help and error messages.
- Updated pyproject.toml to include project metadata and optional dependencies for documentation.
- Docstring improvements.
- Added automated linting with Ruff to CI and updated README with usage instructions.
- Enhanced documentation with detailed docstrings for modules, classes, and functions.
- Linted code and ensured all tests passed.
- Updated pyproject.toml to include pytest as a dev dependency, enhanced README with testing instructions, and modified setup.py to support dev dependencies.
- Added a system diagram to the documentation.
- Added CI workflow to ensure code quality and test coverage.
- Added type hints to all major source files and enabled mypy static type checking. The codebase is now fully type-annotated and mypy clean.
- Integrated gitleaks as a pre-commit hook to automatically scan for secrets and credentials in staged changes.

## [0.1.0] - YYYY-MM-DD

- Initial release.
