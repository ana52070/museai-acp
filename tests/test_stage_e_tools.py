"""阶段 E 本地工具与后台进程行为验收。"""
from __future__ import annotations

import ctypes
import os
import sys
import threading
import time
from pathlib import Path

import pytest

from museai_acp.security import ApprovalMode, should_auto_approve
from museai_acp.tools import dispatch_tool


def test_glob_recursive_noise_limit_and_order(tmp_path):
    for relative in ('src/a.py', 'src/nested/b.py', 'node_modules/no.py', '.git/no.py'):
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text('x')
    os.utime(tmp_path / 'src/a.py', (1, 1))
    result = dispatch_tool(str(tmp_path), 'glob_files', {'pattern': '**/*.py', 'max_results': 1})
    assert result.ok
    assert 'src/nested/b.py' in result.output
    assert 'src/a.py' not in result.output
    assert result.meta['total'] == 2
    assert '2' in result.output


@pytest.mark.parametrize('arguments', [
    {'pattern': '../*.py'}, {'pattern': '**/*', 'path': '..'},
    {'pattern': 'C:/Windows/*'}, {'pattern': '/etc/*'},
])
def test_glob_refuses_escape(tmp_path, arguments):
    assert not dispatch_tool(str(tmp_path), 'glob_files', arguments).ok


def test_write_requires_read_and_records_normalized_path(tmp_path):
    reads = set()
    created = dispatch_tool(str(tmp_path), 'write_file', {'path': 'a.txt', 'content': 'one'}, read_files=reads)
    assert created.ok and created.diff and '+one' in created.diff
    denied = dispatch_tool(str(tmp_path), 'write_file', {'path': 'a.txt', 'content': 'two'}, read_files=reads)
    assert not denied.ok and 'read_file' in denied.output
    assert dispatch_tool(str(tmp_path), 'read_file', {'path': './a.txt'}, read_files=reads).ok
    assert os.path.normcase(str((tmp_path / 'a.txt').resolve())) in reads
    changed = dispatch_tool(str(tmp_path), 'write_file', {'path': 'a.txt', 'content': 'two'}, read_files=reads)
    assert changed.ok and '-one' in changed.diff and '+two' in changed.diff
    assert (tmp_path / 'a.txt').read_text() == 'two'


def _command(tmp_path: Path, source: str):
    script = tmp_path / f'run_{time.monotonic_ns()}.py'
    script.write_text(source, encoding='utf-8')
    return f'"{sys.executable}" -u "{script}"'


def test_background_incremental_wait_and_exit(tmp_path):
    from museai_acp.background import BackgroundManager
    manager = BackgroundManager(str(tmp_path))
    try:
        command = _command(tmp_path, "import time,sys\nprint('first',flush=True)\ntime.sleep(.5)\nprint('second',flush=True)\nsys.exit(7)")
        started = dispatch_tool(str(tmp_path), 'run_shell', {'command': command, 'background': True}, background_manager=manager)
        assert started.ok
        shell_id = started.meta['shell_id']
        parts = [started.output]
        for _ in range(20):
            result = manager.output(shell_id, 1)
            parts.append(result.output)
            if result.meta['status'] == 'exited':
                break
        assert result.meta['exit_code'] == 7
        assert ''.join(parts).count('first') == 1
        assert ''.join(parts).count('second') == 1
        assert manager.output(shell_id).meta['new_bytes'] == 0
        assert not manager.output('unknown').ok
        assert not manager.output(shell_id, 61).ok
    finally:
        manager.close()


def test_background_buffer_and_concurrent_limit(tmp_path):
    from museai_acp.background import BackgroundManager, BoundedOutput
    buffer = BoundedOutput(64)
    buffer.append(b'a' * 100)
    assert buffer.size <= 64
    body, cursor, dropped = buffer.since(0)
    assert body == b'a' * 64 and dropped == 36 and cursor == 100
    manager = BackgroundManager(str(tmp_path), max_processes=1, output_limit=64)
    try:
        result = manager.start(_command(tmp_path, "import time\nprint('x'*1000,flush=True)\ntime.sleep(30)"))
        assert result.ok
        assert not manager.start('echo rejected').ok
        shell_id = result.meta['shell_id']
        time.sleep(.2)
        output = manager.output(shell_id)
        assert 'discarded' in result.output + output.output
        assert output.meta['buffer_bytes'] <= 64
        assert manager.kill(shell_id).ok
        assert manager.list()[0]['status'] == 'exited'
    finally:
        manager.close()


def test_glob_zero_depth_and_single_star(tmp_path):
    (tmp_path / 'a.py').write_text('x')
    (tmp_path / 'nested').mkdir()
    (tmp_path / 'nested/b.py').write_text('x')
    result = dispatch_tool(str(tmp_path), 'glob_files', {'pattern': '**/*.py'})
    assert result.meta['total'] == 2
    assert dispatch_tool(str(tmp_path), 'glob_files', {'pattern': '*.py'}).meta['total'] == 1


