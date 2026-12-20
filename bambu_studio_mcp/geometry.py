"""Inspect and edit geometry in a saved Bambu Studio 3MF archive."""

import json
import msvcrt
import ntpath
import os
import re
import shutil
import struct
import xml.etree.ElementTree as ET
import zipfile
import zlib
from contextlib import contextmanager
from math import cos, isfinite, radians, sin, sqrt
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

from .project import (
    _archive_members,
    _check_archive_directory,
    _close_handle,
    _open_checked_handle,
    _open_project,
    _read_metadata,
)

CORE = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
PRODUCTION = "http://schemas.microsoft.com/3dmanufacturing/production/2015/06"
BAMBU = "http://schemas.bambulab.com/package/2021"
RELATIONSHIPS = "http://schemas.openxmlformats.org/package/2006/relationships"
MODEL = "3D/3dmodel.model"
MODEL_SETTINGS = "Metadata/model_settings.config"
PROJECT_SETTINGS = "Metadata/project_settings.config"
MODEL_RELATIONS = "3D/_rels/3dmodel.model.rels"
IDENTITY = (1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0)
MAX_TRIANGLES = 300_000
MAX_COMPONENTS = 4096
MAX_MODEL_BYTES = 48 * 1024 * 1024
EXTERNAL_MODEL = re.compile(r"3D/Objects/[A-Za-z0-9_-]+\.model", re.IGNORECASE)
MAX_EXPANDED_BYTES = 768 * 1024 * 1024
STALE_FILE = re.compile(
    r"Metadata/(?:slice_info\.config|filament_sequence\.json|plate_\d+\.json|[^/]+\.gcode(?:\.md5)?|"
    r"(?:plate(?:_no_light)?|top|pick)_\d+(?:_small)?\.png)$",
    re.IGNORECASE,
)
STL_FACET = struct.Struct("<12fH")
ET.register_namespace("", CORE)
ET.register_namespace("p", PRODUCTION)


def _tag(name):
    return f"{{{CORE}}}{name}"


def _production(name):
    return f"{{{PRODUCTION}}}{name}"


def _metadata(element, key, value):
    return ET.SubElement(element, "metadata", key=key, value=str(value))


def _value(element, key):
    for child in element.findall("metadata"):
        if child.get("key") == key:
            return child.get("value")
    return None


def _number(value):
    number = float(value)
    if not isfinite(number) or abs(number) > 1_000_000:
        raise ValueError("The geometry contains an unsupported coordinate.")
    return number


def _vector(value, label):
    if (
        not isinstance(value, (tuple, list))
        or len(value) != 3
        or any(type(x) not in (int, float) for x in value)
    ):
        raise ValueError(f"{label} must contain three numbers.")
    return tuple(_number(coordinate) for coordinate in value)


def _matrix(value):
    if value is None:
        return IDENTITY
    result = tuple(_number(part) for part in value.split())
    if len(result) != 12:
        raise ValueError("A 3MF transform must have twelve values.")
    return result


def _format(values):
    return " ".join(format(value or 0, ".12g") for value in values)


def _apply(point, transform):
    return tuple(
        sum(point[row] * transform[row * 3 + col] for row in range(3)) + transform[9 + col]
        for col in range(3)
    )


def _compose(first, second):
    linear = tuple(
        sum(first[row * 3 + axis] * second[axis * 3 + col] for axis in range(3))
        for row in range(3)
        for col in range(3)
    )
    return linear + _apply(first[9:], second)


def _rotation(angles):
    x, y, z = (radians(value) for value in angles)
    around_x = (1, 0, 0, 0, cos(x), sin(x), 0, -sin(x), cos(x), 0, 0, 0)
    around_y = (cos(y), 0, -sin(y), 0, 1, 0, sin(y), 0, cos(y), 0, 0, 0)
    around_z = (cos(z), sin(z), 0, -sin(z), cos(z), 0, 0, 0, 1, 0, 0, 0)
    return _compose(_compose(around_x, around_y), around_z)


def _bounds(triangles):
    low = [float("inf")] * 3
    high = [float("-inf")] * 3
    for triangle in triangles:
        for vertex in triangle:
            for axis, coordinate in enumerate(vertex):
                low[axis] = min(low[axis], _number(coordinate))
                high[axis] = max(high[axis], coordinate)
    if not isfinite(low[0]):
        raise ValueError("This instance has no triangles.")
    return low, high


