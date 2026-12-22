"""Deterministic, turn-local routing for FreeCAD modeling guides."""

import math
import re
import unicodedata

from .skills import SkillsRegistry


# Only named modeling guides are eligible. Never auto-run a skill handler.
_SPECIALTIES = (
    ("sketch-from-image", r"描图|图片转草图|(?:照片|图片|图像|附图).{0,12}草图|\btrace\b|image to sketch"),
    ("thread-insert", r"热熔螺母|螺纹嵌件|铜螺母|heat[- ]set|threaded? inserts?"),
    ("fastener-hole", r"螺丝孔|螺栓孔|沉头孔|沉孔|螺钉孔|counterbore|countersink|clearance holes?"),
    ("gear", r"齿轮(?!箱)|\b(?:spur )?gears?\b(?! box)"),
    ("lattice", r"蜂窝|晶格|点阵填充|网格填充|\b(?:honeycomb|lattice|infill)\b"),
    ("enclosure", r"电子外壳|电路板外壳|接线盒|机箱|带盖.{0,5}盒|enclosure|project box"),
)
ISOLATED_SKILLS = {"gear", "lattice", "isolated-modeling"}
_SOLID_STEPS = set("""
    create_primitive create_wedge pad_sketch pocket_sketch create_hole revolve_sketch
    loft_sketches sweep_sketch boolean_operation fillet_edges chamfer_edges
    shell_object linear_pattern polar_pattern mirror_feature multi_transform
    create_inner_ridge create_snap_tabs create_enclosure_lid
""".split())
_EDITS = _SOLID_STEPS | set("""
    create_body create_sketch edit_sketch create_datum_plane create_datum_line
    create_variable_set create_spreadsheet edit_variable_set edit_spreadsheet set_expression modify_property
    execute_code run_macro run_skill_script transform_object duplicate_object
    delete_object scale_object create_assembly add_assembly_joint add_part_to_assembly
""".split())


def match_guides(request, explicit=""):
    """Order construction guides. Validation and recovery are event-driven."""
    text = unicodedata.normalize("NFKC", request).casefold().strip()
    if explicit and explicit != "complex-modeling":
        return [explicit]
    guides = []
    check = None
    if not explicit:
        if not text or text.startswith(("/", "[system]", "[context summary")):
            return []
        if re.search(r"不要(?:建模|创建|执行)|(?:修复|创建|编写|生成).{0,8}(?:代码|脚本|插件)|"
                     r"\b(?:python code|script|plugin)\b|只(?:解释|讨论|写|给出?方案)|如何|怎么|什么是|"
                     r"\b(?:explain|how (?:to|do|can|would)|what is|do not|don't|just discuss)\b", text):
            return []
        if re.search(r"修复|修好|排查|\b(?:repair|fix|diagnose)\b", text) and not re.search(
                r"不要修复|无需修复|只检查", text):
            guides.append("model-repair")
        build = re.search(r"建模|建一个|做个|帮我做|制作|生成|设计|创建|画|绘制|建造|添加|打孔|钻|拉伸|修改|继续完善|"
                          r"^(?:please )?model\s|放样|扫掠|描图|转草图|建个|做一|建一|\b(?:make|build|create|design|draw|"
                          r"generate|add|trace|drill|loft|sweep|modify|edit)\b", text)
        check = re.search(r"检查|验证|校验|测量|检测|\b(?:check|verify|validate|measure|inspect)\b", text)
        if not build and guides:
            return guides
        inspect_only = re.search(r"只(?:检查|验证|测量)|不要修改|\b(?:inspect only|without editing)\b", text)
        if check and (inspect_only or not build):
            if re.search(r"模型|几何|实体|体积|尺寸|干涉|间隙|零件|草图|齿轮|手柄|"
                         r"\b(?:geometry|model|solid|volume|dimensions|clearance|part|gear)\b", text):
                return ["geometry-validation"]
            return []
        if not build:
            return []

    controller = re.search(r"(?:游戏|xbox\s*|ps[45]\s*)手柄|\b(?:gamepad|game controller|xbox controller)\b", text)
    if "手柄" in text and re.search(r"摇杆|扳机|握把|按键", text):
        controller = True
    # A component list can imply staging even without the word "complex".
    parts = re.search(r"(?:包含|包括|由|带有|with |including )(.+)", text)
    multipart = parts and len(re.split(r"[,、和及]|\band\b", parts.group(1))) >= 3
    complex_task = explicit or controller or multipart or re.search(
        r"复杂|多零件|多部件|分部件|多实体|多组件|分阶段|装配体|机器人|机械臂|齿轮箱|无人机|"
        r"\b(?:complex|multi[- ](?:part|component)|assembly|robot|gearbox|drone)\b", text)
    curved = controller or re.search(r"曲面|流线型|放样|扫掠|\b(?:curved|surface|loft|sweep|ergonomic)\b", text)
    editable = re.search(r"参数化|可编辑|特征树|已有.{0,8}实体|现有.{0,8}实体|"
                         r"\b(?:parametric|editable|partdesign|existing body)\b", text)
    specialties = [name for name, pattern in _SPECIALTIES
                   if re.search(pattern, text) and not (editable and name in ISOLATED_SKILLS)]
    if complex_task:
        guides.append("complex-modeling")
    if curved:
        guides.append("surface-modeling")
    if editable:
        guides.append("partdesign-modeling")
    if not editable and (complex_task or curved or re.search(
            r"隔离建模|独立进程|子进程|\bisolated\b", text)):
        guides.append("isolated-modeling")
    guides.extend(specialties)
    if not guides and check:
        return ["geometry-validation"]
    return guides


