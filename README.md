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

### Earlier development runs (not comparable)

Notes in the old development history (kept only in a private backup) record earlier
batches while the agent was still called "ARVO 2.0":

| Date (2025) | Code version | Projects | Commit | Turn / time limit | Recorded result |
| --- | --- | --- | --- | --- | --- |
| Oct 24-25 | v2.3 | 9 hand-picked (ImageMagick, harfbuzz, binutils-gdb, nDPI, skia, Ghostscript.NET, FFmpeg, OpenSC, gdal) | `HEAD` | 100 turns, no time limit | 6/9 |
| Oct 25 | v2.4 | 4 of the same projects | `HEAD` | 100 turns | 3/4 |
| Oct 25 | v2.5 | 8 of the same projects | `HEAD` | 100 turns | 5/8 |
| Oct 26 | v2.6 | binutils-gdb only | `HEAD` | 100 turns | pass in 23 turns |
| Nov 15 | 1.0 (this repo) | 10 random ARVO-Meta pairs, 8 attempted | historical vulnerable commits | 50 turns, 1 hour | 6/8 |

The "9/10" that appears in the v2.6 notes is a self-assessed rating of the agent's
reasoning in that single binutils-gdb run, not a success rate over ten projects. The
batches differ in project selection (hand-picked vs. random), target commit (current
`HEAD` vs. old vulnerable commits), turn and time limits and agent version, and the
model used is not recorded for the October runs, so they cannot be read as a trend.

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

The unit tests cover the command splitter, command extraction, tool-command matchers,
the error parser, the host-side safety checks (Docker and `subprocess` mocked) and the
container tools (each parses; `code_edit.py` applies a sample diff). They need no
Docker or API key. The agent loop and real container integration are only exercised
by real builds.

## Execution safety

The agent executes model-generated commands and third-party build scripts. Treat it
as an experimental runner, not a secure isolation boundary.

What the host side does now (`build_agent/utils/host_safety.py`):

- **Containers are not privileged.** Every `containers.run()` call sets
  `privileged=False`, `no-new-privileges`, drops `NET_RAW` and sets a PID limit
  (default 4096, `ABLE_PIDS_LIMIT`). A build that really needs an extra capability
  can opt in per run, e.g. `ABLE_CONTAINER_CAP_ADD=SYS_PTRACE`, instead of getting all
  of them.
- **Patch mount is private and read-only.** Diff files used to go to a fixed
  `/tmp/patch` that the host made world-writable with `sudo chmod -R 777` and mounted
  read-write into every container. They now go to a per-run `mkdtemp` directory
  (owner-writable only, `ABLE_PATCH_DIR`) mounted read-only at the same path. No
  `sudo` is called on the host.
- **No shell interpolation of inputs.** The repository name and commit are validated
  (`owner/repo`, 4-40 hex characters) and every host-side `git` / `docker cp` call
  uses an argument list. Large-repo HTTP settings are passed with `git -c` instead of
  rewriting the user's global git config.
- **No host-wide Docker cleanup.** The run removes only the images it committed.
  Deleting every dangling image on the host is opt-in
  (`ABLE_PRUNE_DANGLING_IMAGES=true`); `able clean --docker` still prunes after
  confirmation.

Still true: build commands run as root inside the container, the container has
network access (needed for `apt`/`pip`), base images are mutable tags, and the build
scripts are untrusted. Run it only in a disposable VM with no production credentials,
and never mount the Docker socket or sensitive host data into the build.

`tests/test_sandbox_security.py` mocks Docker and `subprocess` and checks what ABLE
asks them to do. It does **not** show that every project still builds without
privileged mode. No real build was run for this change, so the recorded results above
were all produced with the old privileged configuration.

### `code_edit.py` did not parse from 2025-11-05 until this fix

The comment cleanup in the original history (2025-11-05) broke indentation in
`build_agent/tools/code_edit.py`, the script the agent runs inside the container to
apply SEARCH/REPLACE diff blocks. From then on `python /home/tools/code_edit.py`
stopped with `IndentationError`, so diff-block edits could not be applied (the agent
could still change files with shell commands). The fix restores the indentation only;
its syntax tree is identical to the last version that parsed.
`tests/test_container_tools.py` parses every file in `build_agent/tools` and applies a
sample diff with `code_edit.py`.

