from datetime import datetime

from flask import Blueprint, request, jsonify, send_file, Response, stream_with_context, current_app
import json
import re

from extensions import db
from models.format import LessonPlanFormat
from models.lesson_plan import LessonPlan, PlanRating
from models.course_guide import CourseGuide, type_label
from models.supplementary_source import SupplementarySource
from models.section import Section, SectionMembership
from routes.auth_routes import login_required, current_user
from routes import points_routes
from services import ai_limits, ai_service, docx_service, field_roles, grounding, text_sense
from services.notify import notify

generate_bp = Blueprint("generate", __name__)


def _can_access_plan(user, plan, public_ok=True):
    """A plan is visible to its author, to the teacher of the section it was
    submitted to, to any admin, or to anyone at all once the author has made
    it public. public_ok=False drops that last case: a public plan can be
    read by everyone but downloaded only by those who could see it anyway."""
    if user.role == "admin":
        return True
    if plan.user_id == user.id:
        return True
    if public_ok and plan.is_public:
        return True
    if user.role == "teacher" and plan.section_id:
        section = Section.query.get(plan.section_id)
        return bool(section and section.teacher_id == user.id)
    return False

def _resolve_guides(data):
    """The library documents the page picked, Budgets of Work first: they name
    this week's competency, Curriculum Guides the standards around it. The
    flow sends any number as guide_ids; plans saved before that send one of
    each kind. Any may be missing; one that is sent but no longer exists is an
    error rather than silently generating without it."""
    ids = data.get("guide_ids")
    ids = [i for i in ids if isinstance(i, int)] if isinstance(ids, list) else []
    ids += [data[key] for key in ("budget_of_work_id", "course_guide_id") if data.get(key)]
    guides = []
    for guide_id in ids:
        guide = CourseGuide.query.get(guide_id)
        if not guide:
            return None, (jsonify({
                "status": "error",
                "message": "One of your supplementary sources couldn't be found. Pick it again.",
            }), 404)
        if all(g.id != guide.id for g in guides):
            guides.append(guide)
    guides.sort(key=lambda g: g.doc_type != "budget_of_work")  # stable: picked order kept within each kind
    return guides, None

_CONTEXT_TEXT_LIMIT = 300


def _clean_context(raw):
    """The setup answers as the prompts may read them: text trimmed and
    capped, the session's minutes a whole number from 5 to 240 (else left out,
    and the 45-minute default applies), anything else dropped."""
    context = {}
    for key, value in (raw if isinstance(raw, dict) else {}).items():
        key = str(key)[:60]
        if key == "duration_minutes":
            try:
                minutes = int(str(value).strip())
            except (TypeError, ValueError):
                continue
            if 5 <= minutes <= 240:
                context[key] = minutes
        elif isinstance(value, str):
            context[key] = re.sub(r"\s+", " ", value).strip()[:_CONTEXT_TEXT_LIMIT]
        elif isinstance(value, (int, float, bool)) or value is None:
            context[key] = value
    return context


def _nonsense_topic(data):
    """A 400 when the topic is a number, a keyboard mash or a placeholder
    (services/text_sense); the page says so first, this catches the rest."""
    context = data.get("context") if isinstance(data.get("context"), dict) else {}
    for key, what in (("main_topic", "The main topic"), ("topic", "Today's topic")):
        value = str(context.get(key) or "").strip()
        if value and not text_sense.sensible(value):
            return jsonify({"status": "error", "message": f"{what} \"{value[:60]}\" doesn't look like a real topic. "
                                                          "Type what the lesson teaches in words."}), 400
    return None

def _build_context(data, guides):
    context = _clean_context(data.get("context"))
    if data.get("teacher_name"):
        context["teacher_name"] = data["teacher_name"]
    if data.get("subject"):
        context["subject"] = data["subject"]
    if guides:
        context["course_guide_title"] = "; ".join(g.title for g in guides)
    # A finished sample plan from setup: what goes in each part, never what to say.
    context.pop("sample_plan", None)
    sample = _resolve_sample(data)
    if sample:
        context["sample_plan"] = sample
    return context

_SAMPLE_CHARS = 9000