def _xml(payload):
    document = payload.decode("utf-8-sig")
    if "<!DOCTYPE" in document or "<!ENTITY" in document:
        raise ValueError("The archive contains an XML document type declaration.")
    return ET.fromstring(document)


def _serialize(element):
    relationship_namespace = f"{{{RELATIONSHIPS}}}"
    if element.tag == relationship_namespace + "Relationships":
        # Studio reads OPC relationship tags with the default XML namespace.
        relationships = ET.Element("Relationships", xmlns=RELATIONSHIPS)
        for relationship in element:
            if relationship.tag != relationship_namespace + "Relationship":
                raise ValueError("The archive has an unsupported package relationship.")
            ET.SubElement(relationships, "Relationship", relationship.attrib)
        element = relationships
    payload = ET.tostring(element, encoding="utf-8", xml_declaration=True)
    if element.tag == _tag("model"):
        namespaces = f' xmlns:BambuStudio="{BAMBU}"'
        if b"xmlns:p=" not in payload:
            namespaces += f' xmlns:p="{PRODUCTION}"'
        payload = payload.replace(b"<model ", b"<model" + namespaces.encode() + b" ", 1)
    return payload


def _filename(name, suffix):
    if (
        not isinstance(name, str)
        or not len(suffix) < len(name) <= 255
        or not name.casefold().endswith(suffix)
        or ntpath.isreserved(name)
        or "/" in name
        or "\\" in name
    ):
        raise ValueError(f"Provide a single {suffix} filename.")
    return name


@contextmanager
def _new_file(root, name, suffix):
    path = root / _filename(name, suffix)
    if os.path.lexists(path):
        raise ValueError("The output filename already exists.")
    with NamedTemporaryFile(dir=root, suffix=".tmp", delete=False) as handle:
        temporary = Path(handle.name)
        try:
            yield handle
            handle.flush()
            os.fsync(handle.fileno())
            handle.close()
            temporary.rename(path)  # Windows rename fails if the destination now exists.
        except FileExistsError:
            raise ValueError("The output filename already exists.") from None
        finally:
            handle.close()
            temporary.unlink(missing_ok=True)