The recorded run above is dated 2025-11-15, after that change. Its logs are not
in the repository, so it cannot be checked whether that run used the committed
`code_edit.py` or whether any of its builds attempted a diff-block edit.

## Trust boundaries

| Component | Runs as | Trusts | Notes |
| --- | --- | --- | --- |
| Agent (`build_agent/`, host Python) | the invoking user | the LLM API, Docker | Holds the API key. Talking to the Docker daemon is equivalent to root on the host, so the host itself must be disposable. |
| Docker daemon | root on the host | | Starts containers with the options in `host_safety.container_security_options()`. |
| Build container | root inside the container, unprivileged on the host | nothing | Runs model-generated commands and third-party build scripts. Has network access for `apt` / `pip`. Sees the repo copy, `/home/tools`, and the patch directory read-only. |
| LLM API | external | | Receives prompts with repository files, build output and error logs. Do not point the agent at private code you would not send to that provider. |

Untrusted input: the target repository, its build scripts, and every command the model
proposes. Trusted input: the repository name and commit given on the command line
(validated), and the configuration in `.env`.

## Verification status (2026-11-28)

| Check | Status |
| --- | --- |
| Unit and host-safety tests (`pytest`, Docker and `subprocess` mocked) | 52 pass, 1 skipped on Windows (symlink / mode-bit check) |
| `code_edit.py` applies a SEARCH/REPLACE block (run directly, no container) | pass |
| Containers start and build without privileged mode | **verified 2026-11-29** on GitHub-hosted runners (runs 46206088264, 46206674163): all three repositories build, `runtest.py` succeeds, no permission errors |
| Diff-block edits inside a container | **verified 2026-11-29**: `code_edit.py` applies a block in the container on all three |
| Any end-to-end result with the current code | **none with the LLM**; the runs above use fixed build commands. The 2025-11-15 table was produced with the old privileged configuration, at a time when the committed `code_edit.py` did not parse |

Representative repositories, chosen before any run: all three passed in the
2025-11-15 run, so a failure would point at the privilege change. They cover CMake +
ctest and Autotools.

| Repository | Commit | 2025-11-15 result |
| --- | --- | --- |
| Blosc/c-blosc2 | `73c1a4c6a052f467dc1ad877fbc5b4788495f730` | pass (CMake, ctest) |
| curl/curl | `c2d973627bab12abc5486a3f37ce40ed16da0641` | pass (CMake) |
| imagemagick/imagemagick | `6ef54db88d0ae476df54eda7e843371bf2aedbfc` | pass (Autotools) |

### Isolated build check (prepared, not run)

`.github/workflows/isolated-build-verify.yml` runs `scripts/verify_isolated_build.py`
once per repository above on a fresh GitHub-hosted runner. No LLM is used: each project
is built with fixed commands through the agent's own `Sandbox` code.

- **Starts only** when a commit is pushed to the branch `verify/isolated-build`:
  `git push origin security/least-privilege-20261128:verify/isolated-build`. No other
  push or pull request triggers it (the manual trigger needs the file on `main`).
- **Permissions:** the job token is `contents: read` on this repository and is not kept
  in the checkout. No repository secrets are referenced, `OPENAI_API_KEY` and
  `ANTHROPIC_API_KEY` are empty (the script refuses to run otherwise), and the LLM API
  hosts are blocked on the runner. Actions are pinned to commits. The runner is
  discarded after the job.
- **Pass criteria**, per repository (recorded in `verify-out/*.json`, uploaded as a
  7-day artifact):
  - least privilege, read back with `docker inspect` on the first and the rollback
    container: not privileged, `no-new-privileges`, `NET_RAW` dropped and nothing added,
    only the patch directory mounted and read-only (writes from the container fail), no
    Docker socket;
  - resource limits: PID limit 4096, memory 6 GB, CPU quota 2, no cpuset pin; job time
    limit 120 minutes, 45 minutes per build step;
  - function: `code_edit.py` applies a diff block inside the container, the agent shell
    reports exit codes, rollback restarts from the committed image, and committed images
    are removed afterwards;
  - build: the configure / build commands exit 0, `runtest.py` reports success, and no
    step output shows a permission error.
