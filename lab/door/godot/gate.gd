extends Node

@export var opens_on_use: bool = false
var is_open: bool = false


func use(has_key: bool) -> void:
	if has_key and opens_on_use:
		is_open = true