def _resolve_sample(data):
    """The text of the sample lesson plan this request names, if it is the
    requester's own upload, flattened and cut to fit beside the guide."""
    sample_id = data.get("sample_id")
    if not isinstance(sample_id, int):
        return ""
    row = SupplementarySource.query.filter_by(id=sample_id, owner_id=current_user().id).first()
    text = re.sub(r"[ \t]+", " ", (row.extracted_text or "") if row else "")
    return re.sub(r"\n\s*\n+", "\n", text).strip()[:_SAMPLE_CHARS]

def _guide_sources(guides):
    """(title, text) for each chosen document, the shape ai_service reads."""
    return [(g.title, g.extracted_text or "") for g in guides]

def _resolve_sources(data, user):
    """(title, text) for the supplementary sources this request names, only
    the requester's own; anything else (another user's id, junk) is skipped."""
    ids = data.get("source_ids")
    if not isinstance(ids, list):
        return []
    ids = [i for i in ids if isinstance(i, int)]
    if not ids:
        return []
    rows = SupplementarySource.query.filter(SupplementarySource.id.in_(ids),
                                            SupplementarySource.owner_id == user.id).all()
    return [(f"Supplementary source: {s.filename}", s.extracted_text or "") for s in rows]

def _guide_citation(guides):
    """APA references for the chosen documents, one per line: every selected
    curriculum guide or Budget of Work, an upload too (cited without a link)."""
    lines = [grounding.guide_citation(g.title, g.source_url, g.extracted_text or "", kind=type_label(g.doc_type))
             for g in guides]
    return "\n".join(line for line in lines if line)

def _include_keys(data, fmt):
    """The field_keys this request wants generated, or None for all of them.

    Validated against the format so an unknown key is dropped rather than
    reaching the prompt. An empty list is preserved as an empty list: it means
    "generate nothing", which is different from "generate everything".
    """
    raw = data.get("include_keys")
    if raw is None:
        return None
    if not isinstance(raw, list):
        return None
    valid = {f.field_key for f in fmt.fields}
    return [str(k) for k in raw if str(k) in valid]

def _generatable_keys(include_keys, fmt):
    """What may actually be generated: never a field the teacher locked, which
    the student writes (in Guided, with Alan's help in the chat), nor the
    reflection, which only the teacher can write after the lesson. None still
    means every field when nothing is locked."""
    locked = {f.field_key for f in fmt.fields if f.locked or field_roles.is_reflection(f)}
    if not locked:
        return include_keys
    keys = include_keys if include_keys is not None else [f.field_key for f in fmt.fields]
    return [k for k in keys if k not in locked]

@generate_bp.post("/generate/full")
@login_required
def generate_full():
    data = request.get_json(silent=True) or {}
    nonsense = _nonsense_topic(data)
    if nonsense:
        return nonsense
    unpaid = points_routes.require_paid_build(current_user(), data)
    if unpaid:
        return unpaid
    fmt = LessonPlanFormat.query.get_or_404(data.get("format_id"))

    guides, err = _resolve_guides(data)
    if err:
        return err

    context = _build_context(data, guides)
    user = current_user()
    fields = grounding.competency_view(fmt.fields)
    include_keys = _generatable_keys(_include_keys(data, fmt), fmt)
    refused, charge = points_routes.charge_regenerate(user, data)
    if refused:
        return refused

    try:
        field_values = ai_service.generate_full(
            context, fields,
            course_guide_text=_guide_sources(guides) + _resolve_sources(data, user),
            include_keys=include_keys, course_guide_citation=_guide_citation(guides),
            written=_written_values(data, include_keys, fmt),
        )
    except Exception:
        if charge:
            points_routes.refund_regenerate(charge)
        raise
    _settle_write(user, data, charge, field_values, include_keys, fields)
    return jsonify({"status": "ok", "field_values": field_values})


def _written_values(data, include_keys, fmt):
    """The parts the page keeps as they are (a regenerate's unticked parts),
    as context for Alan: only this format's own parts, never one being
    written now. Capped in ai_service._written_block."""
    raw = data.get("written_values")
    if not isinstance(raw, dict):
        return None
    keys = {f.field_key for f in fmt.fields}
    writing = set(include_keys) if include_keys is not None else keys
    return {k: v for k, v in raw.items() if k in keys and k not in writing and isinstance(v, (str, list))}


