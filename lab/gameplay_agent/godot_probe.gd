extends SceneTree
## One continuous public gameplay route. All limits are checked before launch.

const SCENE_SCAN_LIMIT := 4096
const COMPONENTS := {
	TYPE_VECTOR2: "xy", TYPE_VECTOR2I: "xy",
	TYPE_VECTOR3: "xyz", TYPE_VECTOR3I: "xyz",
	TYPE_VECTOR4: "xyzw", TYPE_VECTOR4I: "xyzw", TYPE_COLOR: "rgba",
}

var _origin_tick: int
var _game_seconds := 0.0
var _paused_ticks := 0
var _scene_epoch := 0
var _scenes := []
var _held := {}
var _stream := []
var _monitors := {}
var _known_nodes := {}
var _steer_gap := INF


class PhysicsRay extends Node:
	signal finished(reading: Dictionary)

	var anchor: Node
	var delta: Variant
	var offset: Variant
	var mask: int

	func _physics_process(_delta: float) -> void:
		set_physics_process(false)
		finished.emit(_measure())
		queue_free()

	func _measure() -> Dictionary:
		if not is_instance_valid(anchor) or not anchor.is_inside_tree():
			return {"error": "Ray origin left the scene"}
		var origin: Variant = anchor.get("global_position")
		var start: Variant = origin
		if offset != null:
			start += offset
		var end: Variant = start + delta
		if not start.is_finite() or not end.is_finite() or start == end:
			return {"error": "Ray endpoints are not distinct finite world positions"}
		var excluded: Array[RID] = []
		var ancestor := anchor
		while ancestor != null:
			if ancestor is CollisionObject2D or ancestor is CollisionObject3D:
				excluded.append(ancestor.get_rid())
			ancestor = ancestor.get_parent()
		var hit: Dictionary
		if anchor is Node2D:
			var query := PhysicsRayQueryParameters2D.create(start, end, mask, excluded)
			hit = anchor.get_world_2d().direct_space_state.intersect_ray(query)
		else:
			var query := PhysicsRayQueryParameters3D.create(start, end, mask, excluded)
			hit = anchor.get_world_3d().direct_space_state.intersect_ray(query)
		if hit.is_empty():
			return {"value": null, "origin_world": origin}
		var distance: float = start.distance_to(hit.position)
		if not is_finite(distance):
			return {"error": "Hit distance is outside the representable range"}
		return {"value": distance, "collider": hit.get("collider"), "origin_world": origin}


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


func _public_methods(methods: Array) -> PackedStringArray:
	var names := PackedStringArray()
	for entry in methods:
		var method := str(entry.name)
		if not method.begins_with("_"):
			names.append(method)
		if names.size() >= 16:
			break
	return names


func _method_hint(methods: Array) -> String:
	var names := _public_methods(methods)
	return "" if names.is_empty() else " (public script methods: " + ", ".join(names) + ")"


func _input_actions() -> PackedStringArray:
	var actions := PackedStringArray()
	var defaults := PackedStringArray()
	for action in InputMap.get_actions():
		if str(action).begins_with("ui_"):
			defaults.append(str(action))
		else:
			actions.append(str(action))
	actions.sort()
	return actions.slice(0, 32) if not actions.is_empty() else defaults.slice(0, 12)


func _scene_nodes(limit: int = 64) -> Array[Node]:
	if current_scene == null:
		return []
	var pending: Array[Node] = [current_scene]
	var cursor := 0
	while cursor < pending.size() and pending.size() < limit:
		var node := pending[cursor]
		cursor += 1
		pending.append_array(node.get_children().slice(0, limit - pending.size()))
	return pending


func _scene_methods() -> Dictionary:
	# Publish bounded runtime addresses from the loaded scene, including instantiated scenes.
	var result := {}
	for actor in _scene_nodes():
		var script: Script = actor.get_script()
		var methods := _public_methods(script.get_script_method_list()) if script != null else PackedStringArray()
		if not methods.is_empty():
			result[str(current_scene.get_path_to(actor))] = methods
		if result.size() >= 8:
			break
	return result


func _body_positions() -> Dictionary:
	var result := {}
	for actor in _scene_nodes(SCENE_SCAN_LIMIT):
		if actor is CharacterBody2D or actor is CharacterBody3D:
			var position: Variant = actor.get("global_position")
			result[str(current_scene.get_path_to(actor))] = {"position": _value(position),
				"on_floor": actor.call("is_on_floor")}
		if result.size() >= 6:
			break
	return result


func _setup_signatures(actor: Node) -> Array:
	var script: Script = actor.get_script()
	var signatures := []
	if script == null:
		return signatures
	for method in script.get_script_method_list():
		var name := str(method.name)
		var parameters: Array = method.get("args", [])
		if parameters.is_empty() or name.begins_with("_") or name.begins_with("@"):
			continue
		var required: int = parameters.size() - method.get("default_args", []).size()
		var arguments := []
		for index in range(mini(parameters.size(), 8)):
			var parameter: Dictionary = parameters[index]
			arguments.append({"name": parameter.name, "type": type_string(int(parameter.type)),
				"optional": index >= required})
		signatures.append({"method": name, "arguments": arguments})
		if signatures.size() >= 10:
			break
	return signatures


