extends SceneTree
## Short public gameplay experiment. Scene and actions come from a JSON file.


func _initialize() -> void:
	call_deferred("_replay")


func _fail(message: String) -> void:
	printerr("REPLAY ERROR: ", message)
	quit(2)


func _has_name(properties: Array, wanted: String) -> bool:
	for entry in properties:
		if str(entry.name) == wanted:
			return true
	return false


func _value(value: Variant) -> Variant:
	match typeof(value):
		TYPE_NIL, TYPE_BOOL, TYPE_INT, TYPE_FLOAT:
			return value
		TYPE_STRING, TYPE_STRING_NAME, TYPE_NODE_PATH, TYPE_VECTOR2, TYPE_VECTOR2I, TYPE_VECTOR3, TYPE_VECTOR3I, TYPE_COLOR:
			return str(value).left(192)
		TYPE_ARRAY, TYPE_DICTIONARY:
			return {"type": type_string(typeof(value)), "size": value.size()}
		_:
			return {"type": type_string(typeof(value))}


func _replay() -> void:
	var args := OS.get_cmdline_user_args()
	if args.size() != 1:
		_fail("Expected a replay specification")
		return
	var spec = JSON.parse_string(FileAccess.get_file_as_string(args[0]))
	if not spec is Dictionary:
		_fail("Could not parse specification")
		return
	seed(0)
	if change_scene_to_file(spec.scene) != OK:
		_fail("Could not load scene")
		return
	await scene_changed
	var start_tick := Engine.get_physics_frames()
	var observations := []
	for index in range(spec.steps.size()):
		var step: Dictionary = spec.steps[index]
		if step.has("wait"):
			for tick in range(int(step.wait)):
				await physics_frame
			await process_frame
		elif step.has("action"):
			if not InputMap.has_action(step.action):
				_fail("Unknown InputMap action: " + str(step.action))
				return
			var event := InputEventAction.new()
			event.action = step.action
			event.pressed = step.pressed
			event.strength = 1.0 if step.pressed else 0.0
			Input.parse_input_event(event)
			Input.flush_buffered_events()
		else:
			if current_scene == null:
				_fail("Scene has exited")
				return
			var node_path := str(step.get("node", "."))
			var node := current_scene.get_node_or_null(NodePath(node_path))
			if node == null:
				_fail("Missing node: " + node_path)
				return
			if step.has("call"):
				var script: Script = node.get_script()
				if script == null or not _has_name(script.get_script_method_list(), step["call"]):
					_fail("Missing script method: " + str(step["call"]))
					return
				node.callv(StringName(step["call"]), step.get("args", []))
			else:
				if not _has_name(node.get_property_list(), step.observe):
					_fail("Missing property: " + str(step.observe))
					return
				observations.append({"step": index, "node": node_path, "property": step.observe,
					"physics_tick": Engine.get_physics_frames() - start_tick,
					"value": _value(node.get(StringName(step.observe)))})
	print("GAMEPLAY_REPLAY_RESULT=", JSON.stringify({"observations": observations}))
	quit(0)
