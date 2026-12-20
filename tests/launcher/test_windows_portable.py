"""测试单文件入口的编排与 Fail-Closed 行为，不运行真账或 GUI。"""
from contextlib import contextmanager
import hashlib
import io
import json
import os
from pathlib import Path
import runpy
import struct
import sys
import tempfile
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import build
import launcher
import portable_support as portable


ROOT = Path(__file__).resolve().parents[2]


def _pe(path, machine=portable.PE_X64):
    buffer = bytearray(80)
    buffer[0:2] = b"MZ"
    struct.pack_into("<I", buffer, 0x3C, 0x40)
    buffer[0x40:0x44] = b"PE\0\0"
    struct.pack_into("<H", buffer, 0x44, machine)
    path.write_bytes(buffer)


@contextmanager
def _cd(path):
    old = Path.cwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(old)


class WindowsPortableTests(unittest.TestCase):
    def setUp(self):
        context = tempfile.TemporaryDirectory()
        self.addCleanup(context.cleanup)
        self.root = Path(context.name)

    def test_cp1252_build_log_does_not_mask_success_in_parent_or_child(self):
        with tempfile.TemporaryFile(mode="w+b") as raw:
            with io.TextIOWrapper(raw, encoding="cp1252", errors="strict") as stream, \
                    patch.object(sys, "stdout", stream), patch.object(sys, "stderr", stream):
                portable.print_status("完成: 进销存.exe")
                command = f'"{sys.executable}" -c "print(chr(21253))"'
                build.run(command, cwd=self.root)
                stream.flush()
                stream.seek(0)
                log = stream.read()
        self.assertIn(r"\u5b8c\u6210: \u8fdb\u9500\u5b58.exe", log)
        self.assertIn(r"\u5305", log)

    def test_portable_build_rejects_non_windows_before_any_work(self):
        with patch.object(build.sys, "platform", "linux"), \
                patch.object(build, "write_build_version") as version, \
                patch.object(build, "create_db_template") as template:
            with self.assertRaisesRegex(RuntimeError, "Windows x64"):
                build.build_portable(self.root)
        version.assert_not_called()
        template.assert_not_called()

    def test_runtime_requires_real_x64_and_companion_files(self):
        with self.assertRaisesRegex(RuntimeError, "x64"):
            portable.check_runtime(self.root)
        runtime = self.root / portable.RUNTIME_EXE
        _pe(runtime, machine=0x014C)
        with self.assertRaisesRegex(RuntimeError, "x64"):
            portable.check_runtime(self.root)
        _pe(runtime)
        with self.assertRaisesRegex(RuntimeError, "不完整"):
            portable.check_runtime(self.root)
        for name in ("msedge.dll", "icudtl.dat"):
            (self.root / name).touch()
        (self.root / "locales").mkdir()
        self.assertEqual(portable.check_runtime(self.root), self.root.resolve())
        extra = self.root / "unrelated.sqlite3.bak"
        extra.touch()
        with self.assertRaisesRegex(RuntimeError, "无关文件"):
            portable.check_runtime(self.root)

    def test_build_publishes_exactly_one_new_app_and_preserves_old_on_failure(self):
        frontend = self.root / "frontend"
        (frontend / "dist").mkdir(parents=True)
        (frontend / "dist" / "index.html").write_text("fixture", encoding="utf-8")
        out = self.root / "dist-portable"
        out.mkdir()
        (out / build.APP_EXE_NAME).write_bytes(b"old output")

        def package(spec, destination, stage, env=None):
            destination.mkdir()
            if spec == "mcp_server.spec":
                _pe(destination / portable.MCP_EXE)
                return
            self.assertEqual(spec, "inventory.spec")
            self.assertEqual(env["INVENTORY_PORTABLE_RUNTIME_DIR"], str(self.root))
            manifest = json.loads(Path(env["INVENTORY_PORTABLE_MANIFEST"]).read_text(encoding="utf-8"))
            self.assertEqual(manifest["mcp_sha256"],
                             portable.sha256_file(Path(env["INVENTORY_PORTABLE_MCP_EXE"])))
            _pe(destination / build.APP_EXE_NAME)
            if with_extra:
                (destination / "旁置资源").touch()

        with patch.object(build, "FRONTEND", str(frontend)), patch.object(build, "PORTABLE_DIST", out), \
                patch.object(build, "_validate_portable_host", return_value=self.root), \
                patch.object(build, "write_build_version"), patch.object(build, "create_db_template"), \
                patch.object(build, "build_frontend") as rebuild, \
                patch.object(build, "_assert_portable_contents") as inspect_archive, \
                patch.object(build, "_portable_pyinstaller", side_effect=package):
            with_extra = True
            with self.assertRaisesRegex(RuntimeError, "旁置文件"):
                build.build_portable(self.root)
            self.assertEqual((out / build.APP_EXE_NAME).read_bytes(), b"old output")
            with_extra = False
            build.build_portable(self.root)
        self.assertEqual(rebuild.call_count, 2)
        inspect_archive.assert_called_once()
        self.assertEqual([p.name for p in out.iterdir()], [build.APP_EXE_NAME])
        portable.require_x64_exe(out / build.APP_EXE_NAME)

    def test_spec_only_embeds_runtime_and_mcp_for_onefile(self):
        backend = self.root / "backend"
        (backend / "migrations").mkdir(parents=True)
        (backend / "routers").mkdir()
        (backend / "data" / "knowledge_rules").mkdir(parents=True)
        (self.root / "frontend" / "dist").mkdir(parents=True)
        files = (
            "backend/routers/orders.py", "backend/routers/private.sqlite",
            "backend/data/knowledge_rules/accounts.yaml", "backend/data/knowledge_rules/backup.db",
            "backend/inventory.db.template", "backend/inventory.db",
            "frontend/dist/index.html", "frontend/dist/backup.db",
        )
        for relative in files:
            (self.root / relative).touch()
        (backend / "build_version.py").write_text(
            "BUILD_INFO = dict(major=1, build=2, date='20261220', commit='test', built_at='test')\n",
            encoding="utf-8",
        )
        hooks = ModuleType("PyInstaller.utils.hooks")
        hooks.collect_all = Mock()
        hooks.collect_submodules = Mock(return_value=[])
        tree, exe, collect = Mock(), Mock(), Mock()
        pyinstaller = {"PyInstaller": ModuleType("PyInstaller"),
                       "PyInstaller.utils": ModuleType("PyInstaller.utils"),
                       "PyInstaller.utils.hooks": hooks}
        env = dict(INVENTORY_PORTABLE_RUNTIME_DIR=str(self.root / "runtime"),
                   INVENTORY_PORTABLE_MCP_EXE=str(self.root / "mcp.exe"),
                   INVENTORY_PORTABLE_MANIFEST=str(self.root / "manifest.json"))
        with _cd(self.root), patch.dict("sys.modules", pyinstaller):
            for portable_mode in (False, True):
                tree.reset_mock()
                exe.reset_mock()
                collect.reset_mock()
                selected = env if portable_mode else {name: "" for name in env}
                with patch.dict(os.environ, selected):
                    runpy.run_path(str(ROOT / "inventory.spec"), init_globals={
                        "Analysis": lambda *a, **kw: SimpleNamespace(
                            pure=[], scripts=[], binaries=[], datas=kw["datas"]),
                        "PYZ": Mock(), "EXE": exe, "COLLECT": collect, "Tree": tree,
                    })
                self.assertEqual(exe.call_args.kwargs["exclude_binaries"], not portable_mode)
                self.assertEqual(exe.call_args.kwargs["name"], "进销存")
                if portable_mode:
                    collect.assert_not_called()
                    tree.assert_called_once_with(env["INVENTORY_PORTABLE_RUNTIME_DIR"],
                                                 prefix="portable/webview2", typecode="DATA")
                    self.assertIn(("portable/inventory-mcp.exe", env["INVENTORY_PORTABLE_MCP_EXE"], "DATA"),
                                  exe.call_args.args[5])
                    data_sources = {Path(source).relative_to(self.root).as_posix()
                                    for source, target in exe.call_args.args[3]}
                    self.assertEqual(data_sources, {files[i] for i in (0, 2, 4, 6)}
                                     | {"backend/build_version.py"})
                else:
                    tree.assert_not_called()
                    collect.assert_called_once()

    def test_archive_must_contain_runtime_and_valid_mcp_without_any_databases(self):
        mcp_bytes = b"known MCP"
        digest = hashlib.sha256(mcp_bytes).hexdigest()
        reader = ModuleType("PyInstaller.archive.readers")
        toc = dict.fromkeys(("portable/manifest.json", "portable/inventory-mcp.exe",
                            "portable/webview2/msedgewebview2.exe", "portable/webview2/msedge.dll",
                            "portable/webview2/icudtl.dat", "portable/webview2/locales/en-US.pak",
                            "frontend/dist/index.html", "backend/inventory.db.template"))
        archive = SimpleNamespace(toc=toc, extract=Mock(return_value=mcp_bytes))
        reader.CArchiveReader = Mock(return_value=archive)
        with patch.dict("sys.modules", {"PyInstaller.archive.readers": reader}):
            build._assert_portable_contents(self.root / "进销存.exe", digest)
            toc["backend/surprise.sqlite"] = None
            with self.assertRaisesRegex(RuntimeError, "含账本文件"):
                build._assert_portable_contents(self.root / "进销存.exe", digest)
            del toc["backend/surprise.sqlite"]
            del toc["portable/webview2/locales/en-US.pak"]
            with self.assertRaisesRegex(RuntimeError, "本地化资源"):
                build._assert_portable_contents(self.root / "进销存.exe", digest)
            toc["portable/webview2/locales/en-US.pak"] = None
            archive.extract.return_value = b"wrong MCP"
            with self.assertRaisesRegex(RuntimeError, "MCP 校验失败"):
                build._assert_portable_contents(self.root / "进销存.exe", digest)

    def test_win10_renderer_permissions_are_scoped_to_embedded_runtime(self):
        self.assertIsNone(portable.prepare_renderer(self.root))
        runtime = self.root / "portable" / "webview2"
        runtime.mkdir(parents=True)
        (runtime.parent / portable.MANIFEST).touch()
        with self.assertRaisesRegex(RuntimeError, "不完整"):
            portable.prepare_renderer(self.root)
        (runtime / portable.RUNTIME_EXE).touch()
        with patch.object(portable.sys, "platform", "win32"), \
                patch.object(portable.sys, "getwindowsversion", create=True) as windows, \
                patch.object(portable.subprocess, "CREATE_NO_WINDOW", 0x8000000, create=True), \
                patch.object(portable.subprocess, "run") as run:
            windows.return_value = SimpleNamespace(build=19045)
            self.assertEqual(portable.prepare_renderer(self.root), runtime)
            arguments = run.call_args.args[0]
            self.assertEqual(arguments[1], str(runtime))
            self.assertIn("*S-1-15-2-1:(OI)(CI)(RX)", arguments)
            self.assertIn("*S-1-15-2-2:(OI)(CI)(RX)", arguments)
            run.reset_mock()
            windows.return_value = SimpleNamespace(build=22631)
            self.assertEqual(portable.prepare_renderer(self.root), runtime)
            run.assert_not_called()

    def test_mcp_cache_verifies_bytes_and_does_not_overwrite_previous_version(self):
        bundle = self.root / "app"
        payload = bundle / "portable"
        payload.mkdir(parents=True)
        ledger = self.root / "account-data"
        db = ledger / "inventory.db"
        ledger.mkdir()
        db.write_bytes(b"unchanged synthetic fixture")
        source = payload / portable.MCP_EXE

        def set_manifest(data):
            source.write_bytes(data)
            digest = portable.sha256_file(source)
            (payload / portable.MANIFEST).write_text(
                json.dumps({"mcp_sha256": digest}), encoding="utf-8",
            )
            return digest

        set_manifest(b"first MCP fixture")
        first = portable.cache_mcp(bundle, ledger)
        self.assertEqual(portable.cache_mcp(bundle, ledger), first)
        set_manifest(b"second MCP fixture")
        second = portable.cache_mcp(bundle, ledger)
        self.assertNotEqual(first, second)
        self.assertEqual(first.read_bytes(), b"first MCP fixture")
        self.assertEqual(second.read_bytes(), b"second MCP fixture")
        bad_digest = set_manifest(b"expected later bytes")
        source.write_bytes(b"changed content")
        with self.assertRaisesRegex(RuntimeError, "损坏"):
            portable.cache_mcp(bundle, ledger)
        self.assertFalse((ledger / "portable-mcp" / bad_digest / portable.MCP_EXE).exists())
        self.assertEqual(db.read_bytes(), b"unchanged synthetic fixture")

    def test_backend_readiness_rejects_a_different_instance(self):
        from instance_identity import InstanceMismatchError
        with patch("instance_identity.probe_backend", side_effect=InstanceMismatchError("wrong")) as probe:
            with self.assertRaises(InstanceMismatchError):
                launcher.wait_for_server(40123, expected_identity={"instance_id": "test"})
        self.assertEqual(probe.call_args.args[:2],
                         ({"instance_id": "test"}, "http://127.0.0.1:40123/api/health"))


if __name__ == "__main__":
    unittest.main()