func _components(point: Variant) -> Array:
	return [point.x, point.y, point.z] if point is Vector3 else [point.x, point.y]


func _box_surface(shape: Node, dimension: int) -> Dictionary:
	# A rotated or skewed box needs polygon intersection. Keep it out of the
	# axis-aligned approach estimate rather than using an oversized world AABB.
	if dimension == TYPE_VECTOR3 and shape is CollisionShape3D and shape.shape is BoxShape3D and not shape.disabled:
		var basis: Basis = shape.global_transform.basis
		if basis.is_equal_approx(Basis.IDENTITY):
			var half: Vector3 = shape.shape.size * 0.5
			return {"point": _components(shape.to_global(Vector3.UP * half.y)), "half": _components(half)}
	if dimension == TYPE_VECTOR2 and shape is CollisionShape2D and shape.shape is RectangleShape2D and not shape.disabled:
		var frame: Transform2D = shape.global_transform
		if frame.x.is_equal_approx(Vector2.RIGHT) and frame.y.is_equal_approx(Vector2.DOWN):
			var half: Vector2 = shape.shape.size * 0.5
			return {"point": _components(shape.to_global(Vector2.UP * half.y)), "half": _components(half)}
	return {}


func _approach_points(nodes: Array[Node], owner_point: Variant, sensor: Variant) -> Array:
	# Suggest surfaces at the sensor's current elevation. A ray must still confirm support.
	var candidates := []
	for shape in nodes:
		var center: Variant
		if shape.get_parent() is AnimatableBody2D or shape.get_parent() is AnimatableBody3D:
			continue
		if sensor is Vector3 and shape is CollisionShape3D and shape.shape is BoxShape3D and shape.get_parent() is StaticBody3D:
			center = shape.to_global(Vector3.UP * shape.shape.size.y * 0.5)
		elif sensor is Vector2 and shape is CollisionShape2D and shape.shape is RectangleShape2D and shape.get_parent() is StaticBody2D:
			center = shape.to_global(Vector2.UP * shape.shape.size.y * 0.5)
		else:
			continue
		if shape.disabled or not center.is_finite() or not is_equal_approx(center.y, sensor.y):
			continue
		var surface := _box_surface(shape, typeof(sensor))
		surface.merge({"shape": str(current_scene.get_path_to(shape)), "point": _components(center),
			"distance": center.distance_to(owner_point)})
		candidates.append(surface)
	candidates.sort_custom(func(first, second): return first.distance < second.distance)
	return candidates.slice(0, 2)


func _occupied_at_height(nodes: Array[Node], sensor: Variant) -> Array:
	# A ray that starts inside a pedestal can report the floor underneath it.
	# Keep collision volumes crossing the standing plane for a second check.
	var solids := []
	for shape in nodes:
		var parent := shape.get_parent()
		if not (parent is StaticBody3D or parent is StaticBody2D):
			continue
		if parent is AnimatableBody2D or parent is AnimatableBody3D or int(parent.get("collision_layer")) == 0:
			continue
		var surface := _box_surface(shape, typeof(sensor))
		if surface.is_empty():
			continue
		var depth: float = (surface.point[1] - sensor.y) if sensor is Vector3 else (sensor.y - surface.point[1])
		if depth > 0.0001 and depth <= 2.0 * surface.half[1] + 0.0001:
			solids.append(surface)
			if solids.size() == 24:
				break
	return solids


func _survey_targets(nodes: Array[Node]) -> Dictionary:
	var movers := []
	var sensors := []
	var scene_clocks := []
	for actor in nodes:
		if not (actor is Node2D or actor is Node3D) or actor.get_script() == null:
			continue
		var script: Script = actor.get_script()
		var point: Variant = actor.get("global_position")
		var moving := actor is AnimatableBody2D or actor is AnimatableBody3D
		var timing := {}
		var track_axis := ""
		var windows := {}
		var first_sensor := sensors.size()
		for field in script.get_script_property_list():
			if not (int(field.usage) & PROPERTY_USAGE_EDITOR):
				continue
			var key := str(field.name)
			if field.type in [TYPE_FLOAT, TYPE_INT] and key.ends_with("_seconds"):
				var window: Variant = actor.get(key)
				if typeof(window) in [TYPE_INT, TYPE_FLOAT] and is_finite(window) and window > 0:
					windows[key] = window
			if (moving or key in ["period", "cycle_seconds", "cycle_duration"]) and field.type in [TYPE_FLOAT, TYPE_INT] and timing.size() < 6:
				var value: Variant = actor.get(key)
				if typeof(value) in [TYPE_INT, TYPE_FLOAT] and is_finite(value):
					timing[key] = value
			if field.type != typeof(point):
				continue
			var displacement: Variant = actor.get(key)
			if typeof(displacement) != typeof(point) or not displacement.is_finite() or displacement.is_zero_approx():
				continue
			if key in ["travel", "travel_vector", "motion", "displacement"]:
				var direction: Variant = displacement.abs()
				var major: int = direction.max_axis_index()
				if is_equal_approx(direction.length(), direction[major]):
					track_axis = "xyz"[major]
			if sensors.size() >= 2:
				continue
			for child in actor.get_children():
				if not (child is Area2D or child is Area3D):
					continue
				var sensor: Variant = child.get("global_position")
				if typeof(sensor) != typeof(point) or not (sensor - point).is_equal_approx(displacement):
					continue
				sensors.append({"node": str(current_scene.get_path_to(child)), "owner": str(current_scene.get_path_to(actor)),
					"origin": _components(point), "world": _components(sensor), "property": key, "script": script.resource_path,
					"surfaces": _approach_points(nodes, point, sensor), "solids": _occupied_at_height(nodes, sensor)})
				break
		if windows.size() == 1:
			for index in range(first_sensor, sensors.size()):
				sensors[index]["windows"] = windows
		# An independently moving object can supply a local rhythm. Its value
		# is usable only after the Python side confirms motion in a replay.
		if not moving and track_axis != "" and not timing.is_empty() and scene_clocks.size() < 6:
			scene_clocks.append({"node": str(current_scene.get_path_to(actor)), "axis": track_axis, "values": timing})
		if moving and not timing.is_empty() and movers.size() < 2:
			var mover := {"node": str(current_scene.get_path_to(actor)), "script": script.resource_path,
				"axes": "xyz" if actor is Node3D else "xy", "values": timing}
			var decks := []
			for child in actor.get_children():
				var deck := _box_surface(child, typeof(point))
				if not deck.is_empty():
					decks.append(deck)
			if decks.size() == 1:
				mover["deck"] = decks[0]
				mover["deck"]["offset_y"] = decks[0].point[1] - point.y
			movers.append(mover)
	return {"movers": movers, "sensors": sensors, "ticks_per_second": Engine.physics_ticks_per_second,
		"scene_clocks": scene_clocks}