class GeometryProject:
    def __init__(self, archive):
        self.archive = archive
        self.members = _archive_members(archive)
        total_bytes = sum(entry.file_size for entry in self.members.values())
        streamed = sum(
            entry.file_size
            for entry in self.members.values()
            if EXTERNAL_MODEL.fullmatch(entry.filename)
        )
        if total_bytes > MAX_EXPANDED_BYTES or total_bytes - streamed > 256 * 1024 * 1024:
            raise ValueError("The expanded 3MF exceeds the supported size.")
        self.mesh_bounds = {}
        self.models = {}
        self.model = self.load_model(MODEL)
        self.build = self.model.find(_tag("build"))
        if self.build is None or any(item.tag != _tag("item") for item in self.build):
            raise ValueError("The project has an unsupported build layout.")
        self.config = _xml(self.read(MODEL_SETTINGS, 4 * 1024 * 1024))
        if self.config.tag != "config":
            raise ValueError("The project does not have supported Bambu model settings.")
        self.plates = {}
        self.plate_rows = {}
        for plate in self.config.findall("plate"):
            number = int(_value(plate, "plater_id"))
            if number <= 0 or number in self.plates:
                raise ValueError("The project has an unsupported plate layout.")
            self.plates[number] = plate
            for row in plate.findall("model_instance"):
                key = (_value(row, "object_id"), int(_value(row, "instance_id")))
                if key in self.plate_rows:
                    raise ValueError("A build item appears on more than one plate.")
                self.plate_rows[key] = (number, row)
        self.instances = []
        if len(self.build) > 1000:
            raise ValueError("The project exceeds the supported number of instances.")
        counts = {}
        for item in self.build:
            object_id = item.get("objectid")
            number = counts.get(object_id, 0)
            key = (object_id, number)
            if key not in self.plate_rows:
                raise ValueError("A build item is missing its plate assignment.")
            self.instances.append((item, *self.plate_rows[key], number))
            counts[object_id] = number + 1
        if len(self.instances) != len(self.plate_rows) or not self.plates:
            raise ValueError("The build items and plate assignments disagree.")
        self.new_parts = {}
        self.modified_models = set()
        self.obsolete = set()
        self.saved_revision = None

    def read(self, name, limit):
        entry = self.members.get(name.casefold())
        if entry is None or entry.file_size > limit:
            raise ValueError("A required geometry archive entry is missing or too large.")
        return self.archive.read(entry)

    def load_model(self, name):
        key = name.casefold()
        if key not in self.models:
            model = _xml(self.read(name, MAX_MODEL_BYTES))
            if (
                model.tag != _tag("model")
                or model.get("unit", "millimeter") != "millimeter"
                or set(model.get("requiredextensions", "").split()) - {"p"}
            ):
                raise ValueError(
                    "Only millimeter 3MF models with supported extensions are supported."
                )
            self.models[key] = model
        return self.models[key]

    def get_instance(self, index):
        if type(index) is not int or not 0 <= index < len(self.instances):
            raise ValueError("Instance index is outside the build list.")
        return self.instances[index]

    def instance_bounds(self, item):
        from .placements import component_bounds

        return component_bounds(self, item) or _bounds(self.triangles(item))

    def editable(self):
        if self.config.findall("assemble/assemble_item"):
            raise ValueError("Projects with assembly-view transforms are unsupported for editing.")

    def active_plate(self, plate):
        if type(plate) is not int or set(self.plates) != {plate}:
            raise ValueError("This operation requires a project with one selected plate.")
        if _value(self.plates[plate], "locked") == "true":
            raise ValueError("The selected plate is locked.")
        return self.plates[plate]

    def triangles(self, item):
        component_budget = iter(range(MAX_COMPONENTS))
        for index, triangle in enumerate(
            self._object_triangles(
                MODEL,
                item.get("objectid"),
                _matrix(item.get("transform")),
                frozenset(),
                component_budget,
            )
        ):
            if index >= MAX_TRIANGLES:
                raise ValueError("This instance exceeds the triangle limit.")
            yield triangle

    def _object_triangles(self, name, object_id, transform, ancestors, component_budget):
        if next(component_budget, None) is None:
            raise ValueError("The instance exceeds the supported number of components.")
        key = (name.casefold(), object_id)
        if key in ancestors or len(ancestors) >= 16:
            raise ValueError("The project has cyclic or deeply nested components.")
        model = self.load_model(name)
        matches = [
            obj
            for obj in model.findall(f"{_tag('resources')}/{_tag('object')}")
            if obj.get("id") == object_id
        ]
        if len(matches) != 1:
            raise ValueError("A referenced model object is missing or duplicated.")
        model_object = matches[0]
        mesh = model_object.find(_tag("mesh"))
        components = model_object.find(_tag("components"))
        if mesh is not None and components is None:
            vertices = [
                tuple(_number(vertex.get(axis)) for axis in "xyz")
                for vertex in mesh.findall(f"{_tag('vertices')}/{_tag('vertex')}")
            ]
            a, b, c, d, e, f, g, h, i = transform[:9]
            reflected = a * (e * i - f * h) - b * (d * i - f * g) + c * (d * h - e * g) < 0
            for triangle in mesh.findall(f"{_tag('triangles')}/{_tag('triangle')}"):
                indices = tuple(int(triangle.get(f"v{index}")) for index in (1, 2, 3))
                if any(index < 0 or index >= len(vertices) for index in indices):
                    raise ValueError("A triangle has an invalid vertex index.")
                if reflected:
                    indices = indices[0], indices[2], indices[1]
                yield tuple(_apply(vertices[index], transform) for index in indices)
        elif components is not None and mesh is None:
            for component in components.findall(_tag("component")):
                path = component.get(_production("path"))
                if path is not None and (
                    not path.startswith("/") or not EXTERNAL_MODEL.fullmatch(path[1:])
                ):
                    raise ValueError("The project has an unsupported component path.")
                yield from self._object_triangles(
                    path[1:] if path else name,
                    component.get("objectid"),
                    _compose(_matrix(component.get("transform")), transform),
                    ancestors | {key},
                    component_budget,
                )
        else:
            raise ValueError("A model object has an unsupported shape.")

    def save(self, root, output, settings=None):
        replacements = {MODEL.casefold(): _serialize(self.model)}
        if len(replacements[MODEL.casefold()]) > MAX_MODEL_BYTES:
            raise ValueError("The updated main model exceeds 48 MiB.")
        for key in sorted(self.modified_models):
            payload = _serialize(self.models[key])
            if len(payload) > MAX_MODEL_BYTES:
                raise ValueError("Edited mesh document exceeds 48 MiB. Split this batch.")
            if key in self.members:
                replacements[key] = payload
            else:
                self.new_parts["3D/Objects/" + ntpath.basename(key)] = payload
        if settings is not None:
            replacements[PROJECT_SETTINGS.casefold()] = json.dumps(
                settings, allow_nan=False, indent=4
            ).encode()
            if len(replacements[PROJECT_SETTINGS.casefold()]) > 512 * 1024:
                raise ValueError("The updated project settings exceed the supported size.")
        for plate in self.plates.values():
            for child in plate.findall("metadata"):
                if child.get("key") in {
                    "gcode_file",
                    "thumbnail_file",
                    "thumbnail_no_light_file",
                    "top_file",
                    "pick_file",
                }:
                    child.set("value", "")
        replacements[MODEL_SETTINGS.casefold()] = _serialize(self.config)
        if len(replacements[MODEL_SETTINGS.casefold()]) > 4 * 1024 * 1024:
            raise ValueError("Too many part settings for one project.")
        for key in self.members:
            if not key.endswith(".rels"):
                continue
            relations = _xml(self.read(key, 1024 * 1024))
            for relation in list(relations):
                target = relation.get("Target", "")
                if relation.get("TargetMode") == "External" or not target.startswith("/"):
                    raise ValueError("The archive has an unsupported package relationship.")
                if STALE_FILE.fullmatch(target[1:]) or target[1:].casefold() in self.obsolete:
                    relations.remove(relation)
            if key == MODEL_RELATIONS.casefold() and self.new_parts:
                _add_relationships(relations, self.new_parts)
            replacements[key] = _serialize(relations)
        if self.new_parts and MODEL_RELATIONS.casefold() not in replacements:
            relations = ET.Element(f"{{{RELATIONSHIPS}}}Relationships")
            _add_relationships(relations, self.new_parts)
            self.new_parts[MODEL_RELATIONS] = _serialize(relations)
        with (
            _new_file(root, output, ".3mf") as handle,
            zipfile.ZipFile(handle, "w", zipfile.ZIP_DEFLATED) as destination,
        ):
            for key, entry in self.members.items():
                if STALE_FILE.fullmatch(entry.filename) or key in self.obsolete:
                    continue
                if key in replacements:
                    destination.writestr(entry.filename, replacements[key])
                elif not entry.is_dir():
                    with (
                        self.archive.open(entry) as source,
                        destination.open(entry.filename, "w") as target,
                    ):
                        shutil.copyfileobj(source, target, 64 * 1024)
            for name, payload in self.new_parts.items():
                destination.writestr(name, payload)
            # Validate the completed directory before publishing the temporary file.
            destination.close()
            _check_archive_directory(handle)
            if sum(entry.file_size for entry in destination.infolist()) > MAX_EXPANDED_BYTES:
                raise ValueError("The expanded output exceeds the supported size.")
            from .projects import project_revision

            self.saved_revision = project_revision(handle)
        return {"output": output, "requires_slice": True}


