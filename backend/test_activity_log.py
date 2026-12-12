"""Self-check for the admin's activity log (Batch 2): what each user did and
when, seen only by admins. Every successful change through the API is logged
in plain words (plus failed logins); autosave edits don't flood it.

Run it directly: `python test_activity_log.py`.
"""
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["DATABASE_URL"] = "sqlite://"

from app import create_app  # noqa: E402
from extensions import db  # noqa: E402
from models.activity_log import ActivityLog  # noqa: E402
from models.format import LessonPlanFormat  # noqa: E402
from models.user import User  # noqa: E402


def main():
    app = create_app()
    app.config.update(TESTING=True)
    with app.app_context():
        admin = User.query.filter_by(role="admin").first()
        tess = User(full_name="Tess Teacher", email="tess.log@example.test", role="teacher")
        for u in (tess, admin):
            u.set_password("password123")
        db.session.add(tess)
        db.session.commit()
        fmt = LessonPlanFormat(owner_id=tess.id, name="DLP")
        db.session.add(fmt)
        db.session.commit()
        client = app.test_client()

        # A failed login is logged with the email tried, no user.
        client.post("/api/login", json={"email": "tess.log@example.test", "password": "wrong"})
        client.post("/api/login", json={"email": "tess.log@example.test", "password": "password123"})
        res = client.post("/api/lesson-plans", json={"format_id": fmt.id, "title": "Measuring tools"})
        plan_id = res.get_json()["lesson_plan"]["id"]
        for n in range(5):  # autosave: one entry, not five
            client.patch(f"/api/lesson-plans/{plan_id}", json={"title": f"Measuring tools {n}"})
        # Pressing Save is its own activity, and turns the plan from Draft to saved.
        plan = client.get(f"/api/lesson-plans/{plan_id}").get_json()["lesson_plan"]  # reading isn't logged
        assert plan["saved"] is False and plan["status"] == "draft", "autosaves alone stay a draft"
        res = client.patch(f"/api/lesson-plans/{plan_id}", json={"title": "Measuring tools 4", "user_saved": True})
        assert res.get_json()["lesson_plan"]["saved"] is True
        res = client.patch(f"/api/lesson-plans/{plan_id}", json={"title": "Measuring tools 4"})
        assert res.get_json()["lesson_plan"]["saved"] is True, "a later autosave keeps it saved"
        client.post("/api/logout")

        rows = ActivityLog.query.order_by(ActivityLog.id).all()
        got = [(r.user_id, r.action) for r in rows]
        # Autosave edits aren't activity worth showing: not logged at all.
        assert got == [(None, "Failed login"), (tess.id, "Logged in"), (tess.id, "Created a lesson plan"),
                       (tess.id, "Saved a lesson plan"), (tess.id, "Logged out")], got
        assert "tess.log@example.test" in rows[0].detail and f"#{plan_id}" in rows[2].detail, rows[2].detail
        assert all(r.created_at for r in rows) and rows[1].ip
        assert "password" not in " ".join(r.detail or "" for r in rows).lower()
        print("  actions logged in plain words, autosave not flooding OK")

        # Only an admin reads it; filters by user and action; newest first.
        with client.session_transaction() as s:
            s["user_id"] = tess.id
        assert client.get("/api/admin/activity").status_code == 403
        with client.session_transaction() as s:
            s["user_id"] = admin.id
        data = client.get("/api/admin/activity").get_json()
        assert data["status"] == "ok" and data["total"] >= 4, data
        # A row from before the cleanup that isn't relevant stays out of sight.
        db.session.add(ActivityLog(user_id=tess.id, action="Edited a lesson plan", detail=f"Lesson plan #{plan_id}"))
        db.session.commit()
        assert all(e["action"] != "Edited a lesson plan"
                   for e in client.get(f"/api/admin/activity?user_id={tess.id}").get_json()["entries"])
        # Her timeline: her failed sign-in too, and the plan by its title.
        timeline = client.get(f"/api/admin/activity?user_id={tess.id}").get_json()["entries"]
        assert [e["action"] for e in timeline] == ["Logged out", "Saved a lesson plan", "Created a lesson plan",
                                                    "Logged in", "Failed login"], timeline
        assert '"Measuring tools 4"' in timeline[1]["detail"], timeline[1]["detail"]
        # People: one row each, with counts by kind.
        people = client.get("/api/admin/activity/people?q=tess").get_json()["people"]
        counts = people[0]["counts"]
        assert len(people) == 1 and (counts["sign-in"], counts["create"], counts["save"]) == (1, 1, 1), people
        # Saved straight away, with no autosave before it: created, then saved.
        with client.session_transaction() as s:
            s["user_id"] = tess.id
        client.post("/api/lesson-plans", json={"format_id": fmt.id, "title": "Quick", "user_saved": True})
        last = [r.action for r in ActivityLog.query.order_by(ActivityLog.id.desc()).limit(2)]
        assert last == ["Saved a lesson plan", "Created a lesson plan"], last
        with client.session_transaction() as s:
            s["user_id"] = admin.id
        # The admin's status filter tells the two apart.
        client_plans = lambda st: [p["title"] for p in client.get(f"/api/admin/lesson-plans?status={st}").get_json()["lesson_plans"]]  # noqa: E731
        assert sorted(client_plans("saved")) == ["Measuring tools 4", "Quick"] and client_plans("draft") == []
        # An entry from before, when creating was logged as saving, is renamed; real saves aren't.
        from app import _relabel_first_autosaves
        db.session.add(ActivityLog(user_id=tess.id, action="Saved a lesson plan", detail="Lesson plan #9: Old, one"))
        db.session.commit()
        _relabel_first_autosaves()
        assert ActivityLog.query.filter_by(action="Saved a lesson plan").count() == 2
        assert ActivityLog.query.filter_by(detail="Lesson plan #9: Old, one").one().action == "Created a lesson plan"
        assert people[0]["last_active"]
        print("  people summary, relevant-only timeline, plan titles OK")
        first = data["entries"][0]
        assert {"user_name", "user_email", "role", "action", "detail", "ip", "created_at"} <= set(first), first
        mine = client.get(f"/api/admin/activity?user_id={tess.id}").get_json()["entries"]
        assert mine and all(e["user_email"] == "tess.log@example.test" for e in mine if e["user_id"])
        assert [e["id"] for e in mine] == sorted((e["id"] for e in mine), reverse=True), "newest first"
        found = client.get("/api/admin/activity?q=failed").get_json()["entries"]
        assert [e["action"] for e in found] == ["Failed login"], found
        print("  admin-only list, filters, newest first OK")

        # The filtered list and its CSV: one activity on one Philippine day,
        # with only the name, activity, date and time.
        pena = User(full_name="Ana Peña", email="ana@example.test", role="student")
        formula = User(full_name="=1+1", email="f@example.test", role="student")
        for u in (pena, formula):
            u.set_password("password123")
        db.session.add_all([pena, formula])
        db.session.commit()
        for who, action, at in ((pena, "Logged in", datetime(2026, 3, 1, 15, 59)),    # Mar 1, 11:59 PM there
                                (pena, "Logged in", datetime(2026, 3, 1, 16, 0)),     # Mar 2, 12:00 AM there
                                (formula, "Logged in", datetime(2026, 3, 2, 15, 59)),  # Mar 2, 11:59 PM there
                                (pena, "Logged out", datetime(2026, 3, 2, 3, 0)),
                                (pena, "Logged in", datetime(2026, 3, 2, 16, 0))):    # Mar 3 there
            db.session.add(ActivityLog(user_id=who.id, action=action, created_at=at))
        db.session.commit()
        one_day = "action=Logged%20in&from=2026-03-02&to=2026-03-02"
        got = client.get(f"/api/admin/activity/list?{one_day}").get_json()
        assert [(e["name"], e["action"], e["date"], e["time"]) for e in got["entries"]] == [
            ("=1+1", "Logged in", "2026-03-02", "11:59:00 PM"), ("Ana Peña", "Logged in", "2026-03-02", "12:00:00 AM")], got
        res = client.get(f"/api/admin/activity/export?{one_day}")
        assert res.mimetype == "text/csv" and "aligned-logged-in-2026-03-02.csv" in res.headers["Content-Disposition"]
        assert res.data.decode("utf-8") == ("\ufeffName,Activity,Date,Time\r\n'=1+1,Logged in,2026-03-02,11:59:00 PM\r\n"
                                            "Ana Peña,Logged in,2026-03-02,12:00:00 AM\r\n"), res.data
        only = client.get("/api/admin/activity/list?from=2026-03-01&to=2026-03-03&who=ana&role=student").get_json()
        assert only["total"] == 4, only
        failed = client.get("/api/admin/activity/list?action=Failed%20login").get_json()["entries"]
        assert failed[0]["name"] == "Tess Teacher", "the account whose email was tried"
        assert "Logged in" in client.get("/api/admin/activity/people").get_json()["actions"]
        with client.session_transaction() as s:
            s["user_id"] = tess.id
        assert client.get("/api/admin/activity/export").status_code == 403
        assert client.get("/api/admin/activity/list").status_code == 403
        print("  one activity on one day, as a list and a CSV, admins only OK")

        # The IP is the one the proxy saw (the last X-Forwarded-For entry), not
        # one the client typed in; a failed login's non-email text isn't kept.
        client.post("/api/logout")
        client.post("/api/login", json={"email": "MyPassw0rd!", "password": "x"},
                    headers={"X-Forwarded-For": "1.2.3.4, 198.51.100.7"})
        row = ActivityLog.query.order_by(ActivityLog.id.desc()).first()
        assert row.action == "Failed login" and row.ip == "198.51.100.7", (row.action, row.ip)
        assert "MyPassw0rd" not in (row.detail or ""), row.detail
        print("  real IP, no typed secrets OK")
    print("activity log OK")


if __name__ == "__main__":
    main()