func _observable_properties(actor: Node) -> PackedStringArray:
	var names := PackedStringArray()
	var script: Script = actor.get_script()
	if script == null:
		return names
	for field in script.get_script_property_list():
		var key := str(field.name)
		if key.begins_with("_") or key.length() > 48 or not key.is_valid_identifier():
			continue
		if field.type in [TYPE_BOOL, TYPE_INT, TYPE_FLOAT, TYPE_STRING, TYPE_VECTOR2, TYPE_VECTOR3, TYPE_VECTOR2I, TYPE_VECTOR3I]:
			names.append(key)
			if names.size() >= 16:
				break
	return names


func _numeric_snapshot(value: Variant, depth: int) -> Variant:
	if typeof(value) in [TYPE_INT, TYPE_FLOAT] and is_finite(value):
		return value
	if value is Vector2 or value is Vector2i:
		return [value.x, value.y]
	if value is Vector3 or value is Vector3i:
		return [value.x, value.y, value.z]
	if value is Dictionary and depth > 0 and value.size() <= 64:
		var record := {}
		for k in value:
			if k is String and k.is_valid_identifier() and not k.begins_with("_") and k.length() <= 48:
				var child: Variant = _numeric_snapshot(value[k], depth - 1)
				if child != null:
					record[k] = child
		if not record.is_empty():
			return record
	return null


func _startup_state(nodes: Array[Node]) -> Dictionary:
	# Sample only plain script fields. Avoid computed properties and never call setup methods.
	var result := {}
	var room := 12288
	var declarations := RegEx.new()
	declarations.compile("(?m)^(?:@[A-Za-z_]+(?:\\([^\\n]*?\\))?[ \\t]+)*var[ \\t]+(\\w+)\\b([^\\n]*)")
	for actor in nodes:
		if result.size() >= 48 or room < 128:
			break
		var script: Script = actor.get_script()
		if not (script is GDScript) or not script.resource_path.ends_with(".gd") or script.source_code.length() > 100000:
			continue
		var refs := {}
		var values := {}
		for field in declarations.search_all(script.source_code):
			var key := field.get_string(1)
			var tail := field.get_string(2).get_slice("#", 0).strip_edges()
			if key.begins_with("_") or key.length() > 48 or tail.ends_with(":") or "get =" in tail or "set =" in tail:
				continue
			var v: Variant = actor.get(key)
			if v is Node and is_instance_valid(v) and current_scene.is_ancestor_of(v):
				refs[key] = str(current_scene.get_path_to(v))
			else:
				var observed: Variant = v if v is bool else _numeric_snapshot(v, 2)
				if observed != null:
					values[key] = observed
		if values.is_empty() and refs.is_empty():
			continue
		var path := str(current_scene.get_path_to(actor))
		var snapshot := {"script": script.resource_path, "refs": refs, "values": values}
		var size := JSON.stringify(snapshot).to_utf8_buffer().size() + path.to_utf8_buffer().size() + 8
		if size <= room:
			result[path] = snapshot
			room -= size
	return result


func _scene_context() -> Dictionary:
	var landmarks := []
	var signatures := {}
	var properties := {}
	var nodes := _scene_nodes(SCENE_SCAN_LIMIT)
	for node in nodes:
		if properties.size() < 12:
			var names := _observable_properties(node)
			if not names.is_empty():
				properties[str(current_scene.get_path_to(node))] = names
		if (node == current_scene or node is CharacterBody2D or node is CharacterBody3D) and signatures.size() < 6:
			var methods := _setup_signatures(node)
			if not methods.is_empty():
				signatures[str(current_scene.get_path_to(node))] = methods
		if landmarks.size() >= 24 or not (node is Node2D or node is Node3D):
			continue
		if not (node.get_script() != null or node is CollisionObject2D or node is CollisionObject3D
				or node is Marker2D or node is Marker3D):
			continue
		var point: Variant = node.get("global_position")
		var landmark := {"node": str(current_scene.get_path_to(node)), "class": node.get_class(),
			"world_position": _components(point)}
		if not node.is_visible_in_tree():
			landmark["visible"] = false
		landmarks.append(landmark)
	return {"scene_landmarks": landmarks, "setup_signatures": signatures, "scene_properties": properties,
		"survey_targets": _survey_targets(nodes), "_startup_state": _startup_state(nodes)}


