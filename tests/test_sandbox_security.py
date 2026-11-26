"""Static regression checks; no Docker daemon or API key needed."""
import ast
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "build_agent/utils/sandbox.py"


def test_no_privileged_container_launch():
    calls = [n for n in ast.walk(ast.parse(SOURCE.read_text(encoding="utf-8")))
             if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
             and n.func.attr == "run" and isinstance(n.func.value, ast.Attribute)
             and n.func.value.attr == "containers"]
    assert len(calls) == 3
    for call in calls:
        args = {k.arg: k.value for k in call.keywords}
        assert ast.literal_eval(args["privileged"]) is False
        assert "no-new-privileges:true" in ast.literal_eval(args["security_opt"])
        assert "NET_RAW" in ast.literal_eval(args["cap_drop"])
        assert ast.literal_eval(args["pids_limit"]) == 512


def test_no_host_permission_changes_or_global_image_cleanup():
    source = SOURCE.read_text(encoding="utf-8")
    assert "chmod -R 777" not in source
    assert "sudo chown" not in source
    cls = next(n for n in ast.parse(source).body if isinstance(n, ast.ClassDef) and n.name == "Sandbox")
    assert not any(isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
                   and n.func.id == "delete_dangling_image" for n in ast.walk(cls))


def test_container_copy_uses_argument_lists():
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
             and isinstance(n.func, ast.Attribute) and n.func.attr == "run"
             and n.args and isinstance(n.args[0], ast.List)
             and len(n.args[0].elts) >= 2
             and all(isinstance(x, ast.Constant) for x in n.args[0].elts[:2])
             and [x.value for x in n.args[0].elts[:2]] == ["docker", "cp"]]
    assert len(calls) == 3
    assert all(not any(k.arg == "shell" and ast.literal_eval(k.value) for k in n.keywords) for n in calls)
