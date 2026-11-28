"""Regression tests for host-side safety. No Docker daemon, network or API key.

Docker and subprocess are mocked, so these tests check what ABLE *asks* Docker
and the host to do. They do not prove that a given project still builds with
the reduced privileges; that needs a real build run.
"""
import os
import stat
import subprocess
from pathlib import Path
from unittest import mock

import pytest

from build_agent.utils import host_safety
from build_agent.utils import sandbox as sandbox_mod
from build_agent.utils import agent_util
from build_agent import main as main_mod

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def isolated_patch_dir(monkeypatch):
    monkeypatch.delenv(host_safety.PATCH_DIR_ENV, raising=False)
    monkeypatch.delenv('ABLE_CONTAINER_CAP_ADD', raising=False)
    monkeypatch.delenv('ABLE_PIDS_LIMIT', raising=False)
    yield
    path = os.environ.pop(host_safety.PATCH_DIR_ENV, None)
    if path and os.path.isdir(path):
        for f in os.listdir(path):
            os.remove(os.path.join(path, f))
        os.rmdir(path)


# --- container options -------------------------------------------------------

def test_default_container_options_are_unprivileged():
    opts = host_safety.container_security_options()
    assert opts['privileged'] is False
    assert 'no-new-privileges:true' in opts['security_opt']
    assert 'NET_RAW' in opts['cap_drop']
    assert opts['pids_limit'] == host_safety.DEFAULT_PIDS_LIMIT
    assert 'cap_add' not in opts
    assert opts['mem_limit'] == '30g'
    assert opts['nano_cpus'] == min(16, os.cpu_count() or 1) * 1_000_000_000
    assert 'cpuset_cpus' not in opts


def test_resource_limits_are_configurable(monkeypatch):
    monkeypatch.setenv('ABLE_MEM_LIMIT', '6g')
    monkeypatch.setenv('ABLE_CPUS', '1.5')
    opts = host_safety.container_security_options()
    assert opts['mem_limit'] == '6g'
    assert opts['nano_cpus'] == 1_500_000_000


def test_extra_capabilities_are_explicit_opt_in(monkeypatch):
    monkeypatch.setenv('ABLE_CONTAINER_CAP_ADD', 'sys_ptrace, ')
    monkeypatch.setenv('ABLE_PIDS_LIMIT', '8192')
    opts = host_safety.container_security_options()
    assert opts['cap_add'] == ['SYS_PTRACE']
    assert opts['pids_limit'] == 8192
    assert opts['privileged'] is False


def _sandbox(image='gcr.io/oss-fuzz-base/base-builder'):
    with mock.patch.object(sandbox_mod.docker, 'from_env') as from_env:
        sb = sandbox_mod.Sandbox(image, 'owner/repo', '/abs/build_agent')
    return sb, from_env.return_value


def _assert_hardened_run(kwargs):
    assert kwargs['privileged'] is False
    assert 'no-new-privileges:true' in kwargs['security_opt']
    assert 'NET_RAW' in kwargs['cap_drop']
    assert kwargs['mem_limit'] and kwargs['nano_cpus'] > 0
    assert 'cpuset_cpus' not in kwargs  # rejected by Docker on hosts with < 16 CPUs
    (host, spec), = kwargs['volumes'].items()
    assert spec == {'bind': host, 'mode': 'ro'}
    assert host == os.environ[host_safety.PATCH_DIR_ENV]
    assert host != '/tmp/patch'


@pytest.mark.parametrize('image', ['gcr.io/oss-fuzz-base/base-builder', 'ubuntu:22.04'])
def test_start_container_is_unprivileged_with_readonly_patch_mount(image):
    sb, client = _sandbox(image)
    with mock.patch.object(sb, 'build_image', return_value=True), \
         mock.patch.object(sandbox_mod.subprocess, 'run') as run:
        sb.start_container()
    _assert_hardened_run(client.containers.run.call_args.kwargs)
    for call in run.call_args_list:
        assert isinstance(call.args[0], list) and call.args[0][:2] == ['docker', 'cp']
        assert not call.kwargs.get('shell')


def test_rollback_container_is_unprivileged_with_readonly_patch_mount():
    sb, client = _sandbox()
    sb.container = mock.Mock()
    with mock.patch.object(sb, 'start_shell'):
        assert sb.switch_to_pre_image() is True
    kwargs = client.containers.run.call_args.kwargs
    _assert_hardened_run(kwargs)
    assert kwargs['mem_limit'] == '30g'  # same limits as the first container


def test_stop_container_removes_only_images_it_committed():
    sb, client = _sandbox()
    container = mock.Mock()
    container.commit.side_effect = [mock.Mock(id='sha256:a'), mock.Mock(id='sha256:b')]
    sb.container = container
    sb.commit_container()
    sb.commit_container()
    client.images.remove.side_effect = [None, sandbox_mod.docker.errors.APIError('image is being used')]
    with mock.patch.object(sandbox_mod.subprocess, 'run') as run:
        sb.stop_container()
    assert [c.args[0] for c in client.images.remove.call_args_list] == ['sha256:b', 'sha256:a']
    assert all('dangling' not in ' '.join(c.args[0]) for c in run.call_args_list)
    assert sb.created_images == []


# --- patch directory -----------------------------------------------------------

def test_patch_dir_is_private_and_shared_between_module_copies():
    first = host_safety.patch_dir()
    assert os.path.basename(first).startswith('able-patch-')
    assert host_safety.patch_dir() == first  # env carries it to the other import path
    if os.name == 'posix':
        mode = os.stat(first).st_mode
        assert not mode & (stat.S_IWGRP | stat.S_IWOTH)


