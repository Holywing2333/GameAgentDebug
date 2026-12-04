# Door Contract on Godot 4.5.1

The public behavior contract is supplied with the project. The test driver creates a fresh instance of `res://world.tscn` for each replay.

- The world root exposes `take_key(actor: String)` and `use_door(actor: String, target: String)`. The actor for this contract is `player`.
- The root's children `door_a`, `door_b` and `door_c` expose their Boolean `is_open` state through Godot property access.
- The start scene and these interfaces stay usable after an engine restart. Internal logic and asset organization can change while preserving the published behavior.