def _add_relationships(relations, parts):
    used = {relationship.get("Id") for relationship in relations}
    for index, name in enumerate(parts, 1):
        identifier = f"mcp-model-{index}"
        if identifier in used:
            identifier += f"-{uuid4().hex}"
        ET.SubElement(
            relations,
            f"{{{RELATIONSHIPS}}}Relationship",
            Id=identifier,
            Target=f"/{name}",
            Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel",
        )


@contextmanager
def _project(root, source):
    root = Path(os.path.abspath(root))
    try:
        with _open_project(root, source) as stream:
            _check_archive_directory(stream)
            with zipfile.ZipFile(stream) as archive:
                yield root, GeometryProject(archive)
    except (
        OSError,
        RuntimeError,
        TypeError,
        KeyError,
        ET.ParseError,
        UnicodeError,
        zipfile.BadZipFile,
        OverflowError,
        zlib.error,
    ):
        raise ValueError("The 3MF geometry could not be read or saved.") from None


def list_instances(root: Path, source: str, include_bounds: bool = True) -> list[dict]:
    with _project(root, source) as (_, project):
        result = []
        for index, (item, plate, _, _) in enumerate(project.instances):
            object_id = item.get("objectid")
            settings = next(
                (node for node in project.config.findall("object") if node.get("id") == object_id),
                None,
            )
            result.append(
                {
                    "instance": index,
                    "object_id": int(object_id),
                    "plate": plate,
                    "name": ntpath.basename(_value(settings, "name") or "")
                    if settings is not None
                    else None,
                    "position": list(_matrix(item.get("transform"))[9:]),
                    **({"bounds": project.instance_bounds(item)} if include_bounds else {}),
                }
            )
        return result


