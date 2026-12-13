# Kirin - Agent Guidelines

Guidelines for AI agents working on Kirin.

## Core Architecture

Kirin is a library-first, pure-Python file versioning system backed by
`obstore` (Rust `object_store`). All authoritative architecture and
requirements live in the design tree:

- [High-Level Design](docs/high-level-design.md)
- [Storage Backend LLD](docs/designs/storage-backend/LLD.md)
- [Commit Engine LLD](docs/designs/commit-engine/LLD.md)
- [Local Cache LLD](docs/designs/local-cache/LLD.md)
- [Python Library API LLD](docs/designs/python-api/LLD.md)

Keep design docs, EARS specs, tests, and code coherent. Annotate code and tests
with `@spec <EARS-ID>` comments linking back to EARS requirements.

## Core Dependencies

Core `[project.dependencies]` in `pyproject.toml` are strictly `obstore` and
`loguru` (plus Python `>= 3.13` standard library). Only
`kirin.storage.obstore_backend` may import `obstore`.

## Environment & Testing Standards

- **Pixi only**: Always run Python commands through `pixi run` (for tests:
  `pixi run -e tests pytest`). Never invoke system `python` or `pytest`
  directly.
- **TDD first**: Write failing tests before implementing functionality.
- **Pytest functions only**: Use `def test_*():` functions, never unittest
  classes (`class Test*:`).
- **Logging**: Always use `from loguru import logger` (never stdlib `logging`).
  Never mutate global `loguru` sinks on import, and never log credentials,
  `storage_options`, or raw file contents.
- **No private helpers**: Avoid leading underscores for module-level helpers
  and non-dunder methods (use clear public names instead).

## Quality Gates

- Run `markdownlint` on every edited Markdown file (zero errors).
- Run `pixi run -e tests ruff check kirin tests` and `pre-commit run
  --all-files` before committing. Never use `git commit --no-verify`.
- Review LLDs against the HLD and EARS against LLDs and HLD using subagents
  for coherence, clarity, and security.
- Keep pull request descriptions current with the branch state.
- Use Jinja2 placeholders (`{{ variable_name }}`) for user-filled values in
  documentation examples.
