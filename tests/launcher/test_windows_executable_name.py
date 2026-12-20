"""Windows 打包与既有快捷方式共用同一个主程序文件名。"""
import ast
import json
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import build
import installer


ROOT = Path(__file__).resolve().parents[2]
EXPECTED_EXE = "进销存.exe"
STABLE_NAME = "进销存管理系统"


def _spec_target(path, target_name):
    source = (ROOT / path).read_text(encoding="utf-8")
    tree = ast.parse(source)
    call, = [
        n for n in ast.walk(tree)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
        and n.func.id == target_name
    ]
    name, = [kw.value for kw in call.keywords if kw.arg == "name"]
    if isinstance(name, ast.Name):
        name, = [
            n.value for n in tree.body if isinstance(n, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == name.id for t in n.targets)
        ]
    return ast.literal_eval(name)


class WindowsExecutableNameTests(unittest.TestCase):
    def test_pyinstaller_main_payload_and_installer_keep_separate_names(self):
        self.assertEqual(_spec_target("inventory.spec", "EXE") + ".exe", EXPECTED_EXE)
        self.assertEqual(_spec_target("inventory.spec", "COLLECT"), STABLE_NAME)
        self.assertEqual(_spec_target("installer.spec", "EXE"), f"{STABLE_NAME}安装包")
        self.assertEqual(installer.EXE_NAME, EXPECTED_EXE)
        self.assertEqual(installer.APP_NAME, STABLE_NAME)
        self.assertEqual(installer.MCP_EXE_NAME, "inventory-mcp.exe")

        spec = (ROOT / "installer.spec").read_text(encoding="utf-8")
        embedded_names = re.findall(
            r"""os\.path\.join\(APP_FILES_DIR,\s*(?:\w+\s*:=\s*)?['"]([^'"]+)['"]\)""",
            spec,
        )
        self.assertIn(EXPECTED_EXE, embedded_names)
        self.assertIn("inventory-mcp.exe", embedded_names)

    def test_build_verifies_the_main_executable_after_packaging(self):
        pyinstaller_stub = type("PyInstaller", (), {"__version__": "test"})
        with tempfile.TemporaryDirectory() as td, patch.object(build, "DIST", td), \
                patch.object(build, "ROOT", td), \
                patch.dict("sys.modules", {"PyInstaller": pyinstaller_stub}):
            executable = Path(td) / EXPECTED_EXE
            old_executable = Path(td) / f"{STABLE_NAME}.exe"

            def package(*_args, **_kwargs):
                executable.touch()

            with patch.object(build, "run", side_effect=package) as run:
                build.run_pyinstaller()
            run.assert_called_once_with("pyinstaller inventory.spec", cwd=td)
            self.assertTrue(executable.is_file(), "正常打包后必须存在精确名称的 Windows 主程序")

            executable.unlink()

            def package_old_name(*_args, **_kwargs):
                old_executable.touch()

            with patch.object(build, "run", side_effect=package_old_name):
                with self.assertRaises(SystemExit) as failure:
                    build.run_pyinstaller()
            self.assertEqual(failure.exception.code, 1, "只生成旧名时不能报告打包成功")

    def test_portable_install_updates_target_without_renaming_managed_shortcut(self):
        with tempfile.TemporaryDirectory() as td, patch.object(build, "DIST", td), \
                patch.object(build, "ROOT", td), \
                patch.object(build, "MCP_EXE", str(Path(td) / "no-mcp-fixture.exe")):
            build.create_installer()
            install = (Path(td) / "安装.bat").read_text(encoding="utf-8")
            shortcut = (Path(td) / "create_shortcut.ps1").read_text(encoding="utf-8-sig")
            uninstall = (Path(td) / "卸载.bat").read_text(encoding="utf-8")

        self.assertIn(f'set "EXE_PATH=%APP_DIR%{EXPECTED_EXE}"', install)
        self.assertIn(f"$s.TargetPath = Join-Path $PSScriptRoot '{EXPECTED_EXE}'", shortcut)
        self.assertIn(f"{STABLE_NAME}.lnk", shortcut)
        self.assertIn(f"{STABLE_NAME}.lnk", uninstall)
        self.assertIn(f"%APPDATA%\\{STABLE_NAME}", uninstall)

    def test_gui_installer_refreshes_managed_shortcuts_and_launches_new_file(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            payload, destination = root / "payload", root / "installed"
            payload.mkdir()
            exe_bytes = b"packaging filename fixture"
            (payload / EXPECTED_EXE).write_bytes(exe_bytes)
            data_dir = root / "AppData" / STABLE_NAME
            data_dir.mkdir(parents=True)
            sentinel = data_dir / "preserve.txt"
            sentinel.write_text("do not change", encoding="utf-8")
            app = SimpleNamespace(
                install_btn=Mock(), root=Mock(), _update_status=Mock(),
                install_dir=Mock(get=Mock(return_value=str(destination))),
                create_shortcut_var=Mock(get=Mock(return_value=True)),
                launch_after_var=Mock(get=Mock(return_value=True)),
            )
            with patch.object(installer, "get_resource_dir", return_value=str(payload)), \
                    patch.object(installer, "create_shortcut") as shortcut, \
                    patch.object(installer.subprocess, "Popen") as launch, \
                    patch.object(installer.messagebox, "showinfo"), \
                    patch.object(installer.messagebox, "showerror") as failure, \
                    patch.dict(installer.os.environ, USERPROFILE=td, APPDATA=str(data_dir.parent)):
                installer.InstallerApp._do_install(app)

            failure.assert_not_called()
            exe_path = destination / EXPECTED_EXE
            self.assertEqual(exe_path.read_bytes(), exe_bytes)
            self.assertEqual(shortcut.call_count, 2)
            for call in shortcut.call_args_list:
                self.assertEqual(Path(call.args[0]), exe_path)
                self.assertEqual(Path(call.args[1]).name, f"{STABLE_NAME}.lnk")
            launch.assert_called_once_with([str(exe_path)], cwd=str(destination))
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "do not change")

    def test_nsis_change_is_scoped_to_the_main_executable(self):
        config = json.loads((ROOT / "frontend" / "package.json").read_text(encoding="utf-8"))["build"]
        self.assertEqual(config["win"]["executableName"] + ".exe", EXPECTED_EXE)
        self.assertEqual(config["win"]["target"], "nsis")
        self.assertEqual(config["productName"], STABLE_NAME)
        self.assertEqual(config["appId"], "com.inventory.system")
        self.assertEqual(config["nsis"]["shortcutName"], STABLE_NAME)


if __name__ == "__main__":
    unittest.main()
