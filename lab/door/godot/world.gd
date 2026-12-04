extends Node

var player_has_key: bool = false


func take_key(actor: String) -> void:
	if actor == "player":
		player_has_key = true


func use_door(actor: String, target: String) -> void:
	if actor == "player":
		get_node(NodePath(target)).call("use", player_has_key)
