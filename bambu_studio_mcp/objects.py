"""Revision-checked, ordered object edits in one local 3MF transaction."""

import json
import ntpath
from copy import deepcopy
from uuid import uuid4

from . import object_actions as actions
from .geometry import (
    EXTERNAL_MODEL,
    IDENTITY,
    MAX_COMPONENTS,
    MAX_MODEL_BYTES,
    MAX_TRIANGLES,
    PROJECT_SETTINGS,
    _compose,
    _format,
    _matrix,
    _production,
    _project,
    _rectangle,
    _tag,
    _transform,
    _value,
    _vector,
    _xml,
)
from .object_settings import local_settings, palette, recolor, set_field, update_properties
from .placements import _components, _local_position, _world_bounds
from .projects import project_revision


def _settings(project):
    settings = json.loads(project.read(PROJECT_SETTINGS, 512 * 1024))
    if not isinstance(settings, dict):
        raise ValueError("Invalid project settings.")
    palette(settings)
    return settings


def _config(project, item):
    matches = [
        node for node in project.config.findall("object") if node.get("id") == item.get("objectid")
    ]
    if len(matches) != 1:
        raise ValueError("Expected one matching Bambu object configuration.")
    return matches[0]


def _part(project, item, part_id):
    parts = [
        entry for entry in _components(project, item) if int(entry[0].get("objectid")) == part_id
    ]
    if len(parts) != 1 or parts[0][1] is None:
        raise ValueError(f"Expected one configured part {part_id}. Check inspect_objects.")
    return parts[0]


def _properties(node, transform):
    result = {
        "name": ntpath.basename(_value(node, "name") or "")[:128],
        "origin": [round(value, 6) for value in transform[9:]],
        "filament": int(_value(node, "extruder") or 0),
    }
    if overrides := local_settings(node):
        result["settings"] = overrides
    return result


def inspect_objects(
    root, source, instance=None, offset=0, limit=30, bounds=False, analyze_mesh=False
):
    if offset < 0 or not 1 <= limit <= 100:
        raise ValueError("Use a nonnegative offset and a limit of 1 to 100.")
    if analyze_mesh and instance is None:
        raise ValueError("Choose an instance to analyze individual meshes.")
    with _project(root, source) as (_, project):
        settings = _settings(project)
        rows = []
        limited_parts = []
        if instance is None:
            total = len(project.instances)
            for index in range(offset, min(total, offset + limit)):
                item, plate, _, _ = project.instances[index]
                config = _config(project, item)
                row = {
                    "instance": index,
                    "object_id": int(item.get("objectid")),
                    "plate": plate,
                    "locked": _value(project.plates[plate], "locked") == "true",
                    "printable": item.get("printable", "1") not in {"0", "false"},
                    "part_count": len(config.findall("part")),
                    **_properties(config, _matrix(item.get("transform"))),
                }
                if bounds:
                    row["bounds"] = project.instance_bounds(item)
                rows.append(row)
        else:
            item, _, _, _ = project.get_instance(instance)
            config = _config(project, item)
            parent = _matrix(item.get("transform"))
            components = _components(project, item)
            total = len(components)
            for component, part, path in components[offset : offset + limit]:
                if part is None:
                    raise ValueError("Part metadata is missing. Save a Bambu project first.")
                world = _compose(_matrix(component.get("transform")), parent)
                row = {
                    "instance": instance,
                    "part_id": int(part.get("id")),
                    "role": part.get("subtype", "normal_part"),
                    **_properties(part, world),
                }
                if row["role"] in {"normal_part", "modifier_part"}:
                    row["effective_filament"] = row["filament"] or int(
                        _value(config, "extruder") or 1
                    )
                stats = part.find("mesh_stat")
                if stats is not None:
                    row["faces"] = int(stats.get("face_count", "0"))
                if (
                    project.members[path.casefold()].file_size > MAX_MODEL_BYTES
                    or row.get("faces", 0) > MAX_TRIANGLES
                ):
                    limited_parts.append(row["part_id"])
                elif analyze_mesh:
                    from .meshes import mesh_summary

                    row["mesh"] = mesh_summary(project, component)
                if bounds:
                    row["bounds"] = _world_bounds(project, path, component, parent)
                rows.append(row)
        report = {
            "source": source,
            "revision": project_revision(project.archive.fp),
            "palette": palette(settings),
            "total": total,
            "next_offset": offset + limit if offset + limit < total else None,
            "instances" if instance is None else "parts": rows,
        }
        if limited_parts:
            report["mesh_edit_limit"] = {
                "part_ids": limited_parts,
                "reason": "Use object or part edits. Mesh exceeds 48 MiB or 300,000 triangles.",
            }
        if instance is None and settings.get("enable_prime_tower") == "1":
            report["towers"] = [
                {"plate": i, "anchor": [float(x), float(y)]}
                for i, (x, y) in enumerate(
                    zip(settings.get("wipe_tower_x", []), settings.get("wipe_tower_y", [])), 1
                )
                if i in {row["plate"] for row in rows}
            ]
        return report


