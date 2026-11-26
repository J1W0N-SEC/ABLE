"""Unit tests for the pure parsing helpers the agent loop depends on.

These run without Docker, network access or an LLM key.
"""
from build_agent.utils.error_parser import extract_critical_errors
from build_agent.utils.parser.parse_command import (
    extract_commands,
    match_apt_install,
    match_run_cmake,
    match_run_make,
    match_runtest,
)
from build_agent.utils.split_cmd import split_cmd_statements


class TestSplitCmd:
    def test_splits_and_chain(self):
        assert split_cmd_statements("cd /repo && ./configure && make -j4") == [
            "cd /repo",
            "./configure",
            "make -j4",
        ]

    def test_keeps_quoted_operators_together(self):
        cmd = "echo 'a && b' ; ls"
        assert split_cmd_statements(cmd) == [cmd]


class TestExtractCommands:
    def test_reads_fenced_bash_block(self):
        text = "### Action:\n```bash\napt-get install -y zlib1g-dev\n```\n"
        assert extract_commands(text) == ["apt-get install -y zlib1g-dev"]

    def test_no_block_means_no_commands(self):
        assert extract_commands("### Thought: nothing to run yet") == []


class TestToolMatchers:
    """The agent exposes pseudo-commands such as `run_make` and `apt_install <pkg>`."""

    def test_run_make_and_cmake(self):
        assert match_run_make("run_make")
        assert match_run_cmake("  run_cmake  ")
        assert not match_run_cmake("cmake -S . -B build")

    def test_apt_install_extracts_package(self):
        assert match_apt_install("apt_install zlib1g-dev") == {"package_name": "zlib1g-dev"}

    def test_apt_install_rejects_raw_apt_get(self):
        assert match_apt_install("apt-get install -y zlib1g-dev") == -1

    def test_runtest(self):
        assert match_runtest("runtest")
        assert not match_runtest("python /home/tools/runtest.py")


class TestCriticalErrors:
    def test_missing_header_suggests_dev_package_then_retry(self):
        out = "foo.c:1:10: fatal error: zlib.h: No such file or directory\ncompilation terminated."
        msg = extract_critical_errors(out, 1, "make")
        assert "zlib.h: No such file or directory" in msg
        assert "apt-get install -y zlib1g-dev && make" in msg

    def test_command_not_found_is_reported(self):
        msg = extract_critical_errors("bash: cmake: command not found", 127, "cmake .")
        assert "cmake: command not found" in msg
