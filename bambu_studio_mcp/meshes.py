"""Direct mesh editing, Bambu facet annotations and watertight solid operations."""

from copy import deepcopy
from uuid import uuid4
from xml.etree import ElementTree as ET

import manifold3d as manifold
import numpy as np

from . import object_actions as actions
from .geometry import (
    IDENTITY,
    MAX_MODEL_BYTES,
    MAX_TRIANGLES,
    MODEL,
    _compose,
    _format,
    _matrix,
    _metadata,
    _number,
    _production,
    _read_stl,
    _tag,
    _value,
    _vector,
)
from .object_settings import set_field, validate_slot
from .objects import _config, _inverse, _move, _part, _renew_ids

_CHANNELS = {
    "color": "paint_color",
    "supports": "paint_supports",
    "seam": "paint_seam",
    "fuzzy_skin": "paint_fuzzy_skin",
}


def _mesh_node(project, component):
    path = component.get(_production("path"), "/" + MODEL)[1:]
    key = path.casefold()
    if key in project.members and project.members[key].file_size > MAX_MODEL_BYTES:
        raise ValueError(
            "Face and solid edits need a mesh document under 48 MiB. Use part-level assignments or transforms for large files."
        )
    model = project.load_model(path)
    matches = [
        node
        for node in model.findall(f"{_tag('resources')}/{_tag('object')}")
        if node.get("id") == component.get("objectid")
    ]
    if len(matches) != 1 or matches[0].find(_tag("mesh")) is None:
        raise ValueError("Select a direct triangle mesh.")
    return key, matches[0]


def _install(editor, component, part, mesh):
    identifier = editor.allocate()
    filename = f"3D/Objects/mcp_{identifier}.model"
    key = filename.casefold()
    project = editor.project
    if key in project.models or key in project.members:
        raise ValueError("Mesh document name already in use.")
    model = ET.Element(_tag("model"), unit="millimeter", requiredextensions="p")
    ET.SubElement(model, _tag("metadata"), name="BambuStudio:3mfVersion").text = "1"
    resources = ET.SubElement(model, _tag("resources"))
    node = ET.SubElement(resources, _tag("object"), id=identifier, type="model")
    node.set(_production("UUID"), str(uuid4()))
    node.append(mesh)
    ET.SubElement(model, _tag("build"))
    component.set("objectid", identifier)
    component.set(_production("path"), "/" + filename)
    part.set("id", identifier)
    project.models[key] = model
    project.modified_models.add(key)
    return node


def detach_mesh(editor, component, part):
    _, original = _mesh_node(editor.project, component)
    return _install(editor, component, part, deepcopy(original.find(_tag("mesh"))))


def _writable(editor, component, part):
    project = editor.project
    references = sum(
        other.get("objectid") == component.get("objectid")
        and other.get(_production("path")) == component.get(_production("path"))
        for other in project.model.iter(_tag("component"))
    )
    if references > 1:
        return detach_mesh(editor, component, part)
    key, node = _mesh_node(project, component)
    if key != MODEL.casefold():
        project.modified_models.add(key)
    return node


def _add_part(editor, item, component, part, mesh):
    component = deepcopy(component)
    part = deepcopy(part)
    _renew_ids(component)
    _renew_ids(part)
    _install(editor, component, part, mesh)
    editor.composite(item).find(_tag("components")).append(component)
    _config(editor.project, item).append(part)
    return component, part


def _arrays(mesh):
    vertices = mesh.find(_tag("vertices"))
    triangles = mesh.find(_tag("triangles"))
    if (
        vertices is None
        or triangles is None
        or not len(vertices)
        or not 1 <= len(triangles) <= MAX_TRIANGLES
    ):
        raise ValueError("Select a nonempty mesh of at most 300,000 triangles for face edits.")
    points = np.array([[_number(vertex.get(key)) for key in "xyz"] for vertex in vertices])
    faces = np.array([[int(face.get(key)) for key in ("v1", "v2", "v3")] for face in triangles])
    if faces.min() < 0 or faces.max() >= len(points):
        raise ValueError("Triangle vertex outside the mesh.")
    return points, faces