- **Cost:** about 60-90 runner minutes for the three jobs (cap 360). A private
  repository on GitHub Free includes 2,000 Linux minutes a month; beyond that Linux
  minutes are billed at about $0.008 each, and only if a payment method and a spending
  limit above $0 are set. Artifact storage is a few MB.
- **Not covered:** the LLM run (`run_build`, step 2 of the 2025 setup), which needs an
  API key as a repository secret and API spending; and build failures caused by the fixed
  commands rather than by permissions (the log separates the two).

### Isolated build check: results (2026-11-29)

| Repository | Least privilege and limits (first and rollback container) | Build | `runtest.py` |
| --- | --- | --- | --- |
| Blosc/c-blosc2 | pass | pass (with `-DBUILD_FUZZERS=OFF`) | pass, 1666/1666 ctest tests |
| curl/curl | pass | pass | pass (no test target found, so artifacts only) |
| imagemagick/imagemagick | pass | pass | pass (no `make test` target, so artifacts only) |

- Read back with `docker inspect` on every container: not privileged, `no-new-privileges`,
  `NET_RAW` dropped and nothing added, PID limit 4096, memory 6 GB, CPU quota 2, no cpuset
  pin, only the patch directory mounted (read-only; writes from the container fail), no
  Docker socket. Rollback restarted from the committed image, and committed images were
  removed afterwards.
- The first run failed c-blosc2 only in its fuzz targets: the OSS-Fuzz image sets
  `LIB_FUZZING_ENGINE` to a library that exists only inside OSS-Fuzz's compile step. The
  library itself built. The second run turned the fuzz targets off.
- **Intermittent agent shell exit codes:** in the second run, `Session.execute('false')`
  returned 0 for ImageMagick; the same check passed for all three in the first run and for
  the other two in the second. This is the pexpect output parsing in
  `utils/sandbox.py`, not the container settings: a failed command can be reported to the
  agent as successful. Not fixed here.
- 29 runner minutes in total (13 + 16), about 70 KB of artifacts. Peak memory and CPU
  inside the containers were not measured; the limits were set and read back.

### Rollback container pinned CPUs 0-15 (fixed)

`switch_to_pre_image()` started the rollback container with `cpuset_cpus='0-15'`. Docker
rejects that on a host with fewer than 16 CPUs, and the old container had already been
removed, so on such a host a rollback left the agent without a container. Memory and
CPU limits are now set in one place (`host_safety.container_resource_options()`: 30g and
min(16, host CPUs) by default, `ABLE_MEM_LIMIT` / `ABLE_CPUS` to override) and applied to
every container, using a CPU quota instead of a CPU pin.

## Known gaps

- Dockerfile generation (`utils/integrate_dockerfile.py`) is experimental.
- `.env.example` lists `ANTHROPIC_API_KEY`; the Claude code path in the agent exists
  but was not used for the recorded results.
- Non-GitHub hosts in ARVO-Meta are not cloned.

## Credits and license

ABLE is a derivative of Repo2Run by Bytedance Ltd. (paper:
[arXiv:2502.13681](https://arxiv.org/abs/2502.13681)), distributed under the Apache
License 2.0 (`LICENSE`). Upstream copyright headers are kept in the source files.

## Development process (AI-assisted)

Built with AI-assisted development: AI coding assistants generated much of the code
and documentation, which was then run, debugged and revised.

- **Verified from the repository history:** 89 commits of the adaptation history are by Jiwon Hwang (kept in a private backup); upstream Repo2Run files keep Bytedance's copyright headers; the unit tests pass.
- **Author's account, not verifiable from the repository:** which parts of the C/C++ adaptation (build-system detection, package and header resolution, error parsing, loop prevention, caching, verification script, sampling experiment) were specified, written or reviewed by me as opposed to generated by the assistants.