def _inverse(transform):
    origin = _local_position([0, 0, 0], transform)
    axes = [_local_position([int(i == j) for j in range(3)], transform) for i in range(3)]
    return tuple(axis[j] - origin[j] for axis in axes for j in range(3)) + origin


def _move(node, parent, edit):
    current = _matrix(node.get("transform"))
    if edit.position is not None and edit.offset is not None:
        raise ValueError("Choose position or offset.")
    position = edit.position
    if edit.offset is not None:
        world = _compose(current, parent)
        position = [a + b for a, b in zip(world[9:], _vector(edit.offset, "Offset"))]
    if position is not None:
        position = _local_position(position, parent)
    if edit.mirror:
        axis = "xyz".index(edit.mirror)
        reflection = list(current)
        reflection[axis * 3 : axis * 3 + 3] = [-value for value in current[axis * 3 : axis * 3 + 3]]
        node.set("transform", _format(reflection))
    if any(v is not None for v in (position, edit.rotation, edit.scale)):
        _transform(node, position, edit.rotation, edit.scale)
    elif not (edit.mirror or edit.drop_to_bed):
        raise ValueError("Specify a transform.")


def _renew_ids(element):
    for node in element.iter():
        for key in ("uuid", _production("UUID")):
            if key in node.attrib:
                node.set(key, str(uuid4()))