def _transform(item, position, rotation, scale):
    if position is None and rotation is None and scale is None:
        raise ValueError("Specify a position, rotation or scale.")
    current = _matrix(item.get("transform"))
    position = current[9:] if position is None else _vector(position, "Position")
    orientation = current[:9] + (0, 0, 0)
    if scale is not None:
        x, y, z = _vector(scale, "Scale")
        if not all(0.001 <= axis <= 100 for axis in (x, y, z)):
            raise ValueError("Scale factors must be between 0.001 and 100.")
        orientation = _compose((x, 0, 0, 0, y, 0, 0, 0, z, 0, 0, 0), orientation)
    if rotation is not None:
        orientation = _compose(orientation, _rotation(_vector(rotation, "Rotation")))
    item.set("transform", _format(orientation[:9] + position))
    _matrix(item.get("transform"))


def transform_instance(root, source, output, instance, position=None, rotation=None, scale=None):
    """Set absolute translation and optionally apply relative local scale and XYZ rotation."""
    with _project(root, source) as (directory, project):
        project.editable()
        item, plate, _, _ = project.get_instance(instance)
        if _value(project.plates[plate], "locked") == "true":
            raise ValueError("The selected plate is locked.")
        _transform(item, position, rotation, scale)
        project.instance_bounds(item)
        return project.save(directory, output)


def remove_instance(root, source, output, instance):
    with _project(root, source) as (directory, project):
        project.editable()
        item, plate, row, number = project.get_instance(instance)
        if _value(project.plates[plate], "locked") == "true":
            raise ValueError("The selected plate is locked.")
        object_id = item.get("objectid")
        project.build.remove(item)
        project.plates[plate].remove(row)
        for other, _, related, old_number in project.instances:
            if other.get("objectid") == object_id and old_number > number:
                for field in related.findall("metadata"):
                    if field.get("key") == "instance_id":
                        field.set("value", str(old_number - 1))
        return project.save(directory, output)


def _read_stl(root, filename):
    handle = _open_checked_handle(root / _filename(filename, ".stl"), directory=False)
    try:
        descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        _close_handle(handle)
        raise
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(descriptor)
        header = stream.read(84)
        if info.st_nlink != 1 or len(header) != 84:
            raise ValueError("The STL is missing a binary header or has multiple file links.")
        count = struct.unpack_from("<I", header, 80)[0]
        if not 0 < count <= MAX_TRIANGLES or info.st_size != 84 + count * STL_FACET.size:
            raise ValueError("Provide a supported binary STL with at most 300,000 triangles.")
        vertices = {}
        triangles = []
        for values in STL_FACET.iter_unpack(stream.read()):
            points = [
                tuple(_number(value) for value in values[start : start + 3]) for start in (3, 6, 9)
            ]
            triangles.append(tuple(vertices.setdefault(point, len(vertices)) for point in points))
    return vertices, triangles


def add_stl(root, source, output, stl, plate=1, position=None):
    with _project(root, source) as (directory, project):
        project.editable()
        plate_node = project.active_plate(plate)
        vertices, triangles = _read_stl(directory, stl)
        if position is None:
            (left, bottom, right, top), occupied = _bed(project)
            if len(project.instances) > 60:
                raise ValueError(
                    "Automatic placement supports at most 60 instances. Supply an explicit position."
                )
            for item, _, _, _ in project.instances:
                low, high = project.instance_bounds(item)
                occupied.append((low[0], low[1], high[0], high[1]))
            minimum = tuple(min(point[axis] for point in vertices) for axis in range(3))
            width = max(point[0] for point in vertices) - minimum[0]
            height = max(point[1] for point in vertices) - minimum[1]
            x, y = _next_position(left, bottom, right, top, occupied, width, height, 5)
            position = (x - minimum[0], y - minimum[1], -minimum[2])
        else:
            position = _vector(position, "Position")
        _insert_mesh(project, plate_node, stl, vertices, triangles, position)
        return project.save(directory, output)


