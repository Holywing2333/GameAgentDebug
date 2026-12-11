import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest

from gameplay_agent.ownership import Ownership
from gameplay_agent.workspace import Workspace
from test_gameplay_godot import FIXTURE


class OwnershipTests(unittest.TestCase):
    def test_godot_vector_anchor_binds_type_file_version_and_owner(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            scene = root / "world.tscn"
            source = ('[gd_scene format=3]\n[node name="World" type="Node3D"]\n'
                      '[node name="Deck" type="Node3D" parent="."]\ntravel = Vector3(2.5, 0, 0)\n'
                      '[node name="Control" type="Node3D" parent="."]\ntravel = Vector3(2.5, 0, 0)\n')
            scene.write_text(source, encoding="utf-8")
            ownership, ws = Ownership(), Workspace(root)
            query = {"path": "world.tscn", "object": "Deck", "property": "travel"}
            row = json.loads(ownership.trace(ws, query, 1))["declarations"][0]
            edit = {"path": row["path"], "anchor": row["anchor"], "value": "Vector3(3.25, -1, 0)"}
            for bad in ("Vector2(1, 2)", "Vector3(1, 2)", "Vector3(1e999, 0, 0)", "Vector3(1,\n2, 3)"):
                with self.subTest(value=bad), self.assertRaisesRegex(ValueError, "type and dimension"):
                    ownership.edit(ws, {**edit, "value": bad}, 1)
            receipt = json.loads(ownership.edit(ws, edit, 1))
            self.assertEqual(receipt["object"], "Deck")
            self.assertEqual(scene.read_text(encoding="utf-8"),
                             source.replace("Vector3(2.5, 0, 0)", edit["value"], 1))
            with self.assertRaisesRegex(ValueError, "changed since inspection"):
                ownership.edit(ws, edit, 1)

    def test_godot_scene_transform_is_anchored_and_keeps_its_dimension(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            scene = root / "world.tscn"
            source = ('[gd_scene format=3]\n[node name="World" type="Node3D"]\n'
                      '[node name="Actor" type="Node3D" parent="."]\n'
                      'transform = Transform3D(1, 0, 0, 0, 1, 0, 0, 0, 1, -4, 1, 0)\n')
            scene.write_text(source, encoding="utf-8")
            ownership, ws = Ownership(), Workspace(root)
            spec = {"path": "world.tscn", "object": "Actor", "property": "transform"}
            row = json.loads(ownership.trace(ws, spec, 1))["declarations"][0]
            edit = {"path": row["path"], "anchor": row["anchor"]}
            for invalid in ("Transform2D(1,0,0,1,2,3)", "Transform3D(1,0,0)", row["value"].replace("-4", "1e999")):
                with self.subTest(value=invalid), self.assertRaisesRegex(ValueError, "type and dimension"):
                    ownership.edit(ws, {**edit, "value": invalid}, 1)
            value = row["value"].replace("-4", "-3.5")
            receipt = json.loads(ownership.edit(ws, {**edit, "value": value}, 1))
            self.assertEqual(receipt["after"], value)
            self.assertEqual(scene.read_text(encoding="utf-8"), source.replace(row["value"], value, 1))

    def test_godot_short_name_points_to_a_full_node_path(self):
        with TemporaryDirectory() as temp:
            path = Path(temp)
            (path / "world.tscn").write_text(
                '[gd_scene format=3]\n[node name="World" type="Node3D"]\n'
                '[node name="Devices" type="Node3D" parent="."]\n'
                '[node name="SwingArm_0" type="Node3D" parent="Devices"]\nprocess_priority = 3\n'
                '[node name="Swing_Arm_2" type="Node3D" parent="Devices"]\nprocess_priority = 7\n',
                encoding="utf-8",
            )
            ownership = Ownership()
            spec = {"path": "world.tscn", "object": "SwingArm", "property": "process_priority"}
            result = json.loads(ownership.trace(Workspace(path), spec, 1))
            self.assertEqual(result["declarations"], [])
            self.assertIn("Devices/SwingArm_0", result["notes"][0])
            self.assertIn("Devices/Swing_Arm_2", result["notes"][0])
            full = json.loads(ownership.trace(Workspace(path), {**spec, "object": "Devices/SwingArm_0"}, 1))
            self.assertEqual(full["declarations"][0]["value"], "3")

    def test_godot_instance_template_and_script_order(self):
        with TemporaryDirectory() as temp:
            project = Path(temp) / "project"
            shutil.copytree(FIXTURE, project)
            ws, ownership = Workspace(project), Ownership()
            spec = {"path": "world.tscn", "property": "opens_on_use", "object": "door_c"}
            layers = json.loads(ownership.trace(ws, spec, 1))["declarations"]
            self.assertEqual([(r["layer"], r["value"]) for r in layers],
                             [("scene_instance", "false"), ("scene_default", "true"), ("script_default", "false")])
            sibling = json.loads(ownership.trace(ws, {**spec, "object": "door_b"}, 1))["declarations"]
            self.assertEqual(sibling[0]["path"], "gate.tscn")
            edit = {"path": "world.tscn", "anchor": layers[0]["anchor"], "value": "true"}
            ownership.edit(ws, edit, 1)
            self.assertIn('instance=ExtResource("2_gate")]\nopens_on_use = true',
                          (project / "world.tscn").read_text(encoding="utf-8"))
            self.assertEqual((FIXTURE / "gate.tscn").read_bytes(), (project / "gate.tscn").read_bytes())
            with self.assertRaisesRegex(ValueError, "changed since inspection"):
                ownership.edit(ws, edit, 1)

    def test_unity_instance_file_id_and_guid(self):
        with TemporaryDirectory() as temp:
            path = Path(temp)
            guid = "0123456789abcdef0123456789abcdef"
            (path / "Door.prefab.meta").write_text(f"fileFormatVersion: 2\nguid: {guid}\n", encoding="utf-8")
            prefab = "--- !u!114 &42\nMonoBehaviour:\n  opensOnUse: 1\n"
            (path / "Door.prefab").write_text(prefab, encoding="utf-8")
            (path / "Room.unity").write_text(
                f"""--- !u!1001 &12
PrefabInstance:
  m_Modification:
    m_Modifications:
    - target: {{fileID: 42, guid: {guid}, type: 3}}
      propertyPath: opensOnUse
      value: 0
      objectReference: {{fileID: 0}}
  m_SourcePrefab: {{fileID: 100100000, guid: {guid}, type: 3}}
""", encoding="utf-8")
            ownership = Ownership()
            ws = Workspace(path)
            spec = {"path": "Room.unity", "object": "12", "source_id": "42", "property": "opensOnUse"}
            rows = json.loads(ownership.trace(ws, spec, 1))["declarations"]
            self.assertEqual([(r["path"], r["value"]) for r in rows], [("Room.unity", "0"), ("Door.prefab", "1")])
            ownership.edit(ws, {"path": "Room.unity", "anchor": rows[0]["anchor"], "value": "1"}, 1)
            self.assertIn("value: 1", (path / "Room.unity").read_text(encoding="utf-8"))
            self.assertEqual((path / "Door.prefab").read_text(encoding="utf-8"), prefab)