func _name_key(value: String) -> String:
	return value.to_lower().replace("_", "").replace("-", "").replace(" ", "")


func _node_hint(requested: String) -> String:
	if current_scene == null:
		return ""
	# A resource family can have multiple instances. Return paths for the agent to
	# disambiguate and require an exact path for every measured observation.
	var leaf := requested.get_file()
	var key := _name_key(leaf)
	var tiers: Array[Array] = [[], [], [], []]
	for candidate in _scene_nodes(4096):
		var name := str(candidate.name)
		var candidate_key := _name_key(name)
		var script: Script = candidate.get_script()
		var script_key := _name_key(script.resource_path.get_file().get_basename()) if script != null else ""
		var scene_key := _name_key(candidate.scene_file_path.get_file().get_basename())
		var tier := -1
		if name.nocasecmp_to(leaf) == 0:
			tier = 0
		elif not key.is_empty() and candidate_key == key:
			tier = 1
		elif not key.is_empty() and candidate_key.begins_with(key) and candidate_key.substr(key.length()).is_valid_int():
			tier = 2
		elif not key.is_empty() and (script_key == key or scene_key == key):
			tier = 3
		if tier >= 0 and tiers[tier].size() < 4:
			var methods: Array = script.get_script_method_list() if script != null else []
			tiers[tier].append(str(current_scene.get_path_to(candidate)) + _method_hint(methods))
	for matches in tiers:
		if not matches.is_empty():
			return ". Matching scene paths: " + " | ".join(PackedStringArray(matches))
	var parent_path := requested.get_base_dir()
	while not parent_path.is_empty():
		var parent := current_scene.get_node_or_null(NodePath(parent_path))
		if parent != null:
			var children := PackedStringArray()
			for child in parent.get_children().slice(0, 8):
				children.append(str(current_scene.get_path_to(child)))
			if not children.is_empty():
				return ". Children of " + parent_path + ": " + ", ".join(children)
			break
		parent_path = parent_path.get_base_dir()
	var roots := PackedStringArray()
	for child in current_scene.get_children().slice(0, 16):
		roots.append(str(child.name))
	return "" if roots.is_empty() else ". Top-level scene nodes: " + ", ".join(roots)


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


func _vector(components: Array) -> Variant:
	if components.size() == 2:
		return Vector2(components[0], components[1])
	return Vector3(components[0], components[1], components[2])


func _ray(spec: Dictionary) -> Dictionary:
	var address := str(spec.origin)
	var origin := current_scene.get_node_or_null(NodePath(address)) if current_scene != null else null
	if origin == null:
		return {"error": "Missing ray origin: " + address + _node_hint(address)}
	if not ((origin is Node2D and spec.delta.size() == 2) or (origin is Node3D and spec.delta.size() == 3)):
		return {"error": "The ray delta must match its origin node dimension"}
	# Query in the physics callback, where the space is unlocked even on a
	# project that runs its physics server on a separate thread.
	var query := PhysicsRay.new()
	query.anchor = origin
	query.delta = _vector(spec.delta)
	query.offset = _vector(spec.offset) if spec.has("offset") else null
	query.mask = int(spec.get("mask", 0xffffffff))
	root.add_child(query)
	var reading: Dictionary = await query.finished
	if reading.has("origin_world"):
		reading["origin_world"] = _components(reading["origin_world"])
	var hit := reading.get("collider") as Node
	reading.erase("collider")
	if is_instance_valid(hit) and current_scene != null and (hit == current_scene or current_scene.is_ancestor_of(hit)):
		reading["hit_node"] = str(current_scene.get_path_to(hit))
	return reading


func _method_args(values: Array) -> Dictionary:
	var arguments := []
	for value in values:
		if not value is Dictionary:
			arguments.append(value)
		elif value.has("position_of"):
			var landmark := current_scene.get_node_or_null(NodePath(value.position_of))
			if not (landmark is Node2D or landmark is Node3D):
				var address := str(value.position_of)
				return {"error": "Expected a 2D or 3D position node: " + address + (
					_node_hint(address) if landmark == null else "")}
			var position: Variant = landmark.get("global_position")
			if value.has("offset"):
				var offset: Variant = _vector(value.offset)
				if typeof(position) != typeof(offset):
					return {"error": "Position offset must match the landmark dimension: " + str(value.position_of)}
				position += offset
			arguments.append(position)
		else:
			arguments.append(_vector(value.vector2 if value.has("vector2") else value.vector3))
	return {"arguments": arguments}