@pytest.mark.skipif(os.name != 'posix', reason='mode bits and symlinks checked on Linux hosts')
def test_patch_dir_rejects_symlink_or_world_writable(tmp_path, monkeypatch):
    target = tmp_path / 'target'
    target.mkdir()
    link = tmp_path / 'link'
    link.symlink_to(target)
    monkeypatch.setenv(host_safety.PATCH_DIR_ENV, str(link))
    with pytest.raises(RuntimeError):
        host_safety.patch_dir()
    target.chmod(0o777)
    monkeypatch.setenv(host_safety.PATCH_DIR_ENV, str(target))
    with pytest.raises(RuntimeError):
        host_safety.patch_dir()


def test_save_diff_description_needs_no_sudo_and_uses_patch_dir():
    with mock.patch.object(agent_util.subprocess, 'run') as run:
        path = agent_util.save_diff_description('--- a\n+++ b\n')
    run.assert_not_called()
    assert os.path.dirname(path) == os.environ[host_safety.PATCH_DIR_ENV]
    assert Path(path).read_text() == '--- a\n+++ b\n'
    if os.name == 'posix':
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o644


# --- inputs reaching host commands ----------------------------------------------

def _test_list_pairs():
    for f in (ROOT / 'random_tests').glob('*/test_list.txt'):
        for line in f.read_text().splitlines():
            if line.strip():
                yield line.split()


def test_existing_test_list_entries_still_validate():
    accepted = 0
    for name, sha in _test_list_pairs():
        host_safety.validate_sha(sha)
        try:
            host_safety.validate_full_name(name)
            accepted += 1
        except ValueError:
            # e.g. sourceware.org/git/binutils-gdb: three components, which
            # download_repo() already rejected before this change.
            assert len(name.split('/')) != 2
    assert accepted > 0


@pytest.mark.parametrize('name', ['a/b; rm -rf ~', 'a/$(id)', 'a/b`id`', '../etc', 'a/..', '-x/y', 'a', 'a/b/c', 'a/b c'])
def test_rejects_unsafe_repository_names(name):
    with pytest.raises(ValueError):
        host_safety.validate_full_name(name)


@pytest.mark.parametrize('sha', ['HEAD; id', 'main', '--upload-pack=x', 'abc', 'g' * 40, 'a' * 41])
def test_rejects_unsafe_shas(sha):
    with pytest.raises(ValueError):
        host_safety.validate_sha(sha)


def test_download_repo_rejects_injection_before_running_anything(tmp_path):
    with mock.patch.object(main_mod.subprocess, 'run') as run, \
         mock.patch.object(main_mod.os, 'system') as system:
        with pytest.raises(ValueError):
            main_mod.download_repo(str(tmp_path), 'owner/repo', 'deadbeef; touch /tmp/pwned')
    run.assert_not_called()
    system.assert_not_called()


def test_fresh_clone_uses_argument_lists_without_global_git_config(tmp_path):
    def fake_run(cmd, **kwargs):
        if 'clone' in cmd:
            # git clone fills the existing owner/repo directory
            (Path(kwargs['cwd']) / 'repo' / 'README').write_text('x')
        return subprocess.CompletedProcess(cmd, 0, '', '')

    with mock.patch.object(main_mod.subprocess, 'run', side_effect=fake_run) as run:
        main_mod.download_repo(str(tmp_path), 'owner/repo', 'a' * 40)
    cmds = [c.args[0] for c in run.call_args_list]
    assert ['git', 'checkout', 'a' * 40] in cmds
    clone = next(c for c in cmds if 'clone' in c)
    assert clone[-1] == 'https://github.com/owner/repo.git'
    assert 'http.postBuffer=524288000' in clone  # large-repo setting kept, per command
    for call in run.call_args_list:
        assert isinstance(call.args[0], list)
        assert not call.kwargs.get('shell')
        assert '--global' not in call.args[0]


def test_existing_checkout_reuse_uses_argument_lists(tmp_path):
    repo = tmp_path / 'utils/repo/owner/repo/repo'
    (repo / '.git').mkdir(parents=True)

    def fake_run(cmd, **kwargs):
        stdout = 'b' * 40 + '\n' if cmd[1] == 'rev-parse' else ''
        return subprocess.CompletedProcess(cmd, 0, stdout, '')

    with mock.patch.object(main_mod.subprocess, 'run', side_effect=fake_run) as run:
        main_mod.download_repo(str(tmp_path), 'owner/repo', 'c' * 40)
    cmds = [c.args[0] for c in run.call_args_list]
    assert cmds == [['git', 'rev-parse', 'HEAD'], ['git', 'reset', '--hard', 'HEAD'],
                    ['git', 'clean', '-fdx'], ['git', 'checkout', 'c' * 40]]
    assert not any(c.kwargs.get('shell') for c in run.call_args_list)


# --- source-level invariants ------------------------------------------------------

@pytest.mark.parametrize('rel', ['build_agent/utils/sandbox.py', 'build_agent/utils/agent_util.py',
                                 'build_agent/main.py', 'build_agent/agents/configuration.py'])
def test_no_privileged_or_world_writable_host_operations(rel):
    source = (ROOT / rel).read_text(encoding='utf-8')
    # (sandbox.py's generated Dockerfile runs `git config --global` inside the
    # image; only host-side git config changes are forbidden here.)
    for forbidden in ('privileged=True', 'chmod -R 777', 'sudo ', "'/tmp/patch'", 'git config --global http'):
        assert forbidden not in source, f'{forbidden!r} in {rel}'