def _insert_mesh(project, plate, name, vertices, triangles, position):
    resources = project.model.find(_tag("resources"))
    if resources is None:
        raise ValueError("The main 3MF model has no resources.")
    ids = {int(node.get("id")) for node in resources if node.get("id") is not None}
    for entry in project.members.values():
        if EXTERNAL_MODEL.fullmatch(entry.filename):
            if entry.file_size > MAX_MODEL_BYTES:
                from .placements import mesh_boxes

                ids.update(int(identifier) for identifier in mesh_boxes(project, entry.filename))
                continue
            model = project.load_model(entry.filename)
            ids.update(
                int(node.get("id"))
                for node in model.findall(f"{_tag('resources')}/{_tag('object')}")
            )
    mesh_id = max(ids, default=0) + 1
    object_id = mesh_id + 1
    part_name = f"3D/Objects/object_{mesh_id}.model"
    if part_name.casefold() in project.members:
        part_name = f"3D/Objects/object_{uuid4().hex}.model"
    model = ET.Element(_tag("model"), unit="millimeter", requiredextensions="p")
    ET.SubElement(model, _tag("metadata"), name="BambuStudio:3mfVersion").text = "1"
    part = ET.SubElement(
        ET.SubElement(model, _tag("resources")), _tag("object"), id=str(mesh_id), type="model"
    )
    part.set(_production("UUID"), str(uuid4()))
    mesh = ET.SubElement(part, _tag("mesh"))
    points = ET.SubElement(mesh, _tag("vertices"))
    for point in vertices:
        ET.SubElement(points, _tag("vertex"), dict(zip("xyz", _format(point).split())))
    faces = ET.SubElement(mesh, _tag("triangles"))
    for triangle in triangles:
        ET.SubElement(faces, _tag("triangle"), dict(zip(("v1", "v2", "v3"), map(str, triangle))))
    ET.SubElement(model, _tag("build"))
    project.new_parts[part_name] = _serialize(model)
    composite = ET.SubElement(resources, _tag("object"), id=str(object_id), type="model")
    composite.set(_production("UUID"), str(uuid4()))
    component = ET.SubElement(
        ET.SubElement(composite, _tag("components")), _tag("component"), objectid=str(mesh_id)
    )
    component.set(_production("path"), f"/{part_name}")
    component.set(_production("UUID"), str(uuid4()))
    item = ET.SubElement(project.build, _tag("item"), objectid=str(object_id), printable="1")
    item.set(_production("UUID"), str(uuid4()))
    item.set("transform", _format(IDENTITY[:9] + position))
    config = ET.Element("object", id=str(object_id))
    project.config.insert(0, config)
    _metadata(config, "name", name)
    _metadata(config, "extruder", "1")
    ET.SubElement(config, "metadata", face_count=str(len(triangles)))
    volume = ET.SubElement(
        config, "part", id=str(mesh_id), subtype="normal_part", uuid=str(uuid4())
    )
    _metadata(volume, "name", name)
    _metadata(volume, "matrix", "1 0 0 0 0 1 0 0 0 0 1 0 0 0 0 1")
    ET.SubElement(
        volume,
        "mesh_stat",
        face_count=str(len(triangles)),
        edges_fixed="0",
        degenerate_facets="0",
        facets_removed="0",
        facets_reversed="0",
        backwards_edges="0",
    )
    row = ET.SubElement(plate, "model_instance")
    _metadata(row, "object_id", object_id)
    _metadata(row, "instance_id", 0)
    identifiers = [
        int(_value(other, "identify_id") or 0) for _, other in project.plate_rows.values()
    ]
    _metadata(row, "identify_id", max(identifiers, default=0) + 1)


def _bed(project):
    entry = project.members.get(PROJECT_SETTINGS.casefold())
    if entry is None:
        raise ValueError("The saved project does not specify the plate dimensions.")
    settings = json.loads(_read_metadata(project.archive, entry))
    zones = []
    for key in ("bed_exclude_area", "wrapping_exclude_area", "head_wrap_detect_zone"):
        points = settings.get(key)
        if points and points != ["0x0"]:
            zones.append(_rectangle(points))
    return _rectangle(settings["printable_area"]), zones


def _rectangle(coordinates):
    if not isinstance(coordinates, list) or not all(
        isinstance(point, str) for point in coordinates
    ):
        raise ValueError("Only rectangular plates and exclusion zones are supported.")
    points = [tuple(_number(part) for part in point.split("x")) for point in coordinates]
    if len(points) != 4 or any(len(point) != 2 for point in points):
        raise ValueError("Only rectangular plates and exclusion zones are supported.")
    left, right = min(point[0] for point in points), max(point[0] for point in points)
    bottom, top = min(point[1] for point in points), max(point[1] for point in points)
    if (
        left == right
        or bottom == top
        or set(points) != {(left, bottom), (right, bottom), (right, top), (left, top)}
    ):
        raise ValueError("Only rectangular plates and exclusion zones are supported.")
    return left, bottom, right, top


