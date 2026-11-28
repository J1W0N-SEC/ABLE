"""The files in build_agent/tools are copied into the build container and run
there as `python /home/tools/<name>.py`. A syntax error in one of them makes
that agent action fail on every run, so check they all parse."""
import ast
from pathlib import Path

import pytest

TOOLS = sorted((Path(__file__).resolve().parents[1] / 'build_agent' / 'tools').glob('*.py'))


def test_tools_directory_found():
    assert any(p.name == 'code_edit.py' for p in TOOLS)


@pytest.mark.parametrize('path', TOOLS, ids=lambda p: p.name)
def test_container_tool_parses(path):
    ast.parse(path.read_text(encoding='utf-8'), filename=str(path))


def test_code_edit_applies_search_replace_block(tmp_path):
    import subprocess
    import sys
    code_edit = next(p for p in TOOLS if p.name == 'code_edit.py')
    proj = tmp_path / 'proj'
    proj.mkdir()
    src = proj / 'a.c'
    src.write_text('int main(void) {\n    int x = 1;\n    return x;\n}\n')
    patch = tmp_path / 'patch.txt'
    patch.write_text(f'{src}\n<<<<<<< SEARCH\n    int x = 1;\n=======\n    int x = 2;\n>>>>>>> REPLACE\n')
    result = subprocess.run([sys.executable, str(code_edit), '-t', str(patch), '-p', str(proj)],
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    assert 'Succeed Patch' in result.stdout
    assert src.read_text() == 'int main(void) {\n    int x = 2;\n    return x;\n}\n'
