# Migration notes

Imported from https://github.com/J1w0n-H/ABLE at `586fdc35658d03ab7848b89f1da52addead78dde`
(branch `main`; the old `master` branch is kept only in the local backup) with a
fresh Git history.

- README rewritten: removed committed merge-conflict markers, unsupported figures
  ("95%+", "80%", "80-100% faster", "Production Ready"), and corrected the sample
  count (10 sampled, 8 cloned and attempted, 6 passed).
- `scripts/test_random_5.sh` renamed to `scripts/test_random_sample.sh`; the
  hardcoded `/root/Git/ARVO-Meta` path is now `ARVO_META_PATH` (default
  `~/ARVO-Meta/...`), and `SAMPLE_COUNT` / `MAX_TURNS` can be set from the environment.
- Added `tests/test_parsers.py` (10 unit tests). `make test` previously pointed at a
  `tests/` directory that did not exist.
- `pyproject.toml`: pytest no longer requires pytest-cov by default; URLs pointed at a
  nonexistent `bytedance/able` repository; authors credit both Repo2Run and the
  adaptation; `VERSION` aligned with the package version (1.0.0).
- `tools/runtest.py` banner renamed from "ARVO2.0" to "ABLE".
