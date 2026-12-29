# WorldAtlas

WorldAtlas builds and publishes versioned maps from raw source data and editable geographic records in Neon.

[Open the live map](https://worldatlas.chengshu-li-web.workers.dev/) · [Review the latest RC](https://worldatlas.chengshu-li-web.workers.dev/latest-rc) · [Plan a division](docs/geography.md) · [Read the data strategy](docs/data-strategy.md)

## Use

### Pipeline code

[`environment.yml`](environment.yml) defines the shared Python environment. Installing the package provides the [pipeline commands](pyproject.toml).

| Task | Commands |
| --- | --- |
| [Register datasets and files](src/worldatlas/source_assets/README.md) | `worldatlas-register-dataset` (Main), `worldatlas-register-source` |
| [Reconstruct features in Neon](src/worldatlas/source_imports/README.md) | `worldatlas-import` |
| [Build and compare maps](src/worldatlas/map_build/README.md) | `worldatlas-build`, `worldatlas-build-physical`, `worldatlas-compare` |
| [Stage, publish or restore a release](src/worldatlas/map_releases/README.md) | `worldatlas-release` |

Install [Micromamba](https://mamba.readthedocs.io/en/latest/installation/micromamba-installation.html), then create the environment and enter a shell using it:

```bash
micromamba create -y -n worldatlas -f environment.yml
micromamba run -n worldatlas python -m pip install --no-deps -e .
micromamba run -n worldatlas bash
```

Run the pipeline commands from the repository root in that shell. For exact release replays, use the environment documented in the [restored release archive](src/worldatlas/map_releases/README.md#restore-inputs).

Geographic and numerical libraries use tested exact versions because upgrades can change map coordinates or cells. Python accepts patch updates within 3.13. Pydantic uses a fixed version so it generates the same JSON Schema in each environment. Storage and database clients accept compatible updates. Each build records the installed runtime versions.

### Connections and storage

- **Geography workers.** Use the [worker launcher](database/README.md#geography-worker-access) for your assigned branch.
- **Main.** Set `NEON_DATABASE_URL` to the direct connection for the intended `worldatlas` database. On the configured Mac, load the owner URL privately with `export NEON_DATABASE_URL="$(cat "$HOME/.config/worldatlas/neon-connection")"`.
- **R2.** The worker launcher supplies temporary credentials. For an independent local shell, use `export AWS_PROFILE=worldatlas-r2` with the profile in `~/.aws/credentials`, or set `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY`. Keep credentials out of Git and construction records.

Run `export PROJ_NETWORK=OFF` to use local coordinate transformation data.

### Build a map

Follow the [build instructions](src/worldatlas/map_build/README.md#use) to start a run, reuse earlier results or resume interrupted work. For a geographic change, start with the [division and review workflow](docs/geography.md).

### Preview and publish

[Prepare the candidate branch](src/worldatlas/map_releases/README.md#prepare-the-candidate-branch) before building a release. [Stage a numbered preview](src/worldatlas/map_releases/README.md#stage-a-preview) and review the map at the printed URL before [publishing the approved candidate](src/worldatlas/map_releases/README.md#publish-and-retire-previews).

## How it works

### Map viewer

Use the [viewer guide](web/viewer/README.md) for map controls and rendering. The [website guide](web/README.md) covers public routes and deployment.

### Entity registry

The [database guide](database/README.md) covers schema setup, upgrades, branch access and how geographic records fit together.

## Code and tests

### Viewer tools and tests

[Run the Node and browser tests](web/README.md#code-and-tests) or check [which viewer interactions they cover](web/viewer/README.md#code-and-tests).

### Python checks

Before running the Python checks, [set up local PostgreSQL](database/README.md#tests) and install the Node.js version in [`.node-version`](.node-version). Pyright runs through `npx`.

From the project Python environment, run the same formatting, type and coverage checks as Linux CI.

```bash
python -m pip install -e '.[checks]'
python -m ruff check src/worldatlas .github/scripts
python -m ruff format --check src/worldatlas .github/scripts
npx --yes pyright@1.1.414 --pythonpath "$(command -v python)"
python -m coverage erase
NUMBA_DISABLE_JIT=1 PROJ_NETWORK=OFF python -m coverage run .github/scripts/run_tests.py
python -m coverage combine
python -m coverage report
```

Coverage includes production Python lines and branches across the test subprocesses. Disabling Numba compilation for coverage lets the tool see which terrain paths ran. The macOS CI job runs those same tests with compilation enabled.

### Continuous integration

The [Checks workflow](.github/workflows/ci.yml) runs on PR updates, including documentation changes, and on manual runs. It checks a regular package installation with its SQL and configuration files. Linux and macOS run the Python and database suites. Linux also checks formatting, typing and coverage and runs the website tests. CI uses local fixtures and needs no cloud credentials. Full-size map builds and geographic review remain separate.