def _mesh(points, faces, attributes=None):
    if (
        not 1 <= len(faces) <= MAX_TRIANGLES
        or not np.isfinite(points).all()
        or np.abs(points).max() > 1_000_000
    ):
        raise ValueError("The resulting mesh is empty or outside geometry limits.")
    mesh = ET.Element(_tag("mesh"))
    vertices = ET.SubElement(mesh, _tag("vertices"))
    for point in points:
        ET.SubElement(vertices, _tag("vertex"), dict(zip("xyz", _format(point).split())))
    triangles = ET.SubElement(mesh, _tag("triangles"))
    for index, face in enumerate(faces):
        fields = {} if attributes is None else attributes[index].copy()
        fields.update(zip(("v1", "v2", "v3"), map(str, face)))
        ET.SubElement(triangles, _tag("triangle"), fields)
    return mesh


def _refresh_stats(part, mesh):
    for old in part.findall("mesh_stat"):
        part.remove(old)
    for field in part.findall("metadata"):
        if field.get("key", "").startswith("source_") or field.get("key") in {
            "matrix",
            "mesh_shared",
        }:
            part.remove(field)
    set_field(part, "matrix", "1 0 0 0 0 1 0 0 0 0 1 0 0 0 0 1")
    ET.SubElement(
        part,
        "mesh_stat",
        face_count=str(len(mesh.find(_tag("triangles")))),
        edges_fixed="0",
        degenerate_facets="0",
        facets_removed="0",
        facets_reversed="0",
        backwards_edges="0",
    )


def _world(component, item):
    return _compose(_matrix(component.get("transform")), _matrix(item.get("transform")))


def _affine(transform):
    return np.array(transform, dtype=float).reshape(4, 3).T.copy()


def _unit(values):
    vector = np.array(_vector(values, "Normal"))
    length = np.linalg.norm(vector)
    if length < 1e-10:
        raise ValueError("Use a nonzero normal.")
    return vector / length


def _paint_code(value):
    # Studio encodes an unsplit face as a leaf with two low zero bits.
    if value < 3:
        return str(value * 4)
    repeats, digit = divmod(value - 3, 15)
    return f"{digit:X}" + "F" * repeats + "C"


def _paint(editor, item, component, part, edit):
    if part.get("subtype", "normal_part") != "normal_part":
        raise ValueError("Paint only solid parts.")
    if edit.channel == "color":
        validate_slot(editor.settings, edit.value)
    elif edit.value > 2 or (edit.channel == "fuzzy_skin" and edit.value > 1):
        raise ValueError("Use 0 to erase, 1 to enforce, or 2 to block supports or seams.")
    node = _writable(editor, component, part)
    mesh = node.find(_tag("mesh"))
    points, faces = _arrays(mesh)
    selected = np.ones(len(faces), dtype=bool)
    if edit.faces is not None:
        if max(edit.faces) >= len(faces):
            raise ValueError("Face ID outside the selected part.")
        selected[:] = False
        selected[edit.faces] = True
    if edit.box is not None or edit.normal is not None:
        matrix = _affine(_world(component, item))
        triangles = (points @ matrix[:, :3].T + matrix[:, 3])[faces]
        if edit.box is not None:
            low, high = np.asarray(edit.box)
            if np.any(low > high):
                raise ValueError("Provide the lower XYZ corner before the upper corner.")
            centers = triangles.mean(axis=1)
            selected &= ((centers >= low) & (centers <= high)).all(axis=1)
        if edit.normal is not None:
            normals = np.cross(triangles[:, 1] - triangles[:, 0], triangles[:, 2] - triangles[:, 0])
            if np.linalg.det(matrix[:, :3]) < 0:
                normals = -normals
            lengths = np.linalg.norm(normals, axis=1)
            selected &= (lengths > 0) & (
                normals @ _unit(edit.normal) >= lengths * (np.cos(np.radians(edit.angle)) - 1e-12)
            )
    if not selected.any():
        raise ValueError("No matching faces. Check world bounds and face direction.")
    key = _CHANNELS[edit.channel]
    triangles = mesh.find(_tag("triangles"))
    for index in np.flatnonzero(selected):
        face = triangles[int(index)]
        if edit.value == 0:
            face.attrib.pop(key, None)
        else:
            face.set(key, _paint_code(edit.value))
    return {
        "part_id": int(part.get("id")),
        "matched_faces": int(selected.sum()),
        "total_faces": len(faces),
    }