def arrange_plate(root, source, output, plate=1, spacing=5.0):
    if type(spacing) not in (int, float) or not 0 <= spacing <= 100:
        raise ValueError("Spacing must be between 0 and 100 mm.")
    with _project(root, source) as (directory, project):
        project.editable()
        project.active_plate(plate)
        if len(project.instances) > 60:
            raise ValueError("Automatic placement supports at most 60 instances.")
        (left, bottom, right, top), occupied = _bed(project)
        for item, _, _, _ in project.instances:
            low, high = project.instance_bounds(item)
            width, height = high[0] - low[0], high[1] - low[1]
            x, y = _next_position(left, bottom, right, top, occupied, width, height, spacing)
            current = _matrix(item.get("transform"))
            item.set(
                "transform",
                _format(
                    current[:9] + (current[9] + x - low[0], current[10] + y - low[1], current[11])
                ),
            )
            occupied.append((x, y, x + width, y + height))
        return project.save(directory, output)


def _next_position(left, bottom, right, top, occupied, width, height, spacing):
    # Bounding boxes can be packed flush against a bed edge or another occupied rectangle.
    candidates_x = {left + spacing, *(box[2] + spacing for box in occupied if box[2] >= left)}
    candidates_y = {bottom + spacing, *(box[3] + spacing for box in occupied if box[3] >= bottom)}
    for y in sorted(candidates_y):
        if y + height + spacing > top:
            continue
        for x in sorted(candidates_x):
            if x + width + spacing > right:
                continue
            if all(
                x + width + spacing <= x1
                or x >= x2 + spacing
                or y + height + spacing <= y1
                or y >= y2 + spacing
                for x1, y1, x2, y2 in occupied
            ):
                return x, y
    raise ValueError("The instances do not fit on the selected plate with this spacing.")


def _normal(triangle):
    origin, first, second = triangle
    x, y, z = (first[axis] - origin[axis] for axis in range(3))
    a, b, c = (second[axis] - origin[axis] for axis in range(3))
    cross = (y * c - z * b, z * a - x * c, x * b - y * a)
    length = sqrt(sum(axis * axis for axis in cross))
    return tuple(axis / length for axis in cross) if length else (0, 0, 0)


def export_stl(root, source, output, instance):
    with _project(root, source) as (directory, project):
        item, _, _, _ = project.get_instance(instance)
        with _new_file(directory, output, ".stl") as stream:
            stream.write(b"Bambu Studio MCP".ljust(84, b"\0"))
            count = 0
            for triangle in project.triangles(item):
                points = tuple(_number(coordinate) for vertex in triangle for coordinate in vertex)
                stream.write(STL_FACET.pack(*_normal(triangle), *points, 0))
                count += 1
            if not count:
                raise ValueError("This instance has no triangles.")
            stream.seek(80)
            stream.write(struct.pack("<I", count))
        return {"output": output, "triangles": count}


def horizontal_overhangs(root, source, instance):
    """Report horizontal, downward-facing mesh areas above the bed by elevation."""
    levels = {}
    with _project(root, source) as (_, project):
        item, plate, _, _ = project.get_instance(instance)
        for triangle in project.triangles(item):
            first, second, third = triangle
            height = round(first[2], 4)
            if height <= 0 or any(round(point[2], 4) != height for point in triangle):
                continue
            cross_z = (second[0] - first[0]) * (third[1] - first[1]) - (second[1] - first[1]) * (
                third[0] - first[0]
            )
            if cross_z >= 0:
                continue
            if height not in levels:
                levels[height] = {
                    "height_mm": height,
                    "area_mm2": 0.0,
                    "bounds_mm": _bounds([triangle]),
                }
            level = levels[height]
            level["area_mm2"] -= cross_z / 2
            level["bounds_mm"] = _bounds([level["bounds_mm"], triangle])
    largest = sorted(levels.values(), key=lambda level: level["area_mm2"], reverse=True)
    return {
        "instance": instance,
        "plate": plate,
        "levels": largest[:20],
        "total_levels": len(largest),
    }
