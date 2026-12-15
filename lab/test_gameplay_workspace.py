import errno
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from gameplay_agent.workspace import Workspace, WorkspaceError, WriteJournal


class WorkspaceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name, "candidate")
        self.root.mkdir()
        self.ws = Workspace(self.root, can_write=lambda path: not path.startswith("protected/"))

    def use(self, tool, **args):
        return self.ws.run(tool, args, writable=True)

    def test_journal_across_devices_restores_original_bytes_and_new_paths(self):
        journal = WriteJournal(self.ws, self.root.parent)
        asset = self.root / "mesh"
        original = b"\x00\xfforiginal"
        asset.write_bytes(original)
        journal.record("mesh", single_destination=True)
        asset.write_bytes(b"changed")
        journal.record("new/script", single_destination=True)
        self.use("create", path="new/script", text="test")
        with patch.object(Path, "replace", side_effect=OSError(errno.EXDEV, "mount boundary")):
            journal.restore()
        self.assertEqual(asset.read_bytes(), original)
        self.assertEqual(list(self.root.iterdir()), [asset])
        self.assertEqual(journal.changed_paths, [])

    def test_journal_does_not_publish_an_incomplete_restore(self):
        journal = WriteJournal(self.ws, self.root.parent)
        asset = self.root / "mesh"
        asset.write_bytes(b"original")
        journal.record("mesh", single_destination=True)
        asset.write_bytes(b"changed")
        with patch.object(Path, "replace", side_effect=OSError(errno.EXDEV, "mount boundary")), \
                patch("gameplay_agent.workspace.shutil.copy2", return_value=None):
            with self.assertRaisesRegex(WorkspaceError, "does not match"):
                journal.restore()
        self.assertEqual(asset.read_bytes(), b"changed")
        self.assertEqual(list(self.root.iterdir()), [asset])
        with patch.object(Path, "replace", side_effect=PermissionError()):
            with self.assertRaises(PermissionError):
                journal.restore()
        journal.files[asset].write_bytes(b"corrupt")
        with self.assertRaisesRegex(WorkspaceError, "changed journal"):
            journal.restore()
        self.assertEqual(asset.read_bytes(), b"changed")

    def test_localization_and_context_edit(self):
        (self.root / "project.godot").touch()
        self.use("create", path="scripts/gate.gd", text="extends Node\n")
        body = ('[gd_scene format=3]\r\n[ext_resource type="Script" path="res://scripts/gate.gd" id="1"]\r\n'
                '[node name="Door" type="Node"]\r\nscript = ExtResource("1")\r\nlocked = true\r\n'
                '[node name="Other" parent="."]\r\nlocked = true\r\n')
        scene = self.root / "world.tscn"
        scene.write_bytes(body.encode("utf-8-sig"))
        self.assertIn("./Door :: locked = true", self.use("inspect", path="world.tscn"))
        self.assertIn("world.tscn:5:", self.use("search", query="LOCKED", limit=1))
        with self.assertRaisesRegex(WorkspaceError, "Ambiguous"):
            self.use("edit", path="world.tscn", old="locked = true", new="locked = false")
        self.use("edit", path="world.tscn", old="locked = true", new="locked = false", start=5)
        self.assertEqual(scene.read_bytes(), body.replace("locked = true", "locked = false", 1).encode("utf-8-sig"))
        self.assertIn("5: locked = false", self.use("read", path="world.tscn", start=5, limit=1))
        self.assertIn("PASS static:", self.use("check", path="world.tscn"))
        self.use("edit", path="world.tscn", old='"res://scripts/gate.gd"', new='"res://missing.gd"')
        self.assertIn("L2 missing resource res://missing.gd", self.use("check", path="world.tscn"))

    def test_role_and_task_limits(self):
        for path in ["../hidden", "C:/hidden", "dir/C:file", "server\\..\\answer", "//share/file",
                     ".git/config", "f/CON.txt", "x.", "Folder:stream", ".//f", "\x00"]:
            with self.subTest(path=path), self.assertRaises(WorkspaceError):
                self.ws.path(path)
        self.use("create", path="project/asset", text="data")
        for tool, args in [
                ("create", {"path": "protected/file", "text": "x"}),
                ("edit", {"path": "protected/file", "old": "x", "new": "y"}),
                ("copy", {"path": "protected/file", "source": "project/asset"}),
                ("archive", {"path": "protected/file.zip", "source": "project"})]:
            with self.subTest(tool=tool), self.assertRaisesRegex(WorkspaceError, "writable paths"):
                self.use(tool, **args)
            with self.assertRaisesRegex(WorkspaceError, "read-only"):
                self.ws.run(tool, args, writable=False)
        self.assertFalse((self.root / "protected").exists())

    def test_hardlink(self):
        secret = self.root.parent / "other"
        secret.write_text("outside")
        os.link(secret, self.root / "alias")
        self.assertNotIn("alias", self.use("list"))
        with self.assertRaises(WorkspaceError):
            self.use("edit", path="alias", old="outside", new="inside")
        self.assertEqual(secret.read_text(), "outside")

    def test_directory_link(self):
        link = self.root / "alias"
        try:
            link.symlink_to(self.root.parent, target_is_directory=True)
        except OSError:
            if os.name != "nt":
                raise
            # Directory junctions do not require Windows Developer Mode.
            import subprocess
            subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/j", str(link), str(self.root.parent)],
                           check=True, capture_output=True)
        try:
            with self.assertRaises(WorkspaceError):
                self.ws.path("alias/file")
            self.assertEqual("[No files]", self.use("list"))
        finally:
            if link.is_symlink():
                link.unlink()
            else:
                link.rmdir()

    def test_other_engines(self):
        items = {"game.project": "",
                 "main.collection": 'embedded_instances {\n data: "  component: \\"/broken.script\\"\\n"\n}\n',
                 "door.prefab": "--- !u!1 &123\nGameObject:\n  m_Name: Door\n--- !u!1 &123\n",
                 "default.project.json": json.dumps({"tree": {"Workspace": {"$path": "absent"}}}),
                 "Game.uproject": '{"Modules":[{"Name":"Gameplay"}]}',
                 "Door.rbxmx": '<roblox><Item class="Part"><Properties /></Item></roblox>'}
        for name, text in items.items():
            self.use("create", path=name, text=text)
        self.assertIn("duplicate local fileID", self.use("check", path="door.prefab"))
        self.assertIn("m_Name: Door", self.use("inspect", path="door.prefab"))
        self.assertIn("missing /broken.script", self.use("check", path="main.collection"))
        self.assertIn("missing $path absent", self.use("check", path="default.project.json"))
        for name in ["Game.uproject", "Door.rbxmx"]:
            self.assertIn("PASS static:", self.use("check", path=name))

    def test_packaging_binary_and_pagination(self):
        self.use("create", path="deliver/notes.txt", text="1\n2\n")
        (self.root / "asset").write_bytes(b"\xff\x00\xab")
        self.use("copy", source="asset", path="deliver/mesh")
        self.use("archive", source="deliver", path="result.zip")
        with zipfile.ZipFile(self.root / "result.zip") as archive:
            self.assertEqual(archive.read("mesh"), b"\xff\x00\xab")
            self.assertEqual(archive.read("notes.txt"), b"1\n2\n")
        self.assertEqual("deliver/notes.txt", self.use("list", path="deliver", offset=1))
        with self.assertRaisesRegex(WorkspaceError, "already exists"):
            self.use("create", path="deliver/mesh", text="clobber")


if __name__ == "__main__":
    unittest.main()
