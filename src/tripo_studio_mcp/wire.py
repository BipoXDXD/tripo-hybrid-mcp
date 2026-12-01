"""Translate typed local references to the official Tripo V3 HTTP contract.

References: developers.tripo3d.ai/en/docs/models-import,
generation-image-to-model/standard, generation-multiview-to-model/standard.
"""
from .protocol import ToolInputError


def _reference(value):
    if isinstance(value, str) and value:
        return value
    if not isinstance(value, dict) or len(value) != 1:
        raise ToolInputError("V3 input must resolve to exactly one reference")
    key, ref = next(iter(value.items()))
    if key not in ("file_token", "task_id", "url") or not isinstance(ref, str) or not ref:
        raise ToolInputError("Local file references must be uploaded before serializing V3 input")
    return ref


def _image_views(values, *, exact_slots=False):
    views = {"front", "left", "back", "right"}
    if not isinstance(values, list) or not 2 <= len(values) <= 4:
        raise ToolInputError("Multiview requires 2 to 4 views")
    if any(isinstance(item, dict) and set(item) & views for item in values):
        result = []
        seen = set()
        for item in values:
            if not isinstance(item, dict) or len(item) != 1 or not set(item) <= views:
                raise ToolInputError("Cannot mix view-key and positional multiview references")
            view, ref = next(iter(item.items()))
            if view in seen:
                raise ToolInputError("Duplicate multiview direction")
            seen.add(view)
            if isinstance(ref, dict) and set(ref) == {"object"}:
                obj = ref["object"]
                if not isinstance(obj, dict) or set(obj) != {"bucket", "key"} or not all(isinstance(v, str) and v for v in obj.values()):
                    raise ToolInputError("Image storage object requires bucket and key")
                serialized = {"object": dict(obj)}
            else:
                serialized = _reference(ref)
            result.append({view: serialized})
        if "front" not in seen:
            raise ToolInputError("Multiview requires a front view")
        return result
    if exact_slots and len(values) != 4:
        raise ToolInputError("Texture positional views require four slots")
    result = [_reference(value) if value else "" for value in values]
    if not result[0] or sum(bool(value) for value in result) < 2:
        raise ToolInputError("Multiview requires front and at least one other view")
    return result + [""] * (4 - len(result))


def to_wire_payload(endpoint, payload):
    result = dict(payload)
    if "model_version" in result:
        model = result.pop("model_version")
        if "model" in result and result["model"] != model:
            raise ToolInputError("Conflicting model and model_version")
        result["model"] = model
    if "input" in result:
        result["input"] = _reference(result["input"])
    if "ref_image" in result:
        result["ref_image"] = _reference(result["ref_image"])
    if "inputs" in result:
        values = result["inputs"]
        multiview = endpoint.endswith("/multiview-to-model")
        historical = multiview and len(values) == 1 and isinstance(values[0], dict) and set(values[0]) == {"task_id"}
        if not historical:
            if multiview:
                values = _image_views(values)
            else:
                values = [_reference(v) for v in values]
            result["inputs"] = values
    if isinstance(result.get("texture_prompt"), dict):
        prompt = dict(result["texture_prompt"])
        for key in ("image", "style_image"):
            if key in prompt:
                _reference(prompt[key])  # These fields retain the documented typed-reference form.
        if "images" in prompt:
            prompt["images"] = _image_views(prompt["images"], exact_slots=True)
        result["texture_prompt"] = prompt
    return result
