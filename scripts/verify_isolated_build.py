#!/usr/bin/env python3
"""One-off check that ABLE's build containers work without privileged mode.

No LLM is involved: each pre-selected repository is built with fixed commands, through
the same Sandbox code path the agent uses (image build, docker cp, pexpect shell,
commit and rollback, code_edit.py, runtest.py). Meant for a disposable Linux host with
Docker, such as the GitHub Actions job in .github/workflows/isolated-build-verify.yml.

    python scripts/verify_isolated_build.py Blosc/c-blosc2 73c1a4c6... --out out/

Writes <out>/<owner>_<repo>.json and .log. Exit code 1 if any check fails.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from build_agent.main import download_repo  # noqa: E402
from build_agent.utils import host_safety  # noqa: E402
from build_agent.utils.sandbox import Sandbox  # noqa: E402
from build_agent.utils.conflict_list import ConflictList  # noqa: E402
from build_agent.utils.waiting_list import WaitingList  # noqa: E402

# Chosen before any run (README, "Verification status"). Commands are the usual
# configure / build steps for each project; runtest.py then runs the tests the same
# way it does for the agent.
REPOS = {
    'Blosc/c-blosc2': ('73c1a4c6a052f467dc1ad877fbc5b4788495f730', [
        # The OSS-Fuzz image sets LIB_FUZZING_ENGINE, which only exists inside OSS-Fuzz's
        # own compile step; the fuzz targets are not part of the library build.
        'cmake -S /repo -B /repo/build -DCMAKE_BUILD_TYPE=Release -DBUILD_FUZZERS=OFF',
        'cmake --build /repo/build -j"$(nproc)"',
    ]),
    'curl/curl': ('c2d973627bab12abc5486a3f37ce40ed16da0641', [
        'apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends '
        'libssl-dev libpsl-dev zlib1g-dev',
        'cmake -S /repo -B /repo/build -DCURL_USE_OPENSSL=ON',
        'cmake --build /repo/build -j"$(nproc)"',
    ]),
    'imagemagick/imagemagick': ('6ef54db88d0ae476df54eda7e843371bf2aedbfc', [
        'cd /repo && ./configure --disable-docs',
        'cd /repo && make -j"$(nproc)"',
    ]),
}
STEP_TIMEOUT = 45 * 60
PERMISSION_ERROR = re.compile(r'operation not permitted|permission denied|EPERM|EACCES|'
                              r'cap_[a-z_]+|seccomp|requires privileged', re.I)


class Report:
    def __init__(self, repo, sha, log_path):
        self.data = {'repo': repo, 'sha': sha, 'checks': {}, 'steps': [], 'permission_errors': []}
        self.log = open(log_path, 'w', encoding='utf-8')

    def check(self, name, ok, detail=''):
        self.data['checks'][name] = {'ok': bool(ok), 'detail': detail}
        print(f"{'ok  ' if ok else 'FAIL'} {name}{'' if ok else '  ' + str(detail)}", flush=True)

    def step(self, name, cmd, proc_or_exc, seconds):
        out = proc_or_exc.stdout if hasattr(proc_or_exc, 'stdout') else str(proc_or_exc)
        rc = proc_or_exc.returncode if hasattr(proc_or_exc, 'returncode') else None
        self.log.write(f'\n===== {name}: {cmd}\n{out}\n===== exit {rc} after {seconds:.0f}s\n')
        self.log.flush()
        self.data['steps'].append({'name': name, 'cmd': cmd, 'returncode': rc, 'seconds': round(seconds)})
        for line in (out or '').splitlines():
            if PERMISSION_ERROR.search(line) and len(self.data['permission_errors']) < 50:
                self.data['permission_errors'].append(f'{name}: {line.strip()[:300]}')
        return rc


def docker_exec(cid, cmd, workdir='/repo', timeout=STEP_TIMEOUT):
    return subprocess.run(['docker', 'exec', '-w', workdir, cid, 'bash', '-lc', cmd],
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                          errors='replace', timeout=timeout)


def run_step(report, cid, name, cmd, **kw):
    start = time.time()
    try:
        result = docker_exec(cid, cmd, **kw)
    except subprocess.TimeoutExpired as exc:
        result = exc
    return report.step(name, cmd, result, time.time() - start)


def check_container(report, sandbox, label):
    """Inspect the running container: unprivileged, limited, only the patch mount."""
    info = sandbox.client.api.inspect_container(sandbox.container.id)
    hc = info['HostConfig']
    want_mem = os.environ.get('ABLE_MEM_LIMIT')
    report.check(f'{label}: not privileged', hc.get('Privileged') is False, hc.get('Privileged'))
    report.check(f'{label}: no-new-privileges', 'no-new-privileges:true' in (hc.get('SecurityOpt') or []),
                 hc.get('SecurityOpt'))
    report.check(f'{label}: NET_RAW dropped, nothing added',
                 'NET_RAW' in (hc.get('CapDrop') or []) and not hc.get('CapAdd'),
                 {'drop': hc.get('CapDrop'), 'add': hc.get('CapAdd')})
    report.check(f'{label}: pids limit', hc.get('PidsLimit') == int(os.environ.get('ABLE_PIDS_LIMIT', '4096')),
                 hc.get('PidsLimit'))
    report.check(f'{label}: memory limit set', hc.get('Memory', 0) > 0 and (
        not want_mem or hc['Memory'] == _bytes(want_mem)), hc.get('Memory'))
    report.check(f'{label}: CPU quota set, no cpuset pin', hc.get('NanoCpus', 0) > 0 and not hc.get('CpusetCpus'),
                 {'nano_cpus': hc.get('NanoCpus'), 'cpuset': hc.get('CpusetCpus')})
    mounts = [(m.get('Source'), m.get('Destination'), m.get('RW')) for m in info.get('Mounts', [])]
    patch = os.environ[host_safety.PATCH_DIR_ENV]
    report.check(f'{label}: only the patch directory is mounted, read-only',
                 mounts == [(patch, patch, False)], mounts)
    report.check(f'{label}: Docker socket not mounted',
                 all('docker.sock' not in (s or '') for s, _, _ in mounts), mounts)


def _bytes(text):
    units = {'k': 1024, 'm': 1024 ** 2, 'g': 1024 ** 3}
    text = text.strip().lower()
    return int(float(text[:-1]) * units[text[-1]]) if text[-1] in units else int(text)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('repo', choices=sorted(REPOS))
    ap.add_argument('sha')
    ap.add_argument('--out', default='verify-out')
    args = ap.parse_args()
    sha, commands = REPOS[args.repo]
    if args.sha != sha:
        sys.exit(f'{args.repo}: expected the pre-selected commit {sha}, got {args.sha}')
    for key in ('OPENAI_API_KEY', 'ANTHROPIC_API_KEY'):
        if os.environ.get(key):
            sys.exit(f'{key} is set; this check must run without LLM credentials')

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    stem = args.repo.replace('/', '_')
    report = Report(args.repo, sha, out / f'{stem}.log')
    work = Path(tempfile.mkdtemp(prefix='able-verify-')) / 'build_agent'
    (work / 'utils' / 'repo').mkdir(parents=True)

    sandbox = Sandbox(os.environ.get('ABLE_DOCKER_IMAGE', 'gcr.io/oss-fuzz-base/base-builder'), args.repo, str(work))
    try:
        download_repo(str(work), args.repo, sha, str(work))
        head = subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=work / 'utils' / 'repo' / args.repo / 'repo',
                              capture_output=True, text=True).stdout.strip()
        report.check('checkout at the pre-selected commit', head == sha, head)

        sandbox.start_container()
        cid = sandbox.container.id
        check_container(report, sandbox, 'first container')
        report.check('runs as root inside the container (expected)',
                     docker_exec(cid, 'id -u').stdout.strip() == '0')

        patch = os.environ[host_safety.PATCH_DIR_ENV]
        probe = docker_exec(cid, f'touch {patch}/probe 2>&1; echo rc=$?')
        report.check('patch mount is not writable from the container', 'rc=0' not in probe.stdout, probe.stdout.strip())

        # code_edit.py inside the container, reading its block from the read-only mount.
        docker_exec(cid, "mkdir -p /tmp/able_probe && printf 'int main(void) {\\n    int x = 1;\\n    return x;\\n}\\n'"
                         " > /tmp/able_probe/a.c")
        block = Path(patch) / 'edit_probe.txt'
        block.write_text('/tmp/able_probe/a.c\n<<<<<<< SEARCH\n    int x = 1;\n=======\n    int x = 2;\n'
                         '>>>>>>> REPLACE\n', encoding='utf-8')
        rc = run_step(report, cid, 'code_edit', f'python /home/tools/code_edit.py -t {block} -p /tmp/able_probe')
        edited = docker_exec(cid, 'cat /tmp/able_probe/a.c').stdout
        report.check('code_edit.py applies a diff block in the container', rc == 0 and 'int x = 2;' in edited, rc)

        # Agent shell path (pexpect + docker exec -it), as Configuration uses it.
        session = sandbox.get_session()
        _, rc_ok = session.execute('test -d /repo', WaitingList(), ConflictList())
        _, rc_fail = session.execute('false', WaitingList(), ConflictList())
        report.check('agent shell reports exit codes (0 and 1)', (rc_ok, rc_fail) == (0, 1), (rc_ok, rc_fail))

        # Exit status of agent commands: repeated, noisy output, timeout, failing edit.
        codes = [session.execute(f'(exit {i % 3})', WaitingList(), ConflictList())[1] for i in range(20)]
        report.check('agent shell: 20 repeated commands report their own status',
                     codes == [i % 3 for i in range(20)], codes)
        noisy = "printf 'root@x:/repo# \n[[[RETURNCODE: 0]]]\n__ABLE_DONE_%s__\n' y ; (exit 3)"
        _, rc = session.execute(noisy, WaitingList(), ConflictList())
        report.check('agent shell: prompt-like output does not hide a failure', rc == 3, rc)
        _, rc, status = sandbox.run_in_shell('sleep 60', timeout=3)
        _, rc_after, _ = sandbox.run_in_shell('(exit 4)')
        report.check('agent shell: timeout is a failure and the shell recovers',
                     (rc, status, rc_after) == (124, 'timeout', 4), (rc, status, rc_after))
        _, rc = session.edit('/nonexistent/edit.txt', '/repo')
        report.check('agent edit: a failing edit is not reported as success', rc != 0, rc)

        # Rollback path: commit, then restart from the committed image. Before the
        # resource-limit fix this pinned cpuset 0-15 and failed on smaller hosts.
        sandbox.commit_container()
        rolled = sandbox.switch_to_pre_image()
        report.check('rollback restarts from the committed image',
                     rolled is True and sandbox.container is not None and sandbox.container.id != cid,
                     'container lost after rollback' if sandbox.container is None else rolled)
        if sandbox.container is None:
            raise RuntimeError('no container after rollback')
        cid = sandbox.container.id
        check_container(report, sandbox, 'rollback container')
        report.check('rollback container still has the repository',
                     docker_exec(cid, 'test -f /repo/.git/HEAD && echo yes').stdout.strip() == 'yes')

        # execute_simple rolls back on failure; statuses stay real in the new container.
        ok_false, _ = session.execute_simple('false')
        cid_after = sandbox.container.id if sandbox.container else None
        ok_true, _ = session.execute_simple('true')
        _, rc_fail2 = session.execute('false', WaitingList(), ConflictList())
        report.check('execute_simple: failure rolls back, statuses stay real afterwards',
                     ok_false is False and cid_after not in (None, cid) and ok_true is True and rc_fail2 == 1,
                     (ok_false, cid_after != cid, ok_true, rc_fail2))
        if sandbox.container is None:
            raise RuntimeError('no container after execute_simple rollback')
        cid = sandbox.container.id

        build_ok = True
        for i, cmd in enumerate(commands, 1):
            rc = run_step(report, cid, f'build {i}', cmd)
            if rc != 0:
                build_ok = False
                break
        report.check('build commands succeed', build_ok, report.data['steps'][-1])
        if build_ok:
            rc = run_step(report, cid, 'runtest', 'python /home/tools/runtest.py')
            report.check('runtest.py reports success', rc == 0, rc)
        report.check('no permission errors in any step output', not report.data['permission_errors'],
                     report.data['permission_errors'][:5])
    except Exception as exc:  # recorded, not hidden
        report.check('run completed', False, f'{type(exc).__name__}: {exc}')
    finally:
        committed = list(sandbox.created_images)
        try:
            sandbox.stop_container()
        except Exception as exc:
            report.check('stop_container', False, str(exc))
        left = [i for i in committed if subprocess.run(['docker', 'image', 'inspect', i],
                                                         capture_output=True).returncode == 0]
        report.check('committed images removed', not left, left)
        (out / f'{stem}.json').write_text(json.dumps(report.data, indent=2), encoding='utf-8')
        report.log.close()

    failed = [k for k, v in report.data['checks'].items() if not v['ok']]
    print(f"\n{len(report.data['checks']) - len(failed)}/{len(report.data['checks'])} checks passed")
    sys.exit(1 if failed else 0)


if __name__ == '__main__':
    main()
