"""Direct component placements in saved Bambu projects, including negative parts."""

import ntpath
import xml.etree.ElementTree as ET
from itertools import product
from typing import Literal

from pydantic import BaseModel, ConfigDict, StrictInt

from .geometry import (
    EXTERNAL_MODEL,
    MAX_COMPONENTS,
    MAX_MODEL_BYTES,
    MAX_TRIANGLES,
    MODEL,
    _apply,
    _bounds,
    _compose,
    _matrix,
    _number,
    _production,
    _project,
    _tag,
    _transform,
    _value,
    _vector,
)
from .projects import project_revision


class Placement(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    instance: StrictInt
    part_id: StrictInt | None = None
    position: list[float] | None = None
    space: Literal["world", "local"] = "world"
    rotation: list[float] | None = None
    scale: list[float] | None = None
    subtype: Literal["normal_part", "negative_part"] | None = None


class _MeshBounds:
    """XML parser target. Retain one bounding box per mesh, never its triangle list."""

    def __init__(self):
        self.boxes = {}
        self.stack = []
        self.identifier = None

    def doctype(self, *args):
        raise ValueError("The archive contains an XML document type declaration.")

    def start(self, tag, attributes):
        if not self.stack:
            if (
                tag != _tag("model")
                or attributes.get("unit", "millimeter") != "millimeter"
                or set(attributes.get("requiredextensions", "").split()) - {"p"}
            ):
                raise ValueError("Expected a supported millimeter mesh.")
        elif tag == _tag("object"):
            identifier = attributes["id"]
            if (
                self.identifier is not None
                or identifier in self.boxes
                or self.stack[-1] != _tag("resources")
            ):
                raise ValueError("Invalid or duplicate mesh object.")
            if len(self.boxes) >= MAX_COMPONENTS:
                raise ValueError("Too many mesh objects.")
            self.identifier = identifier
            self.low = [float("inf")] * 3
            self.high = [float("-inf")] * 3
            self.vertices = self.faces = 0
        elif tag == _tag("vertex"):
            if self.identifier is None or self.stack[-1] != _tag("vertices"):
                raise ValueError("Unexpected mesh vertex.")
            for axis, key in enumerate("xyz"):
                coordinate = _number(attributes[key])
                self.low[axis] = min(self.low[axis], coordinate)
                self.high[axis] = max(self.high[axis], coordinate)
            self.vertices += 1
        elif tag == _tag("triangle"):
            if self.identifier is None or self.stack[-1] != _tag("triangles"):
                raise ValueError("Unexpected mesh triangle.")
            for key in ("v1", "v2", "v3"):
                if not 0 <= int(attributes[key]) < self.vertices:
                    raise ValueError("A triangle has an invalid vertex index.")
            self.faces += 1
        elif tag == _tag("components"):
            raise ValueError("Expected direct mesh components.")
        if len(self.stack) >= 32:
            raise ValueError("Mesh nesting is too deep.")
        self.stack.append(tag)

    def end(self, tag):
        self.stack.pop()
        if tag == _tag("object"):
            if not self.faces:
                raise ValueError("Part has no triangles.")
            self.boxes[self.identifier] = self.low, self.high
            self.identifier = None

    def close(self):
        return self.boxes


def mesh_boxes(project, path):
    key = path.casefold()
    if key not in project.mesh_bounds:
        parser = ET.XMLParser(target=_MeshBounds())
        with project.archive.open(project.members[key]) as stream:
            while chunk := stream.read(1024 * 1024):
                parser.feed(chunk)
        project.mesh_bounds[key] = parser.close()
    return project.mesh_bounds[key]


def _components(project, item):
    identifier = item.get("objectid")
    objects = [
        node
        for node in project.model.findall(f"{_tag('resources')}/{_tag('object')}")
        if node.get("id") == identifier
    ]
    if len(objects) != 1:
        raise ValueError("A referenced model object is missing or duplicated.")
    components = objects[0].find(_tag("components"))
    if components is None:
        return []
    if len(components) > MAX_COMPONENTS or objects[0].find(_tag("mesh")) is not None:
        raise ValueError("Unsupported component layout.")
    settings = [node for node in project.config.findall("object") if node.get("id") == identifier]
    if len(settings) > 1:
        raise ValueError("Duplicate object settings.")
    parts = {}
    if settings:
        for part in settings[0].findall("part"):
            if part.get("id") in parts:
                raise ValueError("Ambiguous part settings.")
            parts[part.get("id")] = part
    result = []
    for node in components:
        path = node.get(_production("path"), "/" + MODEL)
        if node.tag != _tag("component") or (
            path != "/" + MODEL
            and (not path.startswith("/") or not EXTERNAL_MODEL.fullmatch(path[1:]))
        ):
            raise ValueError("The project has an unsupported component path.")
        if path[1:].casefold() not in project.members and path[1:].casefold() not in project.models:
            raise ValueError("Missing component model.")
        result.append((node, parts.get(node.get("objectid")), path[1:]))
    return result


def _world_bounds(project, path, component, parent):
    transform = _compose(_matrix(component.get("transform")), parent)
    identifier = component.get("objectid")
    if (
        path == MODEL
        or path.casefold() not in project.members
        or project.members[path.casefold()].file_size <= MAX_MODEL_BYTES
    ):
        triangles = project._object_triangles(
            path, identifier, transform, frozenset(), iter(range(MAX_COMPONENTS))
        )
        return _bounds(_limited_triangles(triangles))
    low, high = mesh_boxes(project, path)[identifier]
    corners = product(*zip(low, high))
    return _bounds([(_apply(point, transform) for point in corners)])


def _limited_triangles(triangles):
    for index, triangle in enumerate(triangles):
        if index >= MAX_TRIANGLES:
            raise ValueError("This part exceeds the triangle limit.")
        yield triangle


def component_bounds(project, item):
    components = _components(project, item)
    if not components:
        return None
    parent = _matrix(item.get("transform"))
    boxes = []
    for node, part, path in components:
        bounds = _world_bounds(project, path, node, parent)
        if part is None or part.get("subtype", "normal_part") == "normal_part":
            boxes.append(bounds)
    if not boxes:
        raise ValueError("The object must contain a solid part.")
    return _bounds(boxes)


def list_parts(root, source, instance, include_bounds=False):
    with _project(root, source) as (_, project):
        item, plate, _, _ = project.get_instance(instance)
        parent = _matrix(item.get("transform"))
        parts = []
        for component, settings, path in _components(project, item):
            local = _matrix(component.get("transform"))
            world = _compose(local, parent)
            row = {
                "part_id": int(component.get("objectid")),
                "name": ntpath.basename(_value(settings, "name") or "")
                if settings is not None
                else None,
                "subtype": settings.get("subtype", "normal_part") if settings is not None else None,
                "filament": int(_value(settings, "extruder") or 0)
                if settings is not None
                else None,
                "local_position": list(local[9:]),
                "world_position": list(world[9:]),
                "local_transform": list(local),
                "world_transform": list(world),
            }
            if include_bounds:
                row["world_bounds"] = _world_bounds(project, path, component, parent)
            parts.append(row)
        return {
            "revision": project_revision(project.archive.fp),
            "instance": instance,
            "object_id": int(item.get("objectid")),
            "plate": plate,
            "position": list(parent[9:]),
            "transform": list(parent),
            "parts": parts,
        }


def _local_position(position, parent):
    # 3MF uses row vectors. Undo the translation, then the parent's linear transform.
    a, b, c, d, e, f, g, h, i = parent[:9]
    determinant = a * (e * i - f * h) - b * (d * i - f * g) + c * (d * h - e * g)
    if abs(determinant) < 1e-12:
        raise ValueError("Cannot invert the instance transform.")
    adjugate = (
        e * i - f * h,
        c * h - b * i,
        b * f - c * e,
        f * g - d * i,
        a * i - c * g,
        c * d - a * f,
        d * h - e * g,
        b * g - a * h,
        a * e - b * d,
    )
    delta = tuple(
        value - offset for value, offset in zip(_vector(position, "Position"), parent[9:])
    )
    return _apply(delta, tuple(value / determinant for value in adjugate) + (0, 0, 0))


def _edit_part(project, item, edit):
    identifier = item.get("objectid")
    if sum(other.get("objectid") == identifier for other in project.build) != 1 or any(
        node.get("objectid") == identifier and not node.get(_production("path"))
        for node in project.model.iter(_tag("component"))
    ):
        raise ValueError("Cannot edit parts of a shared object.")
    matches = [
        (node, part)
        for node, part, _ in _components(project, item)
        if int(node.get("objectid")) == edit.part_id
    ]
    if len(matches) != 1 or matches[0][1] is None:
        raise ValueError("Expected one component with matching part settings.")
    component, part = matches[0]
    if edit.subtype is not None:
        if part.get("subtype") not in {"negative_part", "normal_part"}:
            raise ValueError("Cannot convert a modifier part.")
        part.set("subtype", edit.subtype)
    position = edit.position
    if position is not None and edit.space == "world":
        position = _local_position(position, _matrix(item.get("transform")))
    if any(value is not None for value in (position, edit.rotation, edit.scale)):
        # Studio composes the component placement with the import matrix on export.
        # Overwriting the import matrix here would apply the new placement twice.
        _transform(component, position, edit.rotation, edit.scale)
    elif edit.subtype is None:
        raise ValueError("Specify a part change.")


def edit_placements(root, source, output, revision, edits):
    if not 1 <= len(edits) <= MAX_COMPONENTS:
        raise ValueError("Provide 1 to 4096 placements.")
    if len({(edit.instance, edit.part_id) for edit in edits}) != len(edits):
        raise ValueError("Each placement target must be unique.")
    with _project(root, source) as (directory, project):
        if project_revision(project.archive.fp) != revision:
            raise ValueError("The saved project changed. Inspect it again.")
        project.editable()
        # World-space part targets always refer to the final parent placement.
        for edit in sorted(edits, key=lambda edit: edit.part_id is not None):
            item, plate, _, _ = project.get_instance(edit.instance)
            if _value(project.plates[plate], "locked") == "true":
                raise ValueError("The selected plate is locked.")
            if edit.part_id is None:
                if edit.space != "world" or edit.subtype is not None:
                    raise ValueError("Instance edits require world space and no part subtype.")
                _transform(item, edit.position, edit.rotation, edit.scale)
            else:
                _edit_part(project, item, edit)
        for instance in {edit.instance for edit in edits}:
            project.instance_bounds(project.get_instance(instance)[0])
        return project.save(directory, output)
