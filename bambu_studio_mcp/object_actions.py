"""Typed actions shared by the batch editor, the MCP tool schema and the CLI."""

from typing import Annotated, Literal, NotRequired, TypedDict

from pydantic import BaseModel, ConfigDict, Field

Index = Annotated[int, Field(ge=0)]
PartId = Annotated[int, Field(ge=1)]
Vector = Annotated[list[float], Field(min_length=3, max_length=3)]
Role = Literal[
    "normal_part", "negative_part", "modifier_part", "support_blocker", "support_enforcer"
]
Color = Annotated[str, Field(pattern="^#[0-9A-Fa-f]{6}$")]
Name = Annotated[str, Field(min_length=1, max_length=128)]


class Action(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class Palette(Action):
    """Recolor one project slot. With one unmixed filament, optionally add up to three copies in other colors."""

    op: Literal["palette"]
    slot: PartId
    color: Color
    add_colors: Annotated[list[Color], Field(max_length=3)] = Field(default_factory=list)


class Tower(Action):
    """Move a plate's prime tower anchor in plate-local millimetres. Verify the tower footprint after slicing."""

    op: Literal["tower"]
    plate: PartId
    x: float
    y: float


class Target(Action):
    instance: Index
    part_id: PartId | None = None


class Update(Target):
    """Set name, filament, role, printable or overrides. Object filament resets solid parts to inherit (0), preserving face paint. Null resets an override."""

    op: Literal["set"]
    name: Name | None = None
    filament: Index | None = None
    role: Role | None = None
    printable: bool | None = None
    settings: dict[str, float | str | bool | None] | None = None


class Transform(Target):
    """World origin or relative XYZ offset in mm, relative XYZ degrees, local scale, mirror and bed placement."""

    op: Literal["transform"]
    position: Vector | None = None
    offset: Vector | None = None
    rotation: Vector | None = None
    scale: Vector | None = None
    mirror: Literal["x", "y", "z"] | None = None
    drop_to_bed: bool = False


class Align(Target):
    """Align the world bounding box to XYZ coordinates in mm, leaving null axes alone."""

    op: Literal["align"]
    anchor: Literal["min", "center", "max"]
    xyz: Annotated[list[float | None], Field(min_length=3, max_length=3)]


class Duplicate(Target):
    """Copy a whole object or a part with a world XYZ offset in mm."""

    op: Literal["duplicate"]
    offset: Vector


class Delete(Target):
    op: Literal["delete"]


class Separate(Action):
    """Move existing solid parts into independent objects at their current positions."""

    op: Literal["separate"]
    instance: Index
    part_ids: list[PartId] | None = None


class Merge(Action):
    """Group objects on one plate as parts of the first, preserving their world positions."""

    op: Literal["merge"]
    instances: Annotated[list[Index], Field(min_length=2, max_length=64)]


class Part(Action):
    instance: Index
    part_id: PartId


class Paint(Part):
    """Paint whole triangles by world centroid box, outward normal, or zero-based face IDs. Filters intersect. Value 0 erases."""

    op: Literal["paint"]
    channel: Literal["color", "supports", "seam", "fuzzy_skin"]
    value: Index
    box: Annotated[list[Vector], Field(min_length=2, max_length=2)] | None = None
    normal: Vector | None = None
    angle: float = Field(default=5, ge=0, le=180)
    faces: Annotated[list[Index], Field(min_length=1, max_length=4096)] | None = None


class Split(Part):
    """Split disconnected shells into parts, or cut both halves at a world plane given by unit normal and signed distance in mm."""

    op: Literal["split"]
    normal: Vector | None = None
    distance: float | None = None
    into: Literal["parts", "objects"] = "parts"


class Boolean(Part):
    """Replace the target with the result and consume the other part of the same object."""

    op: Literal["union", "subtract", "intersect"]
    other_part_id: PartId


class Simplify(Part):
    op: Literal["simplify"]
    tolerance_mm: float = Field(gt=0, le=10)


class Shape(Action):
    """Create a centred primitive part in world coordinates. Size is the full XYZ extent in mm."""

    op: Literal["shape"]
    instance: Index
    shape: Literal["box", "cylinder", "sphere", "cone"]
    size: Vector
    center: Vector
    role: Role = "normal_part"
    filament: Index = 0


class ImportPart(Action):
    """Attach a binary STL from the same folder as a solid, cutter, modifier or support at its world origin."""

    op: Literal["import_part"]
    instance: Index
    stl: str
    position: Vector
    role: Role = "normal_part"
    filament: Index = 0


Edit = Annotated[
    Palette
    | Tower
    | ImportPart
    | Update
    | Transform
    | Align
    | Duplicate
    | Delete
    | Separate
    | Merge
    | Paint
    | Split
    | Boolean
    | Simplify
    | Shape,
    Field(discriminator="op"),
]
Batch = Annotated[list[Edit], Field(min_length=1, max_length=64)]


class ObjectReport(TypedDict):
    source: str
    revision: str
    palette: list[dict]
    total: int
    next_offset: int | None
    instances: NotRequired[list[dict]]
    parts: NotRequired[list[dict]]
    towers: NotRequired[list[dict]]
    mesh_edit_limit: NotRequired[dict]


class EditReport(TypedDict):
    preview: bool
    instances: int
    results: list[dict]
    output: NotRequired[str]
    revision: NotRequired[str]
    requires_slice: NotRequired[bool]
    removed_instances: NotRequired[list[int]]
    next_action: NotRequired[str]