class SkillFlow:
    """Pass guides to the model once, keeping them out of saved tool results."""

    def __init__(self, names, registry, explicit_prompt=""):
        self.registry = registry
        self.loaded = []
        self.remaining = 7200
        self.deferred = []
        sections = []
        for i, name in enumerate(names):
            body = self._load(name, explicit_prompt if i == 0 else "")
            if body:
                sections.append(body)
        if self.deferred:
            sections.append("Use use_skill when working on the corresponding component: "
                            + ", ".join(self.deferred))
        self.prompt = "\n\n".join(sections)
        self.isolated = bool(ISOLATED_SKILLS.intersection(self.loaded + self.deferred))
        self.inspect_first = False

    @classmethod
    def for_turn(cls, messages, explicit="", prompt=""):
        if not messages or messages[-1]["role"] != "user":
            return None
        content = messages[-1]["content"]
        # Only the typed block can select skills. Ignore attached files,
        # selection metadata, screenshots and prior conversation text.
        if isinstance(content, list):
            content = content[0].get("text", "") if content else ""
        names = match_guides(content, explicit)
        if not names or (explicit and explicit not in {
                "complex-modeling", "surface-modeling", "isolated-modeling",
                "partdesign-modeling", "model-repair", "geometry-validation",
                *(name for name, _ in _SPECIALTIES)}):
            return None
        flow = cls(names, SkillsRegistry(), prompt)
        return flow if flow.loaded else None

    def _load(self, name, supplied="", *, event=False):
        if name in self.loaded:
            return ""
        if not supplied:
            skill = self.registry.get_skill(name)
            if not skill or skill.has_handler or not skill.body.strip():
                return ""
            supplied = skill.body + self.registry.render_references_manifest(skill)
            if len(supplied) > (2000 if event else self.remaining):
                if not event:
                    self.deferred.append(name)
                return ""
            if not event:
                self.remaining -= len(supplied)
        self.loaded.append(name)
        return f"[{name}]\n{supplied}"

    def blocked(self, name):
        if self.inspect_first and name in _EDITS:
            return "Inspect get_document_state before continuing after the failed step."
        return ""

    def feedback(self, name, args, success, text):
        """Run on the worker. Only the model receives additional instructions."""
        if success and name == "use_skill":
            skill = args.get("name")
            if isinstance(skill, str) and skill and skill not in self.loaded:
                self.loaded.append(skill)
        if success and name == "get_document_state":
            self.inspect_first = False
        if name not in _EDITS or re.search(r"cancelled|canceled|stopped by user|blocked by hook", text, re.I):
            return text
        if not success:
            self.inspect_first = True
            guide = self._load("model-repair", event=True)
            return text + "\nInspect get_document_state before further edits.\n" + guide
        if name in _SOLID_STEPS or (name == "execute_code" and args.get("isolated_label")):
            guide = self._load("geometry-validation", event=True)
            if guide:
                return text + "\nCheck this component before continuing.\n" + guide
        return text

    @staticmethod
    def check_result(name, args, result):
        """Read only the produced object on the GUI thread, without recomputing."""
        if not result.success or not (name in _SOLID_STEPS or
                                      (name == "execute_code" and args.get("isolated_label"))):
            return
        target = (result.data or {}).get("name")
        if not target:
            result.output += "\nNo object name returned. Inspect the result before continuing."
            return
        try:
            from ..core.active_document import resolve_active_document
            doc = resolve_active_document()
            obj = doc.getObject(target)
            shape = obj.Shape
            if "Invalid" in obj.State or shape.isNull() or not shape.isValid():
                raise ValueError("invalid shape or feature")
            box = shape.BoundBox
            volume = shape.Volume
            solids = len(shape.Solids)
            if not solids or not math.isfinite(volume) or volume <= 0:
                raise ValueError("expected a positive-volume solid")
            result.output += (f"\nChecked {target}: {solids} solid(s), volume {volume:.4g} mm³, "
                              f"bounds {box.XLength:.4g} × {box.YLength:.4g} × {box.ZLength:.4g} mm.")
        except Exception as exc:
            result.success = False
            result.error = (f"Step already applied. Geometry check failed for {target}: {exc}. "
                            "Inspect the document. Do not duplicate the feature.")