def test_foreground_large_output_is_bounded_and_drained(tmp_path):
    from museai_acp.tools import run_shell
    command = _command(tmp_path, "import sys\nsys.stdout.write('A'*1500000+'THE_END')")
    result = run_shell(str(tmp_path), command)
    assert result.ok
    assert 'discarded' in result.output and 'THE_END' in result.output
    assert len(result.output) <= 8000


def test_background_fast_exit_and_closed_manager(tmp_path):
    from museai_acp.background import BackgroundManager
    manager = BackgroundManager(str(tmp_path))
    try:
        for _ in range(10):
            result = manager.start('echo fast')
            assert result.ok
            shell_id = result.meta['shell_id']
            deadline = time.monotonic() + 3
            while manager.output(shell_id, .1).meta['status'] != 'exited':
                assert time.monotonic() < deadline
        assert len(manager.list()) == 10
    finally:
        manager.close()
    assert not manager.start('echo denied').ok


@pytest.mark.skipif(os.name != 'nt', reason='Windows Job Object 后代清理验收')
def test_background_close_after_parent_exits(tmp_path):
    from museai_acp.background import BackgroundManager
    child_script = tmp_path / 'detached.py'
    child_script.write_text('import time\ntime.sleep(90)')
    pid_file = tmp_path / 'detached.pid'
    command = _command(tmp_path, f'import subprocess,sys\nfrom pathlib import Path\np = subprocess.Popen([sys.executable, {str(child_script)!r}], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\nPath({str(pid_file)!r}).write_text(str(p.pid))')
    manager = BackgroundManager(str(tmp_path))
    try:
        result = manager.start(command)
        assert result.ok
        for _ in range(100):
            if pid_file.exists():
                break
            time.sleep(.03)
        child_pid = int(pid_file.read_text())
        deadline = time.monotonic() + 3
        while manager.output(result.meta['shell_id'], .1).meta['status'] != 'exited':
            assert time.monotonic() < deadline
        assert _pid_alive(child_pid)
        manager.close()
        assert _wait_pid_dead(child_pid)
    finally:
        manager.close()


def _pid_alive(pid):
    if os.name == 'nt':
        from ctypes import wintypes

        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL
        handle = kernel.OpenProcess(0x100000, False, pid)
        if not handle:
            return ctypes.get_last_error() == 5
        try:
            return kernel.WaitForSingleObject(handle, 0) == 0x102
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _wait_pid_dead(pid, timeout=3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return True
        time.sleep(.03)
    return not _pid_alive(pid)


@pytest.mark.parametrize('action', ['kill', 'close'])
def test_background_kills_process_tree(tmp_path, action):
    from museai_acp.background import BackgroundManager
    child_script = tmp_path / 'child.py'
    child_script.write_text('import time\ntime.sleep(90)')
    pid_file = tmp_path / 'child.pid'
    command = _command(tmp_path, f'import subprocess,sys,time\nfrom pathlib import Path\np = subprocess.Popen([sys.executable, {str(child_script)!r}])\nPath({str(pid_file)!r}).write_text(str(p.pid))\ntime.sleep(90)')
    manager = BackgroundManager(str(tmp_path))
    try:
        result = manager.start(command)
        assert result.ok
        for _ in range(100):
            if pid_file.exists():
                break
            time.sleep(.03)
        child_pid = int(pid_file.read_text())
        assert _pid_alive(child_pid)
        if action == 'kill':
            assert manager.kill(result.meta['shell_id']).ok
        else:
            manager.close()
        assert _wait_pid_dead(child_pid)
    finally:
        manager.close()


@pytest.mark.parametrize('tool', ['glob_files', 'shell_output', 'kill_shell'])
@pytest.mark.parametrize('mode', [ApprovalMode.ASK, ApprovalMode.READ_ONLY, ApprovalMode.AUTO])
def test_stage_e_readonly_and_cleanup_tools_auto_approve(tool, mode):
    assert should_auto_approve(tool, mode=mode)


def test_shell_output_wait_honors_cancellation(tmp_path):
    from museai_acp.background import BackgroundManager
    manager = BackgroundManager(str(tmp_path))
    try:
        started = dispatch_tool(
            str(tmp_path), 'run_shell',
            {'command': _command(tmp_path, 'import time\ntime.sleep(30)'), 'background': True},
            background_manager=manager,
        )
        assert started.ok
        shell_id = started.meta['shell_id']
        cancel_event = threading.Event()
        timer = threading.Timer(0.1, cancel_event.set)
        t0 = time.monotonic()
        timer.start()
        try:
            result = dispatch_tool(
                str(tmp_path), 'shell_output',
                {'shell_id': shell_id, 'wait_sec': 60},
                cancel_event=cancel_event, background_manager=manager,
            )
        finally:
            timer.cancel()
        assert time.monotonic() - t0 < 1.5
        assert result.ok and result.meta['status'] == 'running'
    finally:
        manager.close()


def test_glob_accepts_dot_slash_and_null_max_results(tmp_path):
    (tmp_path / 'src').mkdir()
    (tmp_path / 'src' / 'a.py').write_text('x')
    result = dispatch_tool(
        str(tmp_path), 'glob_files',
        {'pattern': './src/**/*.py', 'max_results': None},
    )
    assert result.ok and result.meta['total'] == 1
    assert 'src/a.py' in result.output