def _connected_faces(faces):
    """Group indexed triangles by shared edges without welding coincident solids."""
    parents = list(range(len(faces)))

    def root(index):
        while parents[index] != index:
            parents[index] = parents[parents[index]]
            index = parents[index]
        return index

    edges = {}
    for index, face in enumerate(faces):
        for start, end in ((face[0], face[1]), (face[1], face[2]), (face[2], face[0])):
            neighbor = edges.setdefault((min(start, end), max(start, end)), index)
            parents[root(index)] = root(neighbor)
    groups = {}
    for index in range(len(faces)):
        groups.setdefault(root(index), []).append(index)
    return list(groups.values())


def mesh_summary(project, component):
    _, node = _mesh_node(project, component)
    mesh = node.find(_tag("mesh"))
    points, faces = _arrays(mesh)
    groups = _connected_faces(faces)
    triangles = mesh.find(_tag("triangles"))
    painted = {}
    for channel, key in _CHANNELS.items():
        count = sum(bool(face.get(key)) for face in triangles)
        if count:
            painted[channel] = count
    return {
        "vertices": len(points),
        "triangles": len(faces),
        "shells": len(groups),
        "painted_faces": painted,
    }


def _shells(mesh):
    """Keep the original facet annotations when separating disconnected components."""
    points, faces = _arrays(mesh)
    groups = _connected_faces(faces)
    if not 2 <= len(groups) <= 64:
        raise ValueError(
            f"Found {len(groups)} connected shells. Select 2–64 shells or use a plane cut."
        )
    triangles = mesh.find(_tag("triangles"))
    result = []
    for group in groups:
        used, indices = np.unique(faces[group], return_inverse=True)
        result.append(
            _mesh(points[used], indices.reshape(-1, 3), [triangles[i].attrib for i in group])
        )
    return result


def _solid(project, item, component):
    _, node = _mesh_node(project, component)
    mesh = node.find(_tag("mesh"))
    points, faces = _arrays(mesh)
    if any(set(face.attrib) - {"v1", "v2", "v3"} for face in mesh.find(_tag("triangles"))):
        raise ValueError(
            "Solid operations would discard face attributes. Clear paint or split shells instead."
        )
    solid = manifold.Manifold(manifold.Mesh64(points, faces.astype(np.uint64)))
    if solid.status() != manifold.Error.NoError or solid.is_empty() or solid.volume() <= 0:
        raise ValueError("A closed, consistently oriented solid is required.")
    return solid.transform(_affine(_world(component, item)))


def _solid_mesh(solid, inverse):
    if solid.status() != manifold.Error.NoError or solid.is_empty() or solid.volume() <= 0:
        raise ValueError("The operation produced an empty or invalid solid. Check intersections.")
    if solid.num_tri() > MAX_TRIANGLES:
        raise ValueError("Result exceeds 300,000 triangles.")
    result = solid.transform(_affine(inverse)).to_mesh64()
    return _mesh(result.vert_properties[:, :3], result.tri_verts)


def _new_part(editor, item, edit, mesh, position, name):
    validate_slot(editor.settings, edit.filament)
    if edit.filament and edit.role not in {"normal_part", "modifier_part"}:
        raise ValueError("Cutters and support volumes do not take a project filament.")
    component = ET.Element(_tag("component"))
    component.set(_production("UUID"), str(uuid4()))
    world = IDENTITY[:9] + _vector(position, "Origin")
    component.set("transform", _format(_compose(world, _inverse(_matrix(item.get("transform"))))))
    part = ET.Element("part", subtype=edit.role, uuid=str(uuid4()))
    _metadata(part, "name", name)
    _metadata(part, "extruder", edit.filament)
    _refresh_stats(part, mesh)
    _, created = _add_part(editor, item, component, part, mesh)
    return {"created_parts": [int(created.get("id"))]}


