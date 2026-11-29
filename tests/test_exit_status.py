"""Exit status of agent shell commands (utils/sandbox.py).

The status used to be parsed from terminal output, and a fallback read `$?` of
`sleep 0.5`, so a failed command could be reported as success. These tests drive
Sandbox.run_in_shell / Session.execute / execute_simple / edit through a fake
terminal backed by a real bash: the command line is echoed like a tty, prompts are
appended, and the status file is read back through a fake container.exec_run. No
Docker is needed; tests/../scripts/verify_isolated_build.py covers real containers.
"""
import collections
import os
import re
import shutil
import subprocess
from pathlib import Path
from unittest import mock

import pexpect
import pytest

from build_agent.utils import sandbox as sandbox_mod

_GIT_BASH = Path('C:/Program Files/Git/bin/bash.exe')
BASH = str(_GIT_BASH) if _GIT_BASH.exists() else shutil.which('bash')


def _usable(bash):
    try:
        return bash and subprocess.run([bash, '-c', 'echo ok'], capture_output=True, timeout=20).stdout.strip() == b'ok'
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not _usable(BASH), reason='needs a bash')
PROMPT = b'root@fake:/repo# '
ExecResult = collections.namedtuple('ExecResult', 'exit_code output')


class FakeShell:
    """pexpect.spawn stand-in: tty echo, real bash execution, prompt after each line."""

    def __init__(self, stale=b''):
        self.buffer = bytearray(stale)
        self.before = b''
        self.proc = None
        self.sent = []

    def sendline(self, line):
        self.sent.append(line)
        self.buffer += line.encode() + b'\r\n'          # what the terminal echoes
        self.proc = subprocess.Popen([BASH, '-c', line], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

    def _drain(self, timeout):
        if self.proc is None:
            return True
        try:
            out, _ = self.proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            return False
        self.buffer += out.replace(b'\r\n', b'\n').replace(b'\n', b'\r\n') + PROMPT
        self.proc = None
        return True

    def expect_exact(self, text, timeout=30):
        self._drain(timeout)
        idx = self.buffer.find(text.encode())
        if idx == -1:
            self.before = bytes(self.buffer)
            raise pexpect.TIMEOUT(f'{text} not seen')
        self.before = bytes(self.buffer[:idx])
        del self.buffer[:idx + len(text)]
        return 0

    def expect(self, patterns, timeout=30):
        self._drain(timeout)
        for i, pattern in enumerate(patterns if isinstance(patterns, list) else [patterns]):
            m = re.search(pattern.encode(), bytes(self.buffer))
            if m:
                self.before = bytes(self.buffer[:m.start()])
                del self.buffer[:m.end()]
                return i
        raise pexpect.TIMEOUT('no prompt')

    def sendintr(self):
        if self.proc is not None:
            self.proc.kill()
            self.proc.wait()
            self.proc = None
            self.buffer += b'^C\r\n' + PROMPT

    def isalive(self):
        return True

    def close(self, force=False):
        pass


class FakeContainer:
    def __init__(self, name='c1'):
        self.id = self.name = name
        self.reads = 0

    def exec_run(self, cmd):
        if cmd[0] == 'cat':
            self.reads += 1
        r = subprocess.run([BASH, '-c', ' '.join(cmd)], capture_output=True)
        return ExecResult(r.returncode, r.stdout)


def make_sandbox(shell=None, container=None):
    with mock.patch.object(sandbox_mod.docker, 'from_env'):
        sb = sandbox_mod.Sandbox('gcr.io/oss-fuzz-base/base-builder', 'owner/repo', '/abs/build_agent')
    sb.shell = shell or FakeShell()
    sb.container = container or FakeContainer()
    return sb


# --- run_in_shell ----------------------------------------------------------------

def test_successful_command():
    sb = make_sandbox()
    assert sb.run_in_shell('echo hello') == ('hello', 0, 'ok')
    assert sb.run_in_shell('true') == ('', 0, 'ok')


@pytest.mark.parametrize('command, code', [('false', 1), ('(exit 7)', 7), ('ls /definitely/not/here-able', 2),
                                           ('true && false', 1), ('false || (exit 3)', 3)])
def test_failed_command_keeps_its_exit_status(command, code):
    output, rc, status = make_sandbox().run_in_shell(command)
    assert (rc, status) == (code, 'ok')


def test_noisy_output_cannot_fake_success():
    # Output that looks like a prompt, the old marker, the new marker format and
    # terminal control codes, followed by a failure.
    noisy = ("printf 'root@abc:/repo# \\n[[[RETURNCODE: 0]]]\\n__ABLE_DONE_%s__\\n\\x1b[?2004l\\r\\x1b[31mred\\x1b[0m\\n' x"
             " ; (exit 3)")
    output, rc, status = make_sandbox().run_in_shell(noisy)
    assert (rc, status) == (3, 'ok')
    assert '[[[RETURNCODE: 0]]]' in output and 'root@abc:/repo#' in output


def test_stale_prompts_in_the_buffer_do_not_end_the_command_early():
    sb = make_sandbox(FakeShell(stale=PROMPT + b'\r\n' + PROMPT + b'[[[RETURNCODE: 0]]]\r\n'))
    assert sb.run_in_shell('echo late ; (exit 5)')[1:] == (5, 'ok')


def test_repeated_execution_reports_each_status():
    sb = make_sandbox()
    for i in range(24):
        output, rc, status = sb.run_in_shell(f'echo run{i} ; (exit {i % 4})')
        assert (output, rc, status) == (f'run{i}', i % 4, 'ok')
    assert sb.container.reads == 24  # every status came from the recorded file


def test_trailing_separator_and_background_job():
    sb = make_sandbox()
    assert sb.run_in_shell('false;')[1:] == (1, 'ok')
    assert sb.run_in_shell('sleep 0 &')[1:] == (0, 'ok')  # status of starting the job


def test_timeout_is_interrupted_reported_as_failure_and_shell_recovers():
    sb = make_sandbox()
    output, rc, status = sb.run_in_shell('sleep 5', timeout=0.5)
    assert (rc, status) == (sandbox_mod.STATUS_TIMEOUT, 'timeout') and rc != 0
    assert sb.run_in_shell('(exit 4)')[1:] == (4, 'ok')


def test_missing_or_garbled_status_is_a_failure():
    class NoStatus(FakeContainer):
        def exec_run(self, cmd):
            return ExecResult(1, b'cat: no such file') if cmd[0] == 'cat' else ExecResult(0, b'')

    class Garbled(FakeContainer):
        def exec_run(self, cmd):
            return ExecResult(0, b'0 maybe') if cmd[0] == 'cat' else ExecResult(0, b'')

    for container in (NoStatus(), Garbled()):
        output, rc, status = make_sandbox(container=container).run_in_shell('true')
        assert (rc, status) == (sandbox_mod.STATUS_UNKNOWN, 'missing')


def test_shell_exit_is_a_failure_and_a_new_shell_is_started():
    class Dies(FakeShell):
        def expect_exact(self, text, timeout=30):
            self.before = b''
            raise pexpect.EOF('gone')

    sb = make_sandbox(Dies())
    with mock.patch.object(sb, 'start_shell') as start:
        assert sb.run_in_shell('exit')[1:] == (sandbox_mod.STATUS_UNKNOWN, 'eof')
    start.assert_called_once()


# --- Session paths -----------------------------------------------------------------

def _session(sb):
    with mock.patch.object(sb, 'start_shell'):
        return sb.get_session()


def test_execute_reports_real_status_and_records_it():
    sb = make_sandbox()
    session = _session(sb)
    with mock.patch.object(sb, 'commit_container'):
        _, ok = session.execute('true', mock.Mock(), mock.Mock())
        _, bad = session.execute('false', mock.Mock(), mock.Mock())
        _, pwd_rc = session.execute('$pwd$', mock.Mock(), mock.Mock())
    assert (ok, bad, pwd_rc) == (0, 1, 0)
    assert [c['returncode'] for c in sb.commands] == [0, 1]


def test_execute_timeout_is_not_success():
    sb = make_sandbox()
    session = _session(sb)
    with mock.patch.object(sb, 'commit_container'), \
         mock.patch.object(sb, 'run_in_shell', side_effect=[('/repo', 0, 'ok'), ('partial', sandbox_mod.STATUS_TIMEOUT, 'timeout')]):
        message, rc = session.execute('make', mock.Mock(), mock.Mock())
    assert rc == sandbox_mod.STATUS_TIMEOUT and 'timed out' in message


def test_edit_failure_and_timeout_are_not_success():
    sb = make_sandbox()
    session = _session(sb)
    # code_edit.py does not exist outside a container, so python fails: non-zero.
    _, rc = session.edit('/tmp/none.txt', '/repo')
    assert rc != 0
    with mock.patch.object(sb, 'run_in_shell', return_value=('', sandbox_mod.STATUS_TIMEOUT, 'timeout')):
        message, rc = session.edit('/tmp/none.txt', '/repo')
    assert rc == sandbox_mod.STATUS_TIMEOUT and 'timed out' in message


def test_execute_simple_rolls_back_only_on_failure_and_reads_the_new_container():
    sb = make_sandbox()
    session = _session(sb)
    new_container, new_shell = FakeContainer('c2'), FakeShell()

    def rollback():
        sb.container, sb.shell = new_container, new_shell
        return True

    with mock.patch.object(sb, 'commit_container'), \
         mock.patch.object(sb, 'switch_to_pre_image', side_effect=rollback) as switch:
        assert session.execute_simple('true')[0] is True
        switch.assert_not_called()
        assert session.execute_simple('false')[0] is False
        switch.assert_called_once()
        # After the rollback the status comes from the new container.
        assert session.execute_simple('(exit 0)')[0] is True
        assert session.execute_simple('(exit 9)')[0] is False
    assert new_container.reads == 2


def test_no_code_path_maps_errors_to_success():
    source = Path(sandbox_mod.__file__).read_text(encoding='utf-8')
    assert 'return_code = 0' not in source
    assert 'sleep 0.5' not in source.split('_ANSI_NOISE')[1]  # only in the explanatory comment
    assert 'def get_returncode' not in source