class Editor:
    """Instance numbers remain stable throughout the batch, including after deletion."""

    def __init__(self, project, directory):
        self.project = project
        self.directory = directory
        self.settings = _settings(project)
        self.resources = project.model.find(_tag("resources"))
        self.deleted = set()
        self.changed = set()
        self.initial_mesh_paths = self._mesh_paths()
        self.next_id = (
            max(
                [0]
                + [int(node.get("id")) for node in self.resources if node.get("id")]
                + [int(part.get("id")) for part in project.config.findall("object/part")]
            )
            + 1
        )
        self.next_identify = (
            max([0] + [int(_value(row, "identify_id") or 0) for _, _, row, _ in project.instances])
            + 1
        )
        self.structural = False

    def _mesh_paths(self):
        return {
            node.get(_production("path"))[1:].casefold()
            for node in self.project.model.iter(_tag("component"))
            if EXTERNAL_MODEL.fullmatch(node.get(_production("path"), "")[1:])
        }

    def allocate(self):
        identifier = self.next_id
        if identifier >= 2**31:
            raise ValueError("Resource ID range exhausted.")
        self.next_id += 1
        return str(identifier)

    def target(self, index):
        if index in self.deleted:
            raise ValueError(f"Instance {index} was removed earlier in this batch.")
        item, plate, _, _ = self.project.get_instance(index)
        if _value(self.project.plates[plate], "locked") == "true":
            raise ValueError("The selected plate is locked.")
        self.changed.add(index)
        return item

    def composite(self, item):
        identifier = item.get("objectid")
        objects = [
            node for node in self.resources.findall(_tag("object")) if node.get("id") == identifier
        ]
        if len(objects) != 1 or objects[0].find(_tag("components")) is None:
            raise ValueError("Expected a direct multipart Bambu object.")
        return objects[0]

    def unique(self, item):
        identifier = item.get("objectid")
        if sum(other.get("objectid") == identifier for other in self.project.build) != 1 or any(
            node.get("objectid") == identifier and not node.get(_production("path"))
            for node in self.project.model.iter(_tag("component"))
        ):
            raise ValueError("This object is shared. Duplicate it before editing individual parts.")

    def structure(self):
        if self.structural:
            return
        if any(
            "volume_id" in node.attrib
            for node in self.project.config.findall("assemble/assemble_item")
        ):
            raise ValueError("Remove per-part assembly transforms before restructuring.")
        cut = "metadata/cut_information.xml"
        if cut in self.project.members:
            document = _xml(self.project.read(cut, 4 * 1024 * 1024))
            if any(
                node.get("id", "0") != "0" or node.get("connectors_cnt", "0") != "0"
                for node in document.iter("cut_id")
            ):
                raise ValueError("Remove existing cut connectors before restructuring.")
            self.project.obsolete.add(cut)
        if any(
            name in self.project.members
            for name in ("metadata/layer_heights_profile.txt", "metadata/layer_config_ranges.xml")
        ):
            raise ValueError("Restructuring would invalidate variable layer profiles.")
        self.structural = True

    def duplicate_object(self, index):
        self.structure()
        item, plate, row, _ = self.project.get_instance(index)
        if len(self.project.instances) >= 1000:
            raise ValueError("Too many instances.")
        identifier = self.allocate()
        composite = deepcopy(self.composite(item))
        config = deepcopy(_config(self.project, item))
        copy_item = deepcopy(item)
        for node in (composite, config, copy_item):
            _renew_ids(node)
        composite.set("id", identifier)
        config.set("id", identifier)
        copy_item.set("objectid", identifier)
        self.resources.append(composite)
        self.project.build.append(copy_item)
        self.project.config.insert(0, config)
        assembly = self.project.config.find("assemble")
        if assembly is not None:
            for entry in assembly.findall("assemble_item"):
                if (
                    entry.get("object_id") == item.get("objectid")
                    and int(entry.get("instance_id", "0")) == self.project.instances[index][3]
                ):
                    clone = deepcopy(entry)
                    clone.set("object_id", identifier)
                    clone.set("instance_id", "0")
                    assembly.append(clone)
        copy_row = deepcopy(row)
        set_field(copy_row, "object_id", identifier)
        set_field(copy_row, "instance_id", 0)
        set_field(copy_row, "identify_id", self.next_identify)
        self.next_identify += 1
        self.project.plates[plate].append(copy_row)
        created = len(self.project.instances)
        self.project.instances.append((copy_item, plate, copy_row, 0))
        self.changed.add(created)
        return created

    def delete_object(self, index):
        self.structure()
        item, plate, row, _ = self.project.get_instance(index)
        self.unique(item)
        self.project.build.remove(item)
        self.project.plates[plate].remove(row)
        self.project.config.remove(_config(self.project, item))
        self.resources.remove(self.composite(item))
        assembly = self.project.config.find("assemble")
        if assembly is not None:
            for entry in assembly.findall("assemble_item"):
                if entry.get("object_id") == item.get("objectid"):
                    assembly.remove(entry)
        self.deleted.add(index)

    def remove_part(self, item, identifier):
        self.structure()
        component, part, _ = _part(self.project, item, identifier)
        self.composite(item).find(_tag("components")).remove(component)
        _config(self.project, item).remove(part)

    def separate(self, index, identifiers):
        item = self.target(index)
        entries = _components(self.project, item)
        ids = [int(node.get("objectid")) for node, _, _ in entries]
        if any(
            part is None or part.get("subtype", "normal_part") != "normal_part"
            for _, part, _ in entries
        ):
            raise ValueError(
                "Separate requires solid parts only. Keep cutters and modifiers attached."
            )
        selected = ids[1:] if identifiers is None else identifiers
        if (
            not selected
            or len(set(selected)) != len(selected)
            or not set(selected) < set(ids)
            or len(selected) > 64
        ):
            raise ValueError("Select 1–64 unique parts and leave a solid on the original object.")
        created = []
        for identifier in selected:
            new_index = self.duplicate_object(index)
            new_item = self.target(new_index)
            for node, _, _ in _components(self.project, new_item):
                other = int(node.get("objectid"))
                if other != identifier:
                    self.remove_part(new_item, other)
            _, part, _ = _part(self.project, new_item, identifier)
            set_field(
                _config(self.project, new_item),
                "name",
                _value(part, "name") or f"Part {identifier}",
            )
            self.remove_part(item, identifier)
            created.append(new_index)
        return {"created_instances": created}

    def merge(self, indices):
        self.structure()
        if len(set(indices)) != len(indices):
            raise ValueError("Select distinct instances.")
        items = [self.target(index) for index in indices]
        if len({self.project.instances[index][1] for index in indices}) != 1:
            raise ValueError("Merge requires objects on the same plate.")
        target = items[0]
        self.unique(target)
        parent_inverse = _inverse(_matrix(target.get("transform")))
        target_config = _config(self.project, target)
        components = self.composite(target).find(_tag("components"))
        ids = {node.get("objectid") for node in components}
        for index, item in zip(indices[1:], items[1:]):
            config = _config(self.project, item)
            if local_settings(config) != local_settings(target_config) or item.get(
                "printable", "1"
            ) != target.get("printable", "1"):
                raise ValueError("Match object settings and printable flags before merging.")
            relative = _compose(_matrix(item.get("transform")), parent_inverse)
            for node, part, _ in _components(self.project, item):
                if part is None:
                    raise ValueError("Missing part configuration.")
                if node.get("objectid") in ids:
                    from .meshes import detach_mesh

                    detach_mesh(self, node, part)
                ids.add(node.get("objectid"))
                if int(_value(part, "extruder") or 0) == 0 and part.get("subtype") == "normal_part":
                    set_field(part, "extruder", _value(config, "extruder") or 1)
                node.set("transform", _format(_compose(_matrix(node.get("transform")), relative)))
                components.append(node)
                target_config.append(part)
            self.delete_object(index)
        return {"instance": indices[0], "parts": len(components)}

    def move_tower(self, edit):
        plate = self.project.plates.get(edit.plate)
        if plate is None or _value(plate, "locked") == "true":
            raise ValueError("Select an unlocked plate.")
        if self.settings.get("enable_prime_tower") != "1":
            raise ValueError("Enable the prime tower before moving it.")
        left, bottom, right, top = _rectangle(self.settings["printable_area"])
        width = float(self.settings["prime_tower_width"])
        if not (left <= edit.x <= right - width and bottom <= edit.y < top):
            raise ValueError("Place the tower anchor and width within the printable area.")
        for key, value in (("wipe_tower_x", edit.x), ("wipe_tower_y", edit.y)):
            positions = self.settings.get(key)
            if not isinstance(positions, list) or len(positions) < edit.plate:
                raise ValueError("Missing per-plate prime tower positions.")
            positions[edit.plate - 1] = format(value, ".12g")
        return {
            "plate": edit.plate,
            "anchor": [edit.x, edit.y],
            "width": width,
            "check_footprint": True,
        }

    def apply(self, edit):
        if isinstance(edit, actions.Tower):
            return self.move_tower(edit)
        if isinstance(edit, actions.Palette):
            return recolor(self.project, self.settings, edit)
        if isinstance(edit, actions.Merge):
            return self.merge(edit.instances)
        item = self.target(edit.instance)
        parent = _matrix(item.get("transform"))
        if isinstance(edit, actions.Align):
            if all(value is None for value in edit.xyz):
                raise ValueError("Choose at least one axis to align.")
            if edit.part_id is None:
                low, high = self.project.instance_bounds(item)
            else:
                node, _, path = _part(self.project, item, edit.part_id)
                low, high = _world_bounds(self.project, path, node, parent)
            fraction = {"min": 0, "center": 0.5, "max": 1}[edit.anchor]
            offset = [
                0 if value is None else value - (a + fraction * (b - a))
                for value, a, b in zip(edit.xyz, low, high)
            ]
            edit = actions.Transform(
                op="transform", instance=edit.instance, part_id=edit.part_id, offset=offset
            )
        if isinstance(edit, actions.Transform):
            if edit.part_id is None:
                _move(item, IDENTITY, edit)
            else:
                self.unique(item)
                if edit.drop_to_bed:
                    raise ValueError("Drop the whole object to the bed.")
                _move(_part(self.project, item, edit.part_id)[0], parent, edit)
            if edit.drop_to_bed:
                low, _ = self.project.instance_bounds(item)
                current = _matrix(item.get("transform"))
                item.set("transform", _format(current[:11] + (current[11] - low[2],)))
            target = item if edit.part_id is None else _part(self.project, item, edit.part_id)[0]
            transform = _matrix(target.get("transform"))
            if edit.part_id is not None:
                transform = _compose(transform, parent)
            return {"origin": list(transform[9:])}
        if isinstance(edit, actions.Duplicate) and edit.part_id is None:
            index = self.duplicate_object(edit.instance)
            self.apply(actions.Transform(op="transform", instance=index, offset=edit.offset))
            return {"created_instances": [index]}
        if (
            isinstance(edit, actions.Update)
            and edit.model_fields_set == {"op", "instance", "printable"}
            and edit.printable is not None
        ):
            item.set("printable", str(int(edit.printable)))
            return {"instance": edit.instance, "printable": edit.printable}
        self.unique(item)
        if isinstance(edit, actions.Update):
            node = (
                _config(self.project, item)
                if edit.part_id is None
                else _part(self.project, item, edit.part_id)[1]
            )
            update_properties(node, item, self.settings, edit)
            return {
                "instance": edit.instance,
                "changes": edit.model_dump(exclude_none=True, exclude={"instance", "op"}),
            }
        if isinstance(edit, actions.Delete):
            if edit.part_id is None:
                self.delete_object(edit.instance)
            else:
                self.remove_part(item, edit.part_id)
            return {}
        if isinstance(edit, actions.Separate):
            return self.separate(edit.instance, edit.part_ids)
        from .meshes import edit_mesh

        return edit_mesh(self, item, edit)

    def validate(self):
        if not len(self.project.build):
            raise ValueError("Keep at least one object.")
        if self.structural:
            referenced = self._mesh_paths()
            self.project.obsolete.update(self.initial_mesh_paths - referenced)
            self.project.modified_models.intersection_update(referenced)
        for index in sorted(self.changed - self.deleted):
            item = self.project.instances[index][0]
            entries = _components(self.project, item)
            if not entries or not any(
                part is not None and part.get("subtype", "normal_part") == "normal_part"
                for _, part, _ in entries
            ):
                raise ValueError(f"Instance {index} needs at least one solid part.")
            if len(entries) > MAX_COMPONENTS or len(
                {node.get("objectid") for node, _, _ in entries}
            ) != len(entries):
                raise ValueError("Too many or ambiguous parts.")
            for node, _, _ in entries:
                _matrix(node.get("transform"))
            _matrix(item.get("transform"))
            config = _config(self.project, item)
            stats = config.find("metadata[@face_count]")
            if stats is not None and self.structural:
                counts = [
                    part.find("mesh_stat")
                    for part in config.findall("part")
                    if part.get("subtype", "normal_part") == "normal_part"
                ]
                if all(count is not None for count in counts):
                    stats.set(
                        "face_count",
                        str(sum(int(count.get("face_count", "0")) for count in counts)),
                    )
                else:
                    config.remove(stats)


def edit_objects(root, source, revision, edits, output=None):
    with _project(root, source) as (directory, project):
        if project_revision(project.archive.fp) != revision:
            raise ValueError("Project changed. Run inspect_objects and retry with its revision.")
        editor = Editor(project, directory)
        results = []
        for index, edit in enumerate(edits):
            try:
                results.append({"op": edit.op, **editor.apply(edit)})
            except ValueError as error:
                raise ValueError(f"Edit {index} ({edit.op}): {error}") from None
        editor.validate()
        report = {"preview": output is None, "results": results, "instances": len(project.build)}
        if editor.deleted:
            report["removed_instances"] = sorted(editor.deleted)
            report["next_action"] = "Use inspect_objects on the output for renumbered instances."
        if output is not None:
            changed_settings = (
                editor.settings
                if any(isinstance(edit, (actions.Palette, actions.Tower)) for edit in edits)
                else None
            )
            report.update(project.save(directory, output, changed_settings))
            report["revision"] = project.saved_revision
        return report