func _capture(value: Variant, pointer: String) -> Dictionary:
	# Resolve the selected scalar while the native values and scene objects are live.
	for token in pointer.split("/").slice(1):
		var key: String = token.replace("~1", "/").replace("~0", "~")
		if value is Dictionary and value.has(key):
			value = value[key]
		elif value is Array:
			var offset: int = key.to_int()
			if str(offset) != key or offset < 0 or offset >= value.size():
				return {}
			value = value[offset]
		else:
			var axes: String = COMPONENTS.get(typeof(value), "")
			var component := axes.find(key) if key.length() == 1 else -1
			if component < 0:
				return {}
			value = value[component]
	if value is Node and (value == current_scene or current_scene.is_ancestor_of(value)):
		var reference := "." if value == current_scene else str(current_scene.get_path_to(value))
		return {"value": reference, "node_reference": reference}
	if typeof(value) in [TYPE_NIL, TYPE_BOOL, TYPE_INT, TYPE_STRING, TYPE_STRING_NAME, TYPE_NODE_PATH]:
		return {"value": _value(value)}
	if typeof(value) == TYPE_FLOAT and is_finite(value):
		return {"value": value}
	return {}


func _sprite_span(node: Node, axis: String) -> Array:
	# A local image rectangle is an independent observation, not a collision shape.
	if not node is Node2D or node.top_level or axis not in ["x", "y"]:
		return []
	var candidates := []
	for item in [node] + node.get_children():
		if item is Sprite2D and item.is_visible_in_tree() and item.texture != null:
			candidates.append(item)
	if candidates.size() != 1:
		return []
	var sprite: Sprite2D = candidates[0]
	if sprite.top_level or sprite.material != null:
		return []
	var basis: Transform2D = node.transform
	if sprite != node:
		basis = basis * sprite.transform
	if not is_zero_approx(basis.x.y) or not is_zero_approx(basis.y.x):
		return []
	var box := sprite.get_rect()
	var first := basis * box.position
	var last := basis * box.end
	var index := 0 if axis == "x" else 1
	if not first.is_finite() or not last.is_finite() or is_equal_approx(first[index], last[index]):
		return []
	return [minf(first[index], last[index]), maxf(first[index], last[index])]


func _read_property(node: Node, property_name: String) -> Dictionary:
	var dictionary := property_name.contains("/")
	var parts := property_name.split("/" if dictionary else ".", false, 1)
	var member := parts[0]
	var value: Variant
	var getter := member.trim_suffix("()")
	var declared := _has_name(node.get_property_list(), member)
	if not declared and member == "visual_span" and parts.size() == 2:
		return {"value": _sprite_span(node, parts[1])}
	if not declared and (node is CharacterBody2D or node is CharacterBody3D):
		# Keep passive survey field names readable on subsequent observations.
		var aliases := {"on_floor": "is_on_floor", "on_wall": "is_on_wall",
			"on_ceiling": "is_on_ceiling", "platform_velocity": "get_platform_velocity"}
		getter = aliases.get(member, getter)
	if getter in ["is_on_floor", "is_on_wall", "is_on_ceiling", "get_platform_velocity"] and (member.ends_with("()") or not declared):
		if not (node is CharacterBody2D or node is CharacterBody3D):
			return {"error": "CharacterBody2D or CharacterBody3D required for " + property_name}
		value = node.call(StringName(getter))
	else:
		if not declared:
			var fields := _observable_properties(node)
			var hint := "" if fields.is_empty() else " (script properties: " + ", ".join(fields) + ")"
			return {"error": "Missing property: " + property_name + hint}
		value = node.get(StringName(member))
	if dictionary:
		if not value is Dictionary or not value.has(parts[1]):
			return {"error": "Missing dictionary key: " + property_name}
		return {"value": _value(value[parts[1]])}
	if parts.size() == 2:
		var axes: String = COMPONENTS.get(typeof(value), "")
		var component := axes.find(parts[1])
		if component < 0:
			return {"error": "Unsupported component: " + property_name}
		value = value[component]
	return {"value": _value(value)}


func _tick() -> int:
	return Engine.get_physics_frames() - _origin_tick


func _clock() -> void:
	if paused:
		_paused_ticks += 1
	else:
		_game_seconds += Engine.time_scale / Engine.physics_ticks_per_second


func _scene_path() -> String:
	return current_scene.scene_file_path if current_scene != null else ""


func _stamp() -> Dictionary:
	return {"physics_tick": _tick(), "game_seconds": _game_seconds, "paused": paused,
		"scene": _scene_path(), "scene_epoch": _scene_epoch}


func _transition() -> void:
	_scene_epoch += 1
	_known_nodes.clear()
	if _scenes.size() == 16:
		_scenes.remove_at(1)
	_scenes.append(_stamp())
	# Some scene changes release inputs. Restore only a missing press, never re-trigger a held action.
	var resume := []
	for action in _held:
		if InputMap.has_action(action) and not Input.is_action_pressed(action):
			resume.append(action)
	if not resume.is_empty():
		_dispatch(resume, true, -1)