def _shape(editor, item, edit):
    size = _vector(edit.size, "Size")
    if min(size) <= 0 or max(size) > 5000:
        raise ValueError("Size must be positive and at most 5000 mm per axis.")
    if edit.shape == "box":
        solid = manifold.Manifold.cube(size, center=True)
    elif edit.shape == "sphere":
        solid = manifold.Manifold.sphere(0.5, 64).scale(size)
    else:
        solid = manifold.Manifold.cylinder(
            1, 0.5, 0 if edit.shape == "cone" else 0.5, 64, True
        ).scale(size)
    mesh = _solid_mesh(solid, IDENTITY)
    return _new_part(editor, item, edit, mesh, edit.center, edit.shape.title())


def _reshape(editor, item, component, edit):
    if isinstance(edit, actions.Split) and edit.normal is None and edit.distance is None:
        _, node = _mesh_node(editor.project, component)
        return _shells(node.find(_tag("mesh")))
    solid = _solid(editor.project, item, component)
    if isinstance(edit, actions.Split):
        if edit.normal is None or edit.distance is None:
            raise ValueError("A plane cut needs both normal and distance.")
        results = solid.split_by_plane(_unit(edit.normal), _number(edit.distance))
    elif isinstance(edit, actions.Simplify):
        results = [solid.simplify(edit.tolerance_mm)]
    elif isinstance(edit, actions.Boolean):
        if edit.part_id == edit.other_part_id:
            raise ValueError("Select two distinct parts.")
        other = _part(editor.project, item, edit.other_part_id)[0]
        tool = _solid(editor.project, item, other)
        if edit.op == "subtract":
            result = solid - tool
        elif edit.op == "union":
            result = solid + tool
        else:
            result = solid ^ tool
        results = [result]
        editor.remove_part(item, edit.other_part_id)
    else:
        raise ValueError("Unsupported mesh operation.")
    inverse = _inverse(_world(component, item))
    return [_solid_mesh(result, inverse) for result in results]


def edit_mesh(editor, item, edit):
    if isinstance(edit, actions.ImportPart):
        editor.structure()
        vertices, faces = _read_stl(editor.directory, edit.stl)
        return _new_part(
            editor, item, edit, _mesh(np.array(list(vertices)), faces), edit.position, edit.stl
        )
    if isinstance(edit, actions.Shape):
        editor.structure()
        return _shape(editor, item, edit)
    component, part, _ = _part(editor.project, item, edit.part_id)
    if isinstance(edit, actions.Paint):
        return _paint(editor, item, component, part, edit)
    editor.structure()
    if isinstance(edit, actions.Duplicate):
        _, node = _mesh_node(editor.project, component)
        copy, created = _add_part(editor, item, component, part, deepcopy(node.find(_tag("mesh"))))
        _move(
            copy,
            _matrix(item.get("transform")),
            actions.Transform(op="transform", instance=edit.instance, offset=edit.offset),
        )
        return {"created_parts": [int(created.get("id"))]}
    if part.get("subtype", "normal_part") != "normal_part":
        raise ValueError("Choose a solid as the target.")
    try:
        pieces = _reshape(editor, item, component, edit)
    except manifold.ManifoldError:
        raise ValueError("Mesh operation failed. Verify the input solids and dimensions.") from None
    target = _writable(editor, component, part)
    target.remove(target.find(_tag("mesh")))
    target.append(pieces[0])
    _refresh_stats(part, pieces[0])
    created = []
    for number, mesh in enumerate(pieces[1:], 2):
        _, new_part = _add_part(editor, item, component, part, mesh)
        set_field(new_part, "name", f"{_value(part, 'name') or 'Part'} {number}")
        _refresh_stats(new_part, mesh)
        created.append(int(new_part.get("id")))
    result = {
        "part_id": int(part.get("id")),
        "created_parts": created,
        "faces": [len(piece.find(_tag("triangles"))) for piece in pieces],
    }
    if isinstance(edit, actions.Split) and edit.into == "objects":
        result.update(editor.separate(edit.instance, created))
    return result