def _settle_write(user, data, charge, values, include_keys, fields):
    """After Alan wrote: a write that filled none of the requested parts gives
    a regenerate's points back; one that did finishes the plan's first build."""
    keys = include_keys if include_keys is not None else [f.field_key for f in fields]
    if any(ai_limits.is_answered((values or {}).get(k)) for k in keys):
        points_routes.mark_build_completed(user, data)
    elif charge:
        points_routes.refund_regenerate(charge)

@generate_bp.post("/generate/full-stream")
@login_required
def generate_full_stream():
    data = request.get_json(silent=True) or {}
    nonsense = _nonsense_topic(data)
    if nonsense:
        return nonsense
    unpaid = points_routes.require_paid_build(current_user(), data)
    if unpaid:
        return unpaid
    fmt = LessonPlanFormat.query.get_or_404(data.get("format_id"))

    guides, err = _resolve_guides(data)
    if err:
        return err

    context = _build_context(data, guides)
    course_guide_text = _guide_sources(guides) + _resolve_sources(data, current_user())
    fields = grounding.competency_view(fmt.fields)
    # Read here, not inside _stream(): the generator runs after the request
    # context is gone, so `request`/`data` can't be touched from inside it.
    include_keys = _generatable_keys(_include_keys(data, fmt), fmt)
    citation = _guide_citation(guides)
    user = current_user()
    # Charged before the stream opens, so a refusal is a plain 402; given back
    # from inside it when the write fails or fills nothing.
    refused, charge = points_routes.charge_regenerate(user, data)
    if refused:
        return refused

    written = _written_values(data, include_keys, fmt)

    def _stream():
        settled = False
        try:
            for event in ai_service.generate_full_streaming(
                context, fields, course_guide_text=course_guide_text, include_keys=include_keys,
                course_guide_citation=citation, written=written,
            ):
                if event.get("type") == "complete":
                    _settle_write(user, data, charge, event.get("values"), include_keys, fields)
                    settled = True
                yield json.dumps(event) + "\n"
        except Exception as exc:
            current_app.logger.exception("Streamed generation failed")
            yield json.dumps({"type": "error", "message": str(exc)}) + "\n"
        finally:
            # Also when the student closes the tab mid-way (GeneratorExit):
            # a regenerate that never finished gives its points back.
            if charge and not settled:
                try:
                    db.session.rollback()
                    points_routes.refund_regenerate(charge)
                except Exception:  # noqa: BLE001 - logged; never raise out of the stream
                    current_app.logger.exception("Regenerate refund failed (event %s)", charge)

    return Response(stream_with_context(_stream()), mimetype="application/x-ndjson")

_CHAT_HISTORY_TURNS = 8
_CHAT_TEXT_LIMIT = 600


@generate_bp.post("/generate/chat")
@login_required
def owl_chat():
    """Guided mode: one turn of the teacher's chat with the owl about the
    field they're currently writing. The owl answers briefly and offers
    choices, some of which the page can insert straight into the field.
    Free: points are only spent when Alan writes the plan."""
    data = request.get_json(silent=True) or {}
    fmt = LessonPlanFormat.query.get_or_404(data.get("format_id"))
    fields = grounding.competency_view(fmt.fields)
    field = next((f for f in fields if f.field_key == data.get("field_key")), None)
    if not field:
        return jsonify({"status": "error", "message": "That field isn't part of this format."}), 400

    message = str(data.get("message") or "").strip()[:_CHAT_TEXT_LIMIT]
    if not message:
        return jsonify({"status": "error", "message": "Type a question for the owl first."}), 400

    guides, err = _resolve_guides(data)
    if err:
        return err

    history = [
        {"role": "teacher" if t.get("role") == "teacher" else "owl", "text": str(t.get("text") or "")[:_CHAT_TEXT_LIMIT]}
        for t in (data.get("history") or [])[-_CHAT_HISTORY_TURNS:]
        if isinstance(t, dict) and str(t.get("text") or "").strip()
    ]
    context = _build_context(data, guides)
    prior_values = data.get("prior_values") or {}
    # The direction the student picked from Alan's two (Guided), if any.
    raw = data.get("direction")
    direction = ({"label": str(raw.get("label") or "").strip()[:300], "text": str(raw.get("text") or "").strip()[:300]}
                 if isinstance(raw, dict) and str(raw.get("label") or "").strip() else None)

    answer = ai_service.owl_chat(context, field, prior_values,
                                 _guide_sources(guides) + _resolve_sources(data, current_user()), history, message,
                                 course_guide_citation=_guide_citation(guides), direction=direction,
                                 fields=sorted(fields, key=lambda f: f.sort_order))
    return jsonify({"status": "ok", **answer})