func _read(address: String, field: String, condition := false, hint := true) -> Dictionary:
	match field:
		"@steer_gap":
			if not is_finite(_steer_gap):
				return {"error": "No visible pair observed during the last approach"}
			return {"value": _steer_gap}
		"@scene": return {"value": _scene_path()}
		"@paused": return {"value": paused}
		"@game_seconds": return {"value": _game_seconds}
		"@physics_tick": return {"value": _tick()}
	var node: Node
	if address.begins_with("@autoload/"):
		var name := address.trim_prefix("@autoload/")
		if ProjectSettings.has_setting("autoload/" + name):
			node = root.get_node_or_null(NodePath(name))
		if node == null:
			return {"error": "Missing project autoload: " + name}
	elif current_scene == null:
		return {"error": "Scene transition in progress"}
	else:
		node = current_scene.get_node_or_null(NodePath(address))
		if node == null:
			if _known_nodes.has(address):
				return {"error": "Previously observed node left the scene: " + address}
			if ProjectSettings.has_setting("autoload/" + address):
				return {"error": "Use @autoload/" + address + " for this project singleton"}
			var label := "Missing condition node: " if condition else "Missing node: "
			return {"error": label + address + (_node_hint(address) if hint else "")}
		_known_nodes[address] = true
	return _read_property(node, field)


func _monitor() -> void:
	# Keep the first sample, first change and a short tail independently for each field.
	for address in _monitors:
		var state: Dictionary = _monitors[address]
		var parts := str(address).split(":", true, 1)
		var value := _read(parts[0] if parts.size() == 2 else ".", parts[-1], false, false)
		var point := {"physics_tick": _tick(), "scene_epoch": _scene_epoch}
		if value.has("error"):
			if not state.has("first_error"):
				point["error"] = str(value.error).left(160)
				state["first_error"] = point
			continue
		point["value"] = value.value
		if not state.has("first"):
			state["first"] = point
		elif state.last.value != value.value:
			state.changes += 1
			if state.changes == 1:
				state["first_change"] = point
			if state.recent.size() == 3:
				state.recent.pop_front()
			state.recent.append(point)
		state["last"] = point


func _condition_match(value: Variant, expected: Variant) -> Variant:
	var numeric := typeof(value) in [TYPE_INT, TYPE_FLOAT]
	if expected is Dictionary:
		if numeric:
			return expected.get("min", -INF) <= value and value <= expected.get("max", INF)
	elif typeof(value) == typeof(expected) or (numeric and typeof(expected) in [TYPE_INT, TYPE_FLOAT]):
		return value == expected
	return null


func _test(condition: Dictionary) -> Dictionary:
	var reading := _read(condition.get("node", "."), condition.observe, true)
	if reading.has("error"):
		return reading
	var matches: Variant = _condition_match(reading.value, condition.expect)
	if matches == null:
		return {"error": "Incompatible condition value for " + condition.observe}
	return {"value": matches, "observed": reading.value}


func _wait_until(step: Dictionary, count: int) -> Dictionary:
	var result := {}
	var deadline := _tick() + count
	while _tick() < deadline:
		await physics_frame
		await process_frame
		if step.has("until") and current_scene != null:
			result = _test(step.until)
			if result.get("value", false) or result.has("error"):
				break
	if step.has("until") and current_scene == null:
		result = {"error": "Scene transition in progress at deadline"}
	return result


func _dispatch(actions: Array, pressed: bool, step: int) -> void:
	_stream.append({"step": step, "actions": actions, "pressed": pressed, "physics_tick": _tick()})
	for action in actions:
		if pressed:
			_held[action] = true
		else:
			_held.erase(action)
		var event := InputEventAction.new()
		event.action = action
		event.pressed = pressed
		event.strength = 1.0 if pressed else 0.0
		Input.parse_input_event(event)
	Input.flush_buffered_events()


func _steer(step: Dictionary, index: int, events: Array) -> Dictionary:
	# Straight-line feedback on two explicitly addressed visible actors. Only ordinary input changes.
	_steer_gap = INF
	var policy: Dictionary = step.steer
	var end := _tick() + int(step.frames)
	var active := []
	var epoch := _scene_epoch
	var changes := 0
	var reason := "deadline"
	var previous := Vector2.ZERO
	var strides: Array[float] = []
	var movement := {}
	while true:
		if current_scene == null or epoch != _scene_epoch:
			reason = "scene_changed"
			break
		var actor := current_scene.get_node_or_null(NodePath(policy.actor)) as Node2D
		var target := current_scene.get_node_or_null(NodePath(policy.target)) as Node2D
		if actor == null or target == null or not actor.is_visible_in_tree() or not target.is_visible_in_tree():
			reason = "visible_nodes_required"
			break
		var difference := target.global_position - actor.global_position
		_steer_gap = minf(_steer_gap, maxf(absf(difference.x), absf(difference.y)))
		# A sudden relocation can leave the old destination visible. Release
		# the keys and resample instead of steering back toward the old point.
		if not active.is_empty():
			var stride := previous.distance_to(actor.global_position)
			if strides.size() >= 3 and stride > maxf(4.0 * float(strides.max()), 2.0 * float(policy.tolerance)):
				reason = "motion_discontinuity"
				movement = {"distance": stride, "prior_max": strides.max()}
				break
			if stride > 0:
				strides.append(stride)
				if strides.size() > 8:
					strides.pop_front()
		previous = actor.global_position
		var wanted := []
		if absf(difference.x) > float(policy.tolerance):
			wanted.append(policy.x[int(difference.x > 0)])
		if absf(difference.y) > float(policy.tolerance):
			wanted.append(policy.y[int(difference.y > 0)])
		if wanted.is_empty():
			reason = "within_tolerance"
			break
		if _tick() >= end:
			break
		if active != wanted:
			if changes >= 8:
				reason = "direction_change_limit"
				break
			changes += 1
			var release := active.filter(func(a): return a not in wanted)
			var press := wanted.filter(func(a): return a not in active)
			if not release.is_empty():
				_dispatch(release, false, index)
			if not press.is_empty():
				events.append({"step": index, "actions": press, "physics_tick": _tick()})
				_dispatch(press, true, index)
			active = wanted
		await physics_frame
		await process_frame
	if not active.is_empty():
		_dispatch(active, false, index)
	var result := {"step": index, "reason": reason, "physics_tick": _tick(), "changes": changes}
	if not movement.is_empty():
		result["movement"] = movement
	return result


