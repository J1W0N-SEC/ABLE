# ABLE: LLM-Driven Build Environment Setup for C/C++ Projects

ABLE adapts [Repo2Run](https://github.com/bytedance/Repo2Run) (Bytedance, Apache-2.0),
an LLM agent that sets up Python project environments, to C/C++ projects. Given a
repository and a commit, the agent works inside an OSS-Fuzz `base-builder` container,
detects the build system, installs missing system packages, runs the build and checks
the result with a verification script.

The motivation is vulnerability research: reproducing a bug or preparing a fuzzing
target usually means building a project at an old commit, and C/C++ builds fail in
many project-specific ways (CMake / Autotools / Meson / Bazel, missing `-dev`
packages, compiler-version warnings promoted to errors).

Status: research prototype. Building and verifying works for the projects listed below;
Dockerfile generation from a successful run is experimental and not yet verified.

## How it works

1. Clone the repository (or reuse a cached clone under `build_agent/utils/repo/`) and
   check out the commit.
2. Start a sandbox container from `gcr.io/oss-fuzz-base/base-builder`.
3. Agent loop (`build_agent/agents/configuration.py`): the model proposes a shell or
   tool command, ABLE runs it and returns trimmed output plus parsed errors.
   - `utils/error_parser.py` turns common failures (missing headers, `command not
     found`) into concrete suggestions such as the `-dev` package to install.
   - Repeated commands and `cmake` / `make` ping-pong are detected and flagged back to
     the model.
4. The run ends when `tools/runtest.py` finds build artifacts and, if present, the
   project's test target passes, or when the turn / time limit is reached.

## Recorded results

One run on 2025-11-15 with `gpt-4.1-mini`, 50 turns and a one-hour limit per project.
`scripts/test_random_sample.sh` drew 10 `<repo, commit>` pairs at random from
[ARVO-Meta](https://github.com/n132/ARVO-Meta); the sampled list is in
`random_tests/random_test_20251115_013142/test_list.txt`. Two pairs (binutils-gdb on
sourceware.org and aom on googlesource.com) were not cloned, so 8 builds were attempted
and 6 passed verification.

| Project | Result | Time (s) | Turns | Notes |
| --- | --- | ---: | ---: | --- |
| Blosc/c-blosc2 | pass | 116.5 | 13 | `ctest` ran with no failures |
| curl/curl | pass | 218.7 | 11 | CMake build, artifacts verified |
| darktable-org/rawspeed | pass | 746.0 | 32 | Needed relaxed `-Wunsafe-buffer-usage` |
| gpac/gpac (17d14c6) | pass | 78.0 | 4 | Installing `zlib1g-dev` unblocked configure |
| gpac/gpac (b5dc216) | pass | 117.5 | 11 | Same fix |
| imagemagick/imagemagick | pass | 61.2 | 3 | Plain Autotools build |
| FreeRADIUS/freeradius-server | fail | 1,840.6 | 50 | `rlm_python.c` warnings treated as errors; turn limit |
| igraph/igraph | fail | 723.5 | 50 | Vendored `f2c` needs a manual type fix |

Per-run logs are not included in the repository, so treat the table as a record of
that run, not a benchmark. Eight projects are too few to estimate a general success
rate, and the sample is not stratified by build system.

## Setup

Requirements: Python 3.8+, Docker, Git, and an OpenAI API key.

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env          # set OPENAI_API_KEY
able config                   # shows the active model, limits and paths
able build ImageMagick/ImageMagick 336f2b8
```

Output goes to `build_agent/output/<author>/<repo>/` (log, command history, LLM
transcript). `able --help` lists the other commands (`clean`, `config`, `docs`,
`version`); `USAGE_GUIDE.md` has more detail.

To repeat the sampling experiment:

```bash
git clone https://github.com/n132/ARVO-Meta ~/ARVO-Meta
SAMPLE_COUNT=10 MAX_TURNS=50 ./scripts/test_random_sample.sh
```

## Tests

```bash
pytest
```

The unit tests cover the command splitter, command extraction, tool-command matchers
and the error parser. They need no Docker or API key. The agent loop and container
integration are only exercised by real builds.

## Known gaps

- Dockerfile generation (`utils/integrate_dockerfile.py`) is experimental.
- `.env.example` lists `ANTHROPIC_API_KEY`; the Claude code path in the agent exists
  but was not used for the recorded results.
- Non-GitHub hosts in ARVO-Meta are not cloned.

## Credits and license

ABLE is a derivative of Repo2Run by Bytedance Ltd. (paper:
[arXiv:2502.13681](https://arxiv.org/abs/2502.13681)), distributed under the Apache
License 2.0 (`LICENSE`). Upstream copyright headers are kept in the source files.

My part was the C/C++ adaptation: build-system detection, system-package and header
resolution, error parsing and suggestions, loop prevention, repository caching, the
verification script and the sampling experiment. I scoped the changes, ran and
debugged the builds and evaluated the results; much of the implementation was written
with AI coding assistants and then reviewed and tested by me.