_TIDY_VALUE_LIMIT = 40000


@generate_bp.post("/curriculum-match")
@login_required
def curriculum_match():
    """Where the setup's topic sits in each document it picked (Budgets of
    Work, Curriculum Guides, the user's own files), so step 8 can show it and
    ask what kind of lesson this is. Text search only: no AI, no cost."""
    data = request.get_json(silent=True) or {}
    guides, err = _resolve_guides(data)
    if err:
        return err
    context = _clean_context(data.get("context"))
    docs = _guide_sources(guides) + _resolve_sources(data, current_user())
    matches = [ai_service.curriculum_match(title, text, context) for title, text in docs if (text or "").strip()]
    return jsonify({"status": "ok", "matches": matches})

@generate_bp.post("/lesson-plans/tidy")
@login_required
def tidy_plan():
    """The parts of a Guided plan laid out like Alan's (ai_limits.tidy_layout):
    bullets, numbering, quiz items and spacing, never the words. Returns only
    the parts that changed. No AI, free."""
    data = request.get_json(silent=True) or {}
    values = data.get("values") if isinstance(data.get("values"), dict) else {}
    # Locked parts are the student's own words: laid out, never proofread.
    locked = {str(k) for k in data.get("locked") or [] if isinstance(k, str)}
    tidy = {}
    for key, value in list(values.items())[:200]:
        if not isinstance(value, (str, list)) or len(str(value)) > _TIDY_VALUE_LIMIT:
            continue
        if isinstance(value, list) and not all(isinstance(v, str) for v in value):
            continue
        tidy[str(key)[:120]] = ai_limits.tidy_layout(value)
    if data.get("proofread"):
        # A weekly part's days are proofread one by one ("key#day").
        flat = {}
        for key, value in tidy.items():
            if key in locked:
                continue
            for i, v in enumerate(value if isinstance(value, list) else [value]):
                flat[f"{key}#{i}" if isinstance(value, list) else key] = v
        for flat_key, text in ai_service.proofread(flat).items():
            key, _, day = flat_key.partition("#")
            text = ai_limits.tidy_layout(text)
            if day and isinstance(tidy.get(key), list):
                tidy[key][int(day)] = text
            elif not day:
                tidy[key] = text
    changed = {k: v for k, v in tidy.items() if v != values.get(k)}
    return jsonify({"status": "ok", "values": changed})

@generate_bp.post("/lesson-plans/coherence")
@login_required
def check_coherence():
    """Whether the plan on the page hangs together (objectives, lesson proper,
    assessment), with a fix per mismatch: the exact text the part needs (an
    instruction for a locked part). Reads the page's current values, so
    unsaved work is checked. Free; changes nothing."""
    data = request.get_json(silent=True) or {}
    fmt = LessonPlanFormat.query.get_or_404(data.get("format_id"))
    values = data.get("field_values") if isinstance(data.get("field_values"), dict) else {}
    fields = grounding.competency_view(fmt.fields)

    def written(f):
        v = values.get(f.field_key)
        return any(str(x or "").strip() for x in v) if isinstance(v, list) else bool(str(v or "").strip())

    if not any(written(f) and (ai_service._is_objective_field(f) or ai_service._ASSESSMENT_FIELD.search(f.label or ""))
               for f in fields):
        return jsonify({"status": "error", "message": "Write the objectives and the assessment first."}), 400
    guides, err = _resolve_guides(data)
    if err:
        return err
    result = ai_service.check_coherence(_build_context(data, guides), fields, values)
    return jsonify({"status": "ok", **result})

@generate_bp.get("/lesson-plans")
@login_required
def list_lesson_plans():
    """The signed-in user's own plans, newest edit first. `status` narrows to
    one stage (the Create Lesson Plan page asks for status=draft to show
    unfinished work), and `limit` caps the list for that same preview strip so
    it doesn't fetch a teacher's entire history to show three cards."""
    user = current_user()
    query = LessonPlan.query.filter_by(user_id=user.id)

    status_filter = (request.args.get("status") or "").strip()
    if status_filter in ("draft", "submitted", "reviewed"):
        query = query.filter_by(status=status_filter)

    query = query.order_by(LessonPlan.updated_at.desc())

    try:
        limit = int(request.args.get("limit") or 0)
    except (TypeError, ValueError):
        limit = 0
    if limit > 0:
        query = query.limit(min(limit, 100))

    return jsonify({"status": "ok", "lesson_plans": [p.to_dict() for p in query.all()]})