func _live_snapshot(terrain: bool) -> Dictionary:
	var nodes := {}
	var maps := {}
	for actor in _scene_nodes(SCENE_SCAN_LIMIT):
		var path := str(current_scene.get_path_to(actor))
		if terrain and actor is TileMapLayer and actor.tile_set != null:
			var cells: Array[Vector2i] = actor.get_used_cells()
			if cells.size() > 0 and cells.size() <= SCENE_SCAN_LIMIT:
				var points := []
				for cell in cells:
					var point: Vector2 = actor.to_global(actor.map_to_local(cell))
					points.append([point.x, point.y])
				maps[path] = {"step": actor.tile_set.tile_size.x, "centres": points}
		var script: Script = actor.get_script()
		if script == null and not actor is CollisionObject2D:
			continue
		var fields := {}
		if actor is Node2D:
			fields["@xy"] = [actor.global_position.x, actor.global_position.y]
		if script != null:
			for prop in script.get_script_property_list():
				var key := str(prop.name)
				if key.begins_with("_") or not key.is_valid_identifier():
					continue
				if prop.type in [TYPE_BOOL, TYPE_INT, TYPE_FLOAT, TYPE_STRING, TYPE_STRING_NAME]:
					var value: Variant = actor.get(key)
					if typeof(value) in [TYPE_BOOL, TYPE_INT, TYPE_FLOAT, TYPE_STRING, TYPE_STRING_NAME] and str(value).length() <= 160:
						fields[key] = value
		if not fields.is_empty():
			nodes[path] = fields
	var state := _stamp()
	state.merge({"nodes": nodes, "maps": maps, "stream": _stream.duplicate(), "transitions": _scenes.duplicate()})
	_stream.clear()
	_scenes.clear()
	return state


