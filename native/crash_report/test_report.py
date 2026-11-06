"""Windows end-to-end regressions; build with blender/build_crash_report.py --test."""
import ast
import ctypes
from ctypes import wintypes as W
import importlib.util
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location('foundry_crash_report',
    ROOT / 'blender/addons/io_scene_foundry/crash_report.py')
reporter = importlib.util.module_from_spec(spec)
spec.loader.exec_module(reporter)
NATIVE = ROOT / 'blender/addons/io_scene_foundry/native'
FIXTURES = ROOT / 'output/crash-report-fixtures'


@unittest.skipUnless(__import__('os').name == 'nt', 'Native crash capture requires Windows')
class CrashReportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import _winapi
        cls.api = _winapi
        cls.kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        cls.kernel.ResumeThread.argtypes = (W.HANDLE,)
        cls.kernel.ResumeThread.restype = W.DWORD
        for suffix in ('', '_x86'):
            if not (FIXTURES / f'crash_fixture{suffix}.exe').is_file():
                raise unittest.SkipTest('Build the disposable fixtures with --test first')

    def setUp(self):
        # Production stays disabled; these regressions explicitly opt in.
        enabled = patch.object(reporter, 'ENABLED', True)
        enabled.start()
        self.addCleanup(enabled.stop)
        folder = ROOT / 'output/crash-report-tests'
        folder.mkdir(parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(prefix='run-', dir=folder)
        self.addCleanup(self.temporary.cleanup)
        self.folder = Path(self.temporary.name)

    def run_child(self, mode, suffix='', *, detach=False, stripped=False):
        fixture = FIXTURES / f'crash_fixture{suffix}.exe'
        if stripped:
            fixture = self.folder / fixture.name
            data = bytearray((FIXTURES / fixture.name).read_bytes())
            pe = struct.unpack_from('<I', data, 60)[0]
            directory = pe + 24 + (96 if suffix else 112)
            struct.pack_into('<II', data, directory + 6 * 8, 0, 0)  # No PDB/debug directory.
            fixture.write_bytes(data)
        command = subprocess.list2cmdline([str(fixture), mode])
        process, thread, pid, _ = self.api.CreateProcess(str(fixture), command, None, None,
            False, 4 | 0x08000000, None, str(self.folder), subprocess.STARTUPINFO())
        monitor = None
        log_path = self.folder / f'{mode}{suffix}.log'
        try:
            with log_path.open('wb', buffering=0) as log, patch.object(reporter.tempfile, 'gettempdir', return_value=str(self.folder)):
                monitor = reporter.start(pid, fixture, self.folder, log)
                self.assertIsNotNone(monitor, 'Crash helper did not attach')
                if detach:
                    monitor.stop()
                    self.assertEqual(monitor.helper.poll(), 0)
                self.assertNotEqual(self.kernel.ResumeThread(thread), 0xffffffff)
                self.assertEqual(self.api.WaitForSingleObject(process, 15000), 0, 'Disposable child did not exit')
                code = self.api.GetExitCodeProcess(process)
                monitor.finish()
                self.assertIsNotNone(monitor.helper.poll(), 'Helper outlived the terminated child')
                self.assertEqual(monitor.helper.returncode, 0)
        finally:
            if monitor and monitor.helper.poll() is None:
                monitor.stop()
            if self.api.GetExitCodeProcess(process) == 259:
                self.api.TerminateProcess(process, 1)
            self.api.CloseHandle(thread)
            self.api.CloseHandle(process)
        return code, log_path.read_text(encoding='utf-8'), list(self.folder.rglob('crash.dmp'))

    def check_dump(self, dumps, code):
        self.assertEqual(len(dumps), 1)
        data = dumps[0].read_bytes()
        self.assertEqual(data[:4], b'MDMP')
        count, directory = struct.unpack_from('<II', data, 8)
        streams = [struct.unpack_from('<III', data, directory + i * 12) for i in range(count)]
        _, _, start = next(stream for stream in streams if stream[0] == 6)  # ExceptionStream
        self.assertEqual(struct.unpack_from('<I', data, start + 8)[0], code)

    def test_unhandled_exception_has_callers_and_valid_dump(self):
        for suffix in ('', '_x86'):
            with self.subTest(architecture=suffix or 'x64'):
                code, text, dumps = self.run_child('crash', suffix)
                self.assertEqual(code, 0xc0000005)
                self.assertIn('fixture_fault', text)
                self.assertIn('fixture_caller', text)
                self.assertIn('fixture.cpp:', text)
                self.assertIn('#3 ', text)
                self.assertEqual(text.count('Foundry native crash report'), 1)
                self.check_dump(dumps, 0xc0000005)
                # Separate the next architecture's artifacts.
                for dump in dumps:
                    shutil.rmtree(dump.parent)

    def test_engine_assertion_is_reported_even_when_exit_code_is_zero(self):
        for suffix in ('', '_x86'):
            with self.subTest(architecture=suffix or 'x64'):
                code, text, dumps = self.run_child('assert', suffix)
                self.assertEqual(code, 0)
                self.assertIn('Engine fatal error / assertion', text)
                self.assertIn('fixture_assert', text)
                self.check_dump(dumps, 0xc0000420)
                for dump in dumps:
                    shutil.rmtree(dump.parent)

    def test_engine_handled_fatal_exception_keeps_original_fault_context(self):
        code, text, dumps = self.run_child('handled-fatal')
        self.assertEqual(code, 0)
        self.assertIn('fixture_fault', text)
        self.assertIn('Attempted to write address 0x1', text)
        self.check_dump(dumps, 0xc0000005)

    def test_application_breakpoint_is_not_mistaken_for_debugger_attachment(self):
        for suffix in ('', '_x86'):
            code, text, dumps = self.run_child('breakpoint', suffix)
            self.assertIn(code, (0x80000003, 0x4000001f))  # Native / WOW64 breakpoint status.
            self.assertIn('Unhandled native exception', text)
            self.check_dump(dumps, 0x80000003)
            for dump in dumps:
                shutil.rmtree(dump.parent)

    def test_success_and_recovered_exceptions_are_silent(self):
        for suffix in ('', '_x86'):
            for mode in ('ok', 'handled'):
                with self.subTest(architecture=suffix or 'x64', mode=mode):
                    code, text, dumps = self.run_child(mode, suffix)
                    self.assertEqual(code, 0)
                    self.assertEqual(text, '')
                    self.assertEqual(dumps, [])
                    self.assertEqual(list(self.folder.rglob('*.dmp')), [])

    def test_detaching_restores_instructions_and_preserves_child(self):
        for suffix in ('', '_x86'):
            code, text, dumps = self.run_child('assert', suffix, detach=True)
            self.assertEqual(code, 0)
            self.assertEqual(text, '')
            self.assertEqual(dumps, [])

    def test_missing_symbols_still_print_offsets_and_unwind_callers(self):
        code, text, dumps = self.run_child('crash', stripped=True)
        self.assertEqual(code, 0xc0000005)
        self.assertIn('crash_fixture.exe+0x', text)
        self.assertIn('#3 ', text)
        self.assertNotIn('fixture.cpp:', text)
        self.check_dump(dumps, 0xc0000005)

    def test_bad_executable_does_not_prevent_launch(self):
        executable = self.folder / 'bad.exe'
        executable.write_bytes(b'not a PE file')
        with patch('builtins.print') as warning:
            self.assertIsNone(reporter.start(123, executable, self.folder))
        warning.assert_called_once()

    def runtime(self, log):
        """Load the actual launch code without importing Blender's UI modules."""
        package = ModuleType('foundry_crash_test')
        addon = ROOT / 'blender/addons/io_scene_foundry'
        package.__path__ = [str(addon)]
        output = ModuleType(package.__name__ + '.foundry_output')
        output.child_stream = lambda: log
        output.register_tool_process_handle = lambda handle: None
        output.register_tool_process = lambda process: None
        self.addCleanup(patch.stopall)
        patch.dict(sys.modules, {package.__name__: package,
            package.__name__ + '.crash_report': reporter,
            output.__name__: output}).start()
        names = {'_ToolMemoryPatchError', '_SECURITY_ATTRIBUTES', '_STARTUPINFO', '_PROCESS_INFORMATION',
            '_PROCESS_BASIC_INFORMATION', '_PatchedToolProcess', '_windows_patch_api', '_check_windows_call',
            '_popen_tool', '_create_patched_tool_process', '_stdio_child_handle', '_duplicate_inheritable_handle',
            '_apply_tool_memory_patches', '_get_remote_image_base', '_read_pe_sections', '_file_offset_to_rva',
            '_write_tool_memory_patch', 'run_ek_cmd'}
        source = addon / 'utils.py'
        tree = ast.parse(source.read_text(encoding='utf-8'))
        selected = []
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.ClassDef)) and node.name in names:
                selected.append(node)
            elif isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and
                    (target.id.startswith('_CREATE_') or target.id in {'_DUPLICATE_SAME_ACCESS', '_HANDLE_FLAG_INHERIT',
                    '_INFINITE', '_INVALID_HANDLE_VALUE', '_PAGE_EXECUTE_READWRITE', '_STARTF_USESTDHANDLES',
                    '_STD_INPUT_HANDLE', '_STD_OUTPUT_HANDLE', '_STD_ERROR_HANDLE', '_STILL_ACTIVE',
                    '_WAIT_FAILED', '_WAIT_TIMEOUT', '_windows_kernel32', '_windows_ntdll'}) for target in node.targets):
                selected.append(node)
        namespace = dict(__package__=package.__name__, __name__=package.__name__ + '.utils', ctypes=ctypes,
            wintypes=W, subprocess=subprocess, struct=struct, Path=Path, os=os, foundry_output=output,
            Popen=subprocess.Popen, check_call=subprocess.check_call)
        exec(compile(ast.Module(body=selected, type_ignores=[]), str(source), 'exec'), namespace)
        return namespace, package.__name__

    def test_tool_pipe_launcher_and_monitor_capture_crash(self):
        log_path = self.folder / 'tool.log'
        with log_path.open('wb', buffering=0) as log, patch.object(reporter.tempfile, 'gettempdir', return_value=str(self.folder)):
            runtime, package = self.runtime(log)
            monitor = __import__(package + '.tool_process', fromlist=['check_tool_process'])
            with self.assertRaises(subprocess.CalledProcessError):
                monitor.check_tool_process(runtime['_popen_tool'], [str(FIXTURES / 'crash_fixture.exe'), 'crash'],
                                           self.folder, stdout=log, stderr=log)
        self.assertIn('fixture_caller', log_path.read_text(encoding='utf-8'))

    def test_console_launcher_captures_crash(self):
        log_path = self.folder / 'console.log'
        with log_path.open('wb', buffering=0) as log, patch.object(reporter.tempfile, 'gettempdir', return_value=str(self.folder)):
            _, package = self.runtime(log)
            console = __import__(package + '.console_process', fromlist=['run_console_command'])
            with self.assertRaises(subprocess.CalledProcessError):
                console.run_console_command([str(FIXTURES / 'crash_fixture.exe'), 'crash'], self.folder, log)
        self.assertIn('fixture_caller', log_path.read_text(encoding='utf-8'))

    def test_editor_launcher_captures_assertion_without_runtime_patches(self):
        executable = self.folder / 'sapien.exe'
        shutil.copyfile(FIXTURES / 'crash_fixture.exe', executable)
        log_path = self.folder / 'editor.log'
        with log_path.open('wb', buffering=0) as log, patch.object(reporter.tempfile, 'gettempdir', return_value=str(self.folder)):
            runtime, _ = self.runtime(log)
            runtime['get_project'] = lambda: SimpleNamespace(available=True, game='reach', project_path=str(self.folder))
            runtime['set_project_in_registry'] = lambda project: None
            runtime['content_directory_args'] = lambda *args: []
            process = runtime['run_ek_cmd'](['sapien.exe', 'assert'], in_background=True)
            self.assertEqual(process.wait(timeout=10), 0)
        self.assertIn('Engine fatal error / assertion', log_path.read_text(encoding='utf-8'))


if __name__ == '__main__':
    unittest.main()