# Statuses whose content is settled: a student has handed the plan in, or a
# teacher has already graded it. Editing then would change what was assessed
# out from under the teacher, so the autosave is refused rather than silently
# rewriting a submission.
_LOCKED_STATUSES = ("submitted", "reviewed")


@generate_bp.patch("/lesson-plans/<int:plan_id>")
@login_required
def update_lesson_plan(plan_id):
    """Owner-only update of a plan already saved, which is what makes the
    generator's autosave possible: the first edit creates the row via POST and
    every edit after it comes back here, so an unfinished plan keeps one draft
    row instead of piling up a new one per save."""
    user = current_user()
    plan = LessonPlan.query.get_or_404(plan_id)
    if plan.user_id != user.id:
        return jsonify({"status": "error", "message": "You don't have access to this lesson plan."}), 403

    if plan.status in _LOCKED_STATUSES:
        return jsonify({
            "status": "error",
            "message": "This plan has already been submitted, so it can no longer be edited.",
        }), 409

    data = request.get_json(silent=True) or {}

    # The same account open on two devices: each autosave carries the whole
    # plan, so whichever device saved last used to win, and a laptop tab left
    # open with an older copy wiped what had just been written on a phone. The
    # client now sends the revision it last saw; the conditional UPDATE claims
    # the next one atomically (two workers can't both pass), and a stale device
    # gets the current plan back instead of overwriting it. A request without
    # base_revision (a page loaded before this shipped) keeps the old behaviour.
    base = data.get("base_revision")
    if base is not None:
        try:
            base = int(base)
        except (TypeError, ValueError):
            return jsonify({"status": "error", "message": "Invalid base_revision."}), 400
        claimed = (
            LessonPlan.query.filter_by(id=plan.id, revision=base)
            .update({"revision": base + 1}, synchronize_session=False)
        )
        if not claimed:
            db.session.rollback()
            return jsonify({
                "status": "error",
                "code": "stale",
                "message": "This plan was changed on another device or tab since this page loaded it.",
                "lesson_plan": LessonPlan.query.get(plan_id).to_dict(),
            }), 409
        plan.revision = base + 1
    else:
        plan.revision = (plan.revision or 0) + 1

    # Only the fields actually present are touched, so an autosave carrying
    # just the field values can't blank out the title alongside them.
    if "title" in data:
        title = (data.get("title") or "").strip()
        plan.title = title or "Untitled Lesson Plan"
    for attr in ("subject", "grade_level", "quarter", "date", "generation_mode"):
        if attr in data:
            setattr(plan, attr, data.get(attr))
    if "section_id" in data:
        plan.section_id = data.get("section_id")
    if "is_public" in data:
        plan.is_public = bool(data.get("is_public"))
    if "field_values" in data:
        plan.set_values(data.get("field_values") or {})
    if "rich_field_values" in data:
        plan.set_rich_values(data.get("rich_field_values") or {})
    if "mode_values" in data:
        plan.set_mode_values(data.get("mode_values") or {})
    # Key presence, not truthiness: an autosave carrying only field values must
    # not wipe the setup step the teacher already filled in.
    if "setup_context" in data:
        plan.set_setup_context(data.get("setup_context") or {})
    if "doc_edits" in data:
        plan.set_doc_edits(data.get("doc_edits") or [])
    # Only the Save button sends this; an autosave leaves it as it was.
    if data.get("user_saved") is True:
        plan.user_saved_at = datetime.utcnow()

    db.session.commit()
    return jsonify({"status": "ok", "lesson_plan": plan.to_dict()})

