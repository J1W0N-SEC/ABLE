"""Host-side safety helpers shared by the sandbox, the agent loop and main.py.

The agent runs model-generated commands inside a container. These helpers keep
the *host* side narrow: validated inputs, no shell interpolation, a private
patch directory instead of a world-writable fixed path in /tmp, and container
options that do not request privileged mode.

This module is imported both as ``build_agent.utils.host_safety`` and, through
the ``sys.path`` hack in sandbox.py, as plain ``host_safety``. Per-process state
is therefore kept in an environment variable, not a module global, so both
copies agree on the same patch directory.
"""
import os
import re
import stat
import tempfile

# Same two-component shape download_repo() already required, restricted to the
# characters GitHub allows in owner and repository names.
_FULL_NAME_RE = re.compile(r'^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$')
_SHA_RE = re.compile(r'^[0-9a-fA-F]{4,40}$')

PATCH_DIR_ENV = 'ABLE_PATCH_DIR'
DEFAULT_PIDS_LIMIT = 4096
DEFAULT_MEM_LIMIT = '30g'
DEFAULT_MAX_CPUS = 16


def validate_full_name(full_name):
    if not isinstance(full_name, str) or not _FULL_NAME_RE.match(full_name):
        raise ValueError(f'Invalid repository name {full_name!r}: expected owner/repo')
    if any(part in ('.', '..') or part.startswith('-') for part in full_name.split('/')):
        raise ValueError(f'Invalid repository name {full_name!r}')
    return full_name


def validate_sha(sha):
    if not isinstance(sha, str) or not _SHA_RE.match(sha):
        raise ValueError(f'Invalid commit {sha!r}: expected a 4-40 character hex SHA')
    return sha


def _check_private_dir(path):
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise RuntimeError(f'{PATCH_DIR_ENV}={path} is not a real directory')
    if os.name != 'posix':
        return  # ABLE targets Linux hosts; Windows has no meaningful mode bits here.
    if st.st_uid != os.getuid():
        raise RuntimeError(f'{PATCH_DIR_ENV}={path} is not owned by the current user')
    if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise RuntimeError(f'{PATCH_DIR_ENV}={path} is writable by other users')


def patch_dir():
    """Directory for diff files the container reads through a read-only mount.

    Created once per process with mkdtemp (unpredictable name, owned by the
    current user) and shared with child modules through ABLE_PATCH_DIR. It is
    0755 so container root can read it under rootless Docker / userns-remap,
    but only the current user can write to it.
    """
    path = os.environ.get(PATCH_DIR_ENV)
    if path:
        _check_private_dir(path)
        return path
    path = tempfile.mkdtemp(prefix='able-patch-')
    os.chmod(path, 0o755)
    os.environ[PATCH_DIR_ENV] = path
    return path


def patch_volume():
    """Docker volume mapping for the patch directory (same path, read-only)."""
    path = patch_dir()
    return {path: {'bind': path, 'mode': 'ro'}}


def container_security_options():
    """Keyword arguments applied to every containers.run() call.

    Defaults drop privileged mode. Builds that genuinely need an extra
    capability (for example SYS_PTRACE for gdb attach) can opt in per run with
    ABLE_CONTAINER_CAP_ADD=SYS_PTRACE instead of granting everything.
    """
    pids_limit = int(os.getenv('ABLE_PIDS_LIMIT', str(DEFAULT_PIDS_LIMIT)))
    options = {
        'privileged': False,
        'security_opt': ['no-new-privileges:true'],
        'cap_drop': ['NET_RAW'],
        'pids_limit': pids_limit,
    }
    cap_add = [c.strip().upper() for c in os.getenv('ABLE_CONTAINER_CAP_ADD', '').split(',') if c.strip()]
    if cap_add:
        options['cap_add'] = cap_add
    options.update(container_resource_options())
    return options


def container_resource_options():
    """Memory and CPU limits, the same for the first container and every rollback.

    The rollback container used to pin cpuset_cpus='0-15'. Docker rejects that on a
    host with fewer than 16 CPUs, and switch_to_pre_image() had already removed the
    old container, so after the first failed command the agent had no container
    left. A CPU quota (nano_cpus) works on any host. ABLE_MEM_LIMIT / ABLE_CPUS
    override the defaults (30g, and min(16, CPUs on the host)).
    """
    cpus = float(os.getenv('ABLE_CPUS', str(min(DEFAULT_MAX_CPUS, os.cpu_count() or 1))))
    return {
        'mem_limit': os.getenv('ABLE_MEM_LIMIT', DEFAULT_MEM_LIMIT),
        'nano_cpus': int(cpus * 1_000_000_000),
    }
