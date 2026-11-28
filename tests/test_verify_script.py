"""scripts/verify_isolated_build.py must build exactly the pre-selected commits and
refuse to run with LLM credentials. The workflow must not reference secrets."""
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import verify_isolated_build as v  # noqa: E402


def test_commits_match_readme_and_workflow():
    readme = (ROOT / 'README.md').read_text(encoding='utf-8')
    workflow = (ROOT / '.github/workflows/isolated-build-verify.yml').read_text(encoding='utf-8')
    for repo, (sha, _) in v.REPOS.items():
        assert re.search(rf'\| {re.escape(repo)} \| `{sha}` \|', readme, re.I), repo
        assert f'repo: {repo}\n            sha: {sha}' in workflow, repo


def test_workflow_is_least_privilege():
    workflow = (ROOT / '.github/workflows/isolated-build-verify.yml').read_text(encoding='utf-8')
    assert 'secrets.' not in workflow
    assert re.search(r'^permissions:\n  contents: read\n', workflow, re.M)
    assert 'branches: [verify/isolated-build]' in workflow
    assert 'pull_request' not in workflow
    for uses in re.findall(r'uses: (\S+)', workflow):
        assert re.search(r'@[0-9a-f]{40}$', uses), uses  # pinned to a commit


def test_refuses_llm_credentials():
    sha = v.REPOS['curl/curl'][0]
    r = subprocess.run([sys.executable, str(ROOT / 'scripts/verify_isolated_build.py'), 'curl/curl', sha],
                       capture_output=True, text=True, env={**os.environ, 'OPENAI_API_KEY': 'x'})
    assert r.returncode != 0 and 'without LLM credentials' in r.stderr


def test_memory_parsing():
    assert v._bytes('6g') == 6 * 1024 ** 3
    assert v._bytes('512m') == 512 * 1024 ** 2
