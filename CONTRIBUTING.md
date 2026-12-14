# Contributing

## Development

- Make a Python 3.12 environment

```bash
uv venv --python 3.12
uv sync
```

## Testing

This repository uses [uv](https://docs.astral.sh/uv/getting-started/installation/) and uses [pytest](https://docs.pytest.org/en/stable/) for testing.

The `tests/test_task.py` file contains test code to iterate through the input payloads in `fixtures`, which contains a series of input and payload files, each pair in its own folder. For expected errors in tests an `exception.txt` file is provided instead of an output payload.

To run the fast, offline test suite:

```
uv run pytest
```

### Failure tests (`-m system`)

`tests/test_task.py` also contains `@pytest.mark.system` tests that run the full
pipeline over each fixture under `tests/fixtures/payloads/failure/` and assert it
raises `InvalidInput` with the message in that fixture's `exception.txt`. They
would hit the network, but there are currently no fixtures for them: the only
failure fixture, `missing-metadata-href`, fails offline in `validate()` and runs
in the default suite instead. Add a fixture directory (an `in.json` and an
`exception.txt`) to restore coverage. Run the marker explicitly with:

```
uv run pytest -m system
```

### Upgrade/Downgrade tests (`-m upgrade`, `-m downgrade`)

`tests/test_task.py` also contains parity tests for both the reference/update path
and the v1 downgrade path. These **hit the network**: they download scene metadata
from the earthsearch bucket and exercise the full path end-to-end. They are marked
`@pytest.mark.upgrade`/`pytest.mark.downgrade` and are **excluded by default**.
Run them explicitly with:

```
uv run pytest -m upgrade
uv run pytest -m downgrade
```

Like the `-m system` tests, upgrade and downgrade tests never write to S3 and cache
downloaded files under `tests/external-data`.

Tasks can also be run locally with the built-in CLI.

```
$ uv run sentinel-2-l2a-to-stac

usage: task.py run [-h] [--logging LOGGING] [--output OUTPUT] [--workdir WORKDIR] [--save-workdir] [--skip-upload] [--skip-validation] [--upload] [--no-upload] [--validate]
                   [--no-validate] [--local]
                   [input]

positional arguments:
  input              Full path of item collection to process (s3 or local) (default: None)

options:
  -h, --help         show this help message and exit
  --logging LOGGING  DEBUG, INFO, WARN, ERROR, CRITICAL (default: INFO)
  --output OUTPUT    Write output payload to this URL (default: None)
  --workdir WORKDIR  Use this as work directory. Will be created. (default: None)
  --save-workdir     Save workdir after completion (default: False)
  --skip-upload      DEPRECATED: Skip uploading of generated assets and STAC Items (default: False)
  --skip-validation  DEPRECATED: Skip validation of input payload (default: False)
  --upload           Upload generated assets and resulting STAC Items (default: True)
  --no-upload        Don't upload generated assets and resulting STAC Items (default: True)
  --validate         Validate input payload (default: True)
  --no-validate      Don't validate input payload (default: True)
  --local            Run local mode (save-workdir = True, upload = False, workdir = 'local-output', output = 'local-output/output-payload.json') (default: False)
```

When running locally use the `--local` option which will store all output in a local folder called `local-output` and will
not try to upload the data files to s3.

```
$ task.py payload.json --local
```

### Updating test fixtures

To update the expected output for any given fixture, simply remove the
`out.json` file from the test's fixture directory, and rerun the tests.
This will recreate the fixture. `git diff` can be used to examine what has
changed.

If a test fails due to a mismatch, an `actual.json` file is written alongside
`out.json` so you can `diff` the two to see what changed; it is not itself
read by the tests and can be deleted once you're done comparing.

## Documentation

The documentation site is built with [MkDocs](https://www.mkdocs.org/) and the
[Material](https://squidfunnel.github.io/mkdocs-material/) theme. The pages live in
`docs/` and the site is configured in `mkdocs.yml` (including the `nav`, so new pages
must be added there).

Docs dependencies are in the `docs` dependency group. Install them and serve the site
locally with live reload:

```
uv sync --group docs
uv run --only-group docs mkdocs serve
```

The site is then available at <http://127.0.0.1:8000>. If that port is taken, pass
another one, e.g. `mkdocs serve -a 127.0.0.1:8001`.

Before opening a PR, check that the docs build cleanly. CI runs the same strict
build, which fails on warnings such as broken links:

```
uv run --only-group docs mkdocs build --strict
```

The build output goes to `site/`, which is git-ignored. Release notes for changes not
yet released go in `docs/releases/unreleased.md`.

## Local Dockerized Lambda Testing

1. Copy `.env.example` to `.env` and fill in your AWS credentials.
2. `docker-compose up -d` will build and launch the local Lambda server on port 8080.
3. `bash tests/run_tests.sh` will POST all fixture payloads to the server and report pass/fail.
4. `docker-compose down` will spin down the local Lambda server.

## Building Locally on Apple Silicon (arm64)

`docker-compose` sets `platform: linux/amd64` automatically, so `docker-compose up` works on
Apple Silicon without any extra flags.

If you need to build the image directly with `docker build` (outside of compose), specify the
platform explicitly:

```bash
DOCKER_DEFAULT_PLATFORM=linux/amd64 docker build .
```
