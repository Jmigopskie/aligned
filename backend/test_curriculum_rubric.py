"""Self-check for the 2026-11-29 requests:
1. the selected curriculum documents always lead the References, in both modes;
2. the format admin's "What goes here" reaches the coherence check and Guided chat;
3. of several picked documents, the closest to the topic leads the prompt;
4. a performance task's rubric ends up as a table.

No provider or network: the model and the web search are stubbed.
Run it directly: `python test_curriculum_rubric.py`.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["DATABASE_URL"] = "sqlite://"

from services import ai_service, grounding  # noqa: E402


class Field:
    def __init__(self, field_key, label, field_type="textarea", ai_hint=None):
        self.field_key, self.label, self.field_type = field_key, label, field_type
        self.ai_hint, self.locked, self.sort_order = ai_hint, False, 0


CTX = {"topic": "Binary number system", "main_topic": "Number systems", "grade_level": "Grade 8"}
GUIDE = "Department of Education. (2025). Grade 8 ICT Budget of Work [Budget of Work]."
WEB = "Kids Learn. (n.d.). Binary explained. https://k.org/binary"
REFS = Field("references", "References")
EVAL = Field("evaluation", "Evaluation")


def main():
    real = (ai_service._call, ai_service.find_references, ai_service._guide_match)
    try:
        # --- 1. the guides lead the references, even with nothing found online ---
        out = ai_service._with_web_references({}, [REFS], CTX, found=[WEB], citation=GUIDE)
        assert out["references"].split("\n") == [GUIDE, WEB], out
        out = ai_service._with_web_references({"references": f"{GUIDE}\nModel. (2024). Page. https://m.org"},
                                              [REFS], CTX, found=[], citation=GUIDE)
        assert out["references"].split("\n") == [GUIDE, "Model. (2024). Page. https://m.org"], out
        ai_service.find_references = lambda context: [WEB]
        ai_service._call = lambda system, parts, label: {"reply": "Here.", "choices": []}
        answer = ai_service.owl_chat(CTX, REFS, {}, "", [], "Find references", course_guide_citation=GUIDE)
        card = next(c for c in answer["choices"] if c["type"] == "use")
        assert card["text"].split("\n") == [GUIDE, WEB], card
        print("  selected guides lead the references in both modes OK")

        # --- 2. "What goes here" reaches the coherence check and the Guided chat ---
        seen = []
        ai_service._call = lambda system, parts, label: seen.append("\n".join(parts)) or {"coherent": True, "issues": []}
        motivation = Field("motivation", "Motivation", ai_hint="A short game using real objects from the room.")
        ai_service.check_coherence(CTX, [motivation, EVAL], {"motivation": "A game.", "evaluation": "Quiz"})
        assert "A short game using real objects from the room." in seen[-1] and "every fix keeps to it" in seen[-1]
        ai_service._call = lambda system, parts, label: seen.append("\n".join(parts)) or {"reply": "Ok.", "choices": []}
        ai_service.owl_chat(CTX, motivation, {}, "", [], "Help me")
        assert "follow it closely" in seen[-1] and "real objects from the room" in seen[-1]
        print("  the format's hints reach coherence and Guided OK")

        # --- 3. the closest picked document leads, the student's own file never does ---
        ai_service._guide_match = lambda text, context, budget, ask_ai=True: (text[:40], "exact")
        cook = ("Grade 8 Cookery Budget of Work", "Kitchen tools and utensils. Measuring tools. " * 40)
        ict = ("Grade 8 ICT Curriculum Guide", "Binary number system. Number systems: binary, decimal. " * 40)
        own = ("Supplementary source: notes.docx", "Binary number system binary binary " * 40)
        excerpt, _ = ai_service._guide_inputs([cook, own, ict], CTX)
        assert excerpt.startswith("[From: Grade 8 ICT Curriculum Guide]\n[The closest match"), excerpt[:120]
        assert excerpt.index("notes.docx") > excerpt.index("Cookery"), "own files come after the documents"
        single, _ = ai_service._guide_inputs([cook], CTX)
        assert "closest match" not in single
        print("  the closest curriculum document leads OK")

        # --- 4. a performance task's rubric becomes a table ---
        task = {"assessment_type": "a performance task with a rubric"}
        prose = "Performance task: build a binary chart.\nRubric:\n- Accuracy: all correct is excellent\n- Neatness"
        table = ("Performance task: build a binary chart.\nRubric:\nCriteria | Excellent (4) | Good (3) | Fair (2) | "
                 "Needs Improvement (1)\nAccuracy | All correct | One error | Some errors | Mostly wrong\n"
                 "Neatness | Very neat | Neat | Untidy | Messy\nTotal: 8 points")
        assert ai_service._rubric_rows(table) == 3 and ai_service._rubric_rows(prose) == 0
        assert ai_service._wants_rubric_table(prose, task) and not ai_service._wants_rubric_table(table, task)
        assert not ai_service._wants_rubric_table(prose, {"assessment_type": "a 5-item multiple-choice quiz"})
        # "Based on the objectives" names every kind; only a part with a task needs the table.
        objectives = {"assessment_type": "based on the objectives: a 5-item multiple-choice quiz, "
                                         "a performance task with a rubric, or both"}
        assert not ai_service._wants_rubric_table("Multiple-choice quiz:\n1. What is a bit?", objectives)
        assert ai_service._wants_rubric_table(prose, objectives)
        ai_service._call = lambda system, parts, label: {"evaluation": table}
        fixed = ai_service._ensure_rubric_table("lesson", [EVAL], {"evaluation": prose}, task)
        assert fixed == {"evaluation": table}, fixed
        ai_service._call = lambda system, parts, label: {"evaluation": prose}  # still prose: left as written
        assert ai_service._ensure_rubric_table("lesson", [EVAL], {"evaluation": prose}, task) == {}
        print("  the rubric is a table OK")
    finally:
        ai_service._call, ai_service.find_references, ai_service._guide_match = real
    print("curriculum and rubric OK")


if __name__ == "__main__":
    main()