@generate_bp.post("/lesson-plans")
@login_required
def save_lesson_plan():
    user = current_user()
    data = request.get_json(silent=True) or {}
    # A plan Alan wrote keeps its paid build (routes/points_routes.py); a
    # Guided plan is free and saves without one.
    build = points_routes.build_for(user, data)

    plan = LessonPlan(
        user_id=user.id,
        build_id=build.id if build else None,
        format_id=data.get("format_id"),
        title=data.get("title", "Untitled Lesson Plan"),
        subject=data.get("subject"),
        grade_level=data.get("grade_level"),
        quarter=data.get("quarter"),
        date=data.get("date"),
        generation_mode=data.get("generation_mode", "full"),
        section_id=data.get("section_id"),
        is_public=bool(data.get("is_public")),
    )
    plan.set_values(data.get("field_values") or {})
    plan.set_rich_values(data.get("rich_field_values") or {})
    plan.set_mode_values(data.get("mode_values") or {})
    plan.set_setup_context(data.get("setup_context") or {})
    plan.set_doc_edits(data.get("doc_edits") or [])
    if data.get("user_saved") is True:
        plan.user_saved_at = datetime.utcnow()

    db.session.add(plan)
    db.session.commit()

    return jsonify({"status": "ok", "lesson_plan": plan.to_dict()}), 201

@generate_bp.get("/lesson-plans/public")
@login_required
def list_public_lesson_plans():
    """Every logged-in user can browse plans any author has chosen to
    share, regardless of who wrote them."""
    plans = (
        LessonPlan.query.filter_by(is_public=True)
        .order_by(LessonPlan.updated_at.desc())
        .all()
    )
    return jsonify({"status": "ok", "lesson_plans": [p.to_dict() for p in plans]})

@generate_bp.patch("/lesson-plans/<int:plan_id>/visibility")
@login_required
def set_lesson_plan_visibility(plan_id):
    """Owner-only: share a lesson plan publicly, or make it private again."""
    user = current_user()
    plan = LessonPlan.query.get_or_404(plan_id)
    if plan.user_id != user.id:
        return jsonify({"status": "error", "message": "You don't have access to this lesson plan."}), 403

    data = request.get_json(silent=True) or {}
    plan.is_public = bool(data.get("is_public"))
    db.session.commit()

    return jsonify({"status": "ok", "lesson_plan": plan.to_dict()})

@generate_bp.get("/lesson-plans/<int:plan_id>")
@login_required
def get_lesson_plan(plan_id):
    user = current_user()
    plan = LessonPlan.query.get_or_404(plan_id)
    if not _can_access_plan(user, plan):
        return jsonify({"status": "error", "message": "You don't have access to this lesson plan."}), 403
    return jsonify({"status": "ok", "lesson_plan": plan.to_dict()})

@generate_bp.delete("/lesson-plans/<int:plan_id>")
@login_required
def delete_lesson_plan(plan_id):
    user = current_user()
    plan = LessonPlan.query.get_or_404(plan_id)
    if plan.user_id != user.id:
        return jsonify({"status": "error", "message": "You don't have access to this lesson plan."}), 403
    db.session.delete(plan)
    db.session.commit()
    return jsonify({"status": "ok"})

@generate_bp.get("/lesson-plans/<int:plan_id>/export")
@login_required
def export_lesson_plan(plan_id):
    user = current_user()
    plan = LessonPlan.query.get_or_404(plan_id)
    if not _can_access_plan(user, plan, public_ok=False):
        message = ("Public lesson plans can be viewed but not downloaded." if plan.is_public
                   else "You don't have access to this lesson plan.")
        return jsonify({"status": "error", "message": message}), 403

    fmt = LessonPlanFormat.query.get_or_404(plan.format_id)

    path = docx_service.export_lesson_plan(plan, fmt)
    plan.docx_path = path
    db.session.commit()

    return send_file(path, as_attachment=True)