func _live() -> void:
	# Block between decisions. No physics time passes while the strategy role reasons.
	var epoch := -1
	var index := 0
	while true:
		print("GAMEPLAY_LIVE=", JSON.stringify(_live_snapshot(epoch != _scene_epoch)))
		epoch = _scene_epoch
		var step = JSON.parse_string(OS.read_string_from_stdin())
		if not step is Dictionary or not step.has("frames"):
			quit(0)
			return
		var actions: Array = step.get("input", [])
		for action in actions:
			if not InputMap.has_action(action):
				_fail("Unknown player input: " + str(action))
				return
		if not actions.is_empty():
			_dispatch(actions, true, index)
		await _wait_until({}, int(step.frames))
		if not actions.is_empty():
			_dispatch(actions, false, index)
		index += 1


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
	_origin_tick = Engine.get_physics_frames()
	physics_frame.connect(_clock)
	_scenes.append(_stamp())
	scene_changed.connect(_transition)
	if spec.get("live", false):
		await _live()
		return
	for address in spec.get("monitor", []):
		_monitors[address] = {"changes": 0, "recent": []}
	if not _monitors.is_empty():
		_monitor()
		process_frame.connect(_monitor)
	var input_actions := _input_actions()
	var scene_methods := _scene_methods()
	var observations := []
	var input_events := []
	var skipped_steps := []
	var steering := []
	var sample_bodies: bool = spec.get("sample_bodies", false)
	# Input feedback must still work after the one-time scene survey.
	var track_bodies := sample_bodies
	for command in spec.steps:
		if command.has("input") or command.has("steer") or command.get("pressed", false):
			track_bodies = true
			break
	var start_epoch := _scene_epoch
	var start_bodies := _body_positions() if track_bodies else {}
	var context := _scene_context() if sample_bodies else {}
	var blocked_at := -1
	for index in range(spec.steps.size()):
		var step: Dictionary = spec.steps[index]
		var condition_result: Dictionary = {}
		if blocked_at >= 0:
			# Preserve the original sample indices for comparison on another build.
			skipped_steps.append({"step": index, "blocked_at": blocked_at, "physics_tick": _tick()})
			if step.has("observe") or step.has("until"):
				var source: Dictionary = step.get("until", step)
				var fields: Array = source.observe if source.observe is Array else [source.observe]
				for field in fields:
					var parts := str(field).split(":", true, 1)
					var missing := _stamp()
					missing.merge({"step": index, "node": parts[0] if parts.size() == 2 else source.get("node", "."),
						"property": "until(" + parts[-1] + ")" if step.has("until") else parts[-1],
						"error": "Prerequisite not reached"})
					observations.append(missing)
			continue
		if step.has("when"):
			var gate := _test(step.when)
			if not gate.get("value", false):
				gate.merge({"step": index, "physics_tick": _tick()})
				skipped_steps.append(gate)
				if step.has("until"):
					var skipped := _stamp()
					skipped.merge({"step": index, "node": step.until.get("node", "."),
						"property": "until(" + step.until.observe + ")", "error": "Step skipped by when"})
					observations.append(skipped)
				continue
		if step.has("wait"):
			condition_result = await _wait_until(step, int(step.wait))
		elif step.has("ray"):
			var ray := await _ray(step.ray)
			if ray.has("error") and not spec.get("allow_partial", false):
				_fail(ray.error)
				return
			var measure := str(step.ray.get("measure", "distance"))
			if measure == "hit" and ray.has("value"):
				ray["distance"] = ray.value
				ray["value"] = ray.distance != null
			ray.merge({"step": index, "node": str(step.ray.origin), "property": "ray_" + measure})
			ray.merge(_stamp())
			observations.append(ray)
		elif step.has("steer"):
			for action in step.steer.x + step.steer.y:
				if not InputMap.has_action(action):
					_fail("Unknown steering action: " + str(action))
					return
			steering.append(await _steer(step, index, input_events))
		elif step.has("action") or step.has("input"):
			var actions: Array = step.input if step.has("input") else [step.action]
			for action in actions:
				if not InputMap.has_action(action):
					_fail("Unknown InputMap action: " + str(action) + ". Available: " + ", ".join(input_actions))
					return
			var press: bool = step.get("pressed", true)
			var tick := _tick()
			_dispatch(actions, press, index)
			if press:
				input_events.append({"step": index, "actions": actions, "physics_tick": tick})
			# Advance after dispatch without inserting a new step.
			# Only input releases itself. A manual press persists across steps.
			if step.has("frames"):
				condition_result = await _wait_until(step, int(step.frames))
			if step.has("input"):
				_dispatch(actions, false, index)
		else:
			if step.has("call"):
				if current_scene == null:
					_fail("Scene has exited")
					return
				var node_path := str(step.get("node", "."))
				var node := current_scene.get_node_or_null(NodePath(node_path))
				if node == null:
					_fail("Missing node: " + node_path + _node_hint(node_path))
					return
				var script: Script = node.get_script()
				var methods: Array = script.get_script_method_list() if script != null else []
				if not _has_name(methods, step["call"]):
					_fail("Missing script method: " + str(step["call"]) + " on " + node_path + _method_hint(methods))
					return
				var inputs := _method_args(step.get("args", []))
				if inputs.has("error"):
					_fail(inputs.error)
					return
				var returned: Variant = node.callv(StringName(step["call"]), inputs.arguments)
				for pointer in step.get("capture", []):
					var reading := _capture(returned, pointer)
					if reading.is_empty():
						_fail("Missing or non-scalar value at capture pointer: " + pointer)
						return
					reading.merge({"step": index, "node": node_path, "property": str(step["call"]) + "()" + pointer})
					reading.merge(_stamp())
					observations.append(reading)
			else:
				var properties: Array = step.observe if step.observe is Array else [step.observe]
				for member in properties:
					var address := str(member).split(":", true, 1)
					var node_path := address[0] if address.size() == 2 else str(step.get("node", "."))
					var property_name := address[-1]
					var reading := _read(node_path, property_name)
					if reading.has("error") and not spec.get("allow_partial", false):
						_fail(reading.error)
						return
					reading.merge({"step": index, "node": node_path, "property": property_name})
					reading.merge(_stamp())
					observations.append(reading)
					if step.has("proceed_if") and (not reading.has("value") or _condition_match(reading.value, step.proceed_if) != true):
						blocked_at = index
		if not condition_result.is_empty():
			if condition_result.has("error") and not spec.get("allow_partial", false):
				_fail(condition_result.error)
				return
			condition_result.merge({"step": index, "node": step.until.get("node", "."),
				"property": "until(" + step.until.observe + ")"})
			condition_result.merge(_stamp())
			observations.append(condition_result)
	if not _held.is_empty():
		_dispatch(_held.keys(), false, spec.steps.size())
	var result := {
		"observations": observations, "input_actions": input_actions, "input_events": input_events,
		"scene_methods": scene_methods, "action_stream": _stream, "scene_events": _scenes,
		"replay_timing": {"physics_ticks": _tick(), "ticks_per_second": Engine.physics_ticks_per_second,
			"game_seconds": _game_seconds, "paused_ticks": _paused_ticks},
	}
	if not _monitors.is_empty():
		result["monitors"] = _monitors
	if not skipped_steps.is_empty():
		result["skipped_steps"] = skipped_steps
	if not steering.is_empty():
		result["steering"] = steering
		if current_scene != null:
			var arrival := _scene_context()
			result["after_steering"] = {"scene": _scene_path(), "epoch": _scene_epoch,
				"scene_properties": arrival.scene_properties, "scene_landmarks": arrival.scene_landmarks}
	if track_bodies:
		result["body_motion"] = {"before": start_bodies, "after": _body_positions(),
			"before_epoch": start_epoch, "after_epoch": _scene_epoch}
	if sample_bodies:
		result.merge(context)
	print("GAMEPLAY_REPLAY_RESULT=", JSON.stringify(result))
	quit(0)