@generate_bp.post("/lesson-plans/<int:plan_id>/submit")
@login_required
def submit_lesson_plan(plan_id):
    """Student: send a lesson plan to their teacher via a joined section."""
    user = current_user()
    plan = LessonPlan.query.get_or_404(plan_id)
    if plan.user_id != user.id:
        return jsonify({"status": "error", "message": "You don't have access to this lesson plan."}), 403

    data = request.get_json(silent=True) or {}
    section_id = data.get("section_id") or plan.section_id
    if not section_id:
        return jsonify({"status": "error", "message": "Choose a class to submit this to."}), 400

    membership = SectionMembership.query.filter_by(section_id=section_id, student_id=user.id).first()
    if not membership:
        return jsonify({"status": "error", "message": "You haven't joined that class."}), 403

    # An archived class stops accepting work. Checked here as well as in the
    # section listing, because a stale page could still hold its id.
    target_section = Section.query.get(section_id)
    if target_section and not target_section.is_active:
        return jsonify({
            "status": "error",
            "message": "That class has been archived, so it's no longer accepting submissions.",
        }), 409

    plan.section_id = section_id
    plan.status = "submitted"
    plan.submitted_at = datetime.utcnow()
    plan.teacher_feedback = None
    plan.score = None
    plan.reviewed_at = None

    section = Section.query.get(section_id)
    if section:
        notify(
            section.teacher_id,
            "submission",
            "New submission",
            f"{user.full_name} submitted \"{plan.title}\" to {section.name}.",
            link="lesson-plan-list.html?tab=submissions",
        )

    db.session.commit()

    return jsonify({"status": "ok", "lesson_plan": plan.to_dict()})

@generate_bp.post("/lesson-plans/<int:plan_id>/rating")
@login_required
def rate_lesson_plan(plan_id):
    """Teacher: give a student's plan 1-5 stars, once it is public or
    submitted to one of their classes. Rating again replaces the old one."""
    user = current_user()
    if user.role != "teacher":
        return jsonify({"status": "error", "message": "Only teachers can rate lesson plans."}), 403
    plan = LessonPlan.query.get_or_404(plan_id)
    if not plan.user or plan.user.role != "student":
        return jsonify({"status": "error", "message": "Only students' lesson plans can be rated."}), 403
    section = Section.query.get(plan.section_id) if plan.section_id else None
    submitted_to_me = bool(section and section.teacher_id == user.id and plan.status != "draft")
    if not (plan.is_public or submitted_to_me):
        return jsonify({"status": "error", "message": "You can rate a plan once it is public or submitted to your class."}), 403

    stars = (request.get_json(silent=True) or {}).get("stars")
    if not isinstance(stars, int) or isinstance(stars, bool) or not 1 <= stars <= 5:
        return jsonify({"status": "error", "message": "Choose 1 to 5 stars."}), 400

    rating = PlanRating.query.filter_by(plan_id=plan.id, teacher_id=user.id).first()
    if rating:
        rating.stars = stars
    else:
        db.session.add(PlanRating(plan_id=plan.id, teacher_id=user.id, stars=stars))
        notify(plan.user_id, "review", "Lesson plan rated",
               f"{user.full_name} rated \"{plan.title}\" {stars} out of 5 stars.", link="lesson-plan-list.html")
    db.session.commit()
    db.session.refresh(plan)
    return jsonify({"status": "ok", "lesson_plan": plan.to_dict()})

@generate_bp.post("/lesson-plans/<int:plan_id>/review")
@login_required
def review_lesson_plan(plan_id):
    """Teacher: mark a submitted lesson plan reviewed, with a 0-100 score
    and optional feedback."""
    user = current_user()
    if user.role != "teacher":
        return jsonify({"status": "error", "message": "Only teachers can review submissions."}), 403

    plan = LessonPlan.query.get_or_404(plan_id)
    section = Section.query.get(plan.section_id) if plan.section_id else None
    if not section or section.teacher_id != user.id:
        return jsonify({"status": "error", "message": "You don't have access to this submission."}), 403

    data = request.get_json(silent=True) or {}

    score_raw = data.get("score")
    if score_raw is None or str(score_raw).strip() == "":
        return jsonify({"status": "error", "message": "Give this lesson plan a score from 1 to 100."}), 400
    try:
        score = int(score_raw)
    except (TypeError, ValueError):
        return jsonify({"status": "error", "message": "Score must be a whole number from 1 to 100."}), 400
    if score < 1 or score > 100:
        return jsonify({"status": "error", "message": "Score must be between 1 and 100."}), 400

    plan.status = "reviewed"
    plan.teacher_feedback = (data.get("feedback") or "").strip() or None
    plan.score = score
    plan.reviewed_at = datetime.utcnow()

    notify(
        plan.user_id,
        "review",
        "Lesson plan reviewed",
        f"{user.full_name} reviewed \"{plan.title}\" — score: {score}/100.",
        link="lesson-plan-list.html",
    )

    db.session.commit()

    return jsonify({"status": "ok", "lesson_plan": plan.to_dict()})
