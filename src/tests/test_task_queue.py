"""Offline regressions for atomic per-learner course queue operations."""
from __future__ import annotations

import os
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="brc_queue_test_"))
_CFG = _TMP / "config.yaml"
_CFG.write_text(textwrap.dedent(f"""
    server:
      host: 127.0.0.1
      port: 8790
      token: ""
      autostart: false
    db:
      path: "{(_TMP / 'test.sqlite3').as_posix()}"
    farm:
      slots: 1
      headless: true
      extension_dir: "{(ROOT / 'patches' / 'stj_ext_patched').as_posix()}"
      profile_root: "{(_TMP / 'profiles').as_posix()}"
    pool:
      max_rotate: 3
      lease_ttl_seconds: 1
      cooldown_minutes: 60
    scheduler:
      poll_interval: 1.0
      task_lease_seconds: 30
      platform_exclusive: false
""").lstrip(), encoding="utf-8")
os.environ["BRUSHCTL_CONFIG"] = str(_CFG)

from brushctl.api import app as api  # noqa: E402
from brushctl.db import db, j, now  # noqa: E402
from brushctl.farm import scan  # noqa: E402
from fastapi import HTTPException  # noqa: E402


class TestTaskQueueTransactions(unittest.TestCase):
    def setUp(self):
        with db().tx() as c:
            c.execute("DELETE FROM task_event")
            c.execute("DELETE FROM task")
            c.execute("DELETE FROM course")
            c.execute("DELETE FROM learner")
            c.execute("INSERT INTO learner(id,label,platform,created_at) VALUES(1,'offline','chaoxing',?)", (now(),))
            c.execute("INSERT INTO course(id,learner_id,platform,ext_id,clazzid,name) VALUES(11,1,'chaoxing','course-11','class','Course 11')")
            c.execute("INSERT INTO course(id,learner_id,platform,ext_id,clazzid,name) VALUES(12,1,'chaoxing','course-12','class','Course 12')")
        self.original = scan.course_by_id
        scan.course_by_id = lambda cid: {"id": cid, "learner_id": 1, "name": f"Course {cid}"} if cid in (11, 12) else None

    def tearDown(self):
        scan.course_by_id = self.original

    def add_task(self, course_id, state="queued", pos=1):
        with db().tx() as c:
            cur = c.execute("INSERT INTO task(learner_id,kind,payload,state,priority,queue_pos,next_run_at,created_at,updated_at) VALUES(1,'brush',?,?,100,?,0,?,?)",
                            (j({"course_id": course_id}), state, pos, now(), now()))
            return cur.lastrowid

    def test_add_is_atomic_and_rejects_existing_course(self):
        first = api.task_add(api.TaskIn(learner_id=1, kind="brush", payload={"course_id": 11}))
        self.assertEqual(first["queue_pos"], 1)
        with self.assertRaises(HTTPException) as raised:
            api.task_add(api.TaskIn(learner_id=1, kind="brush", payload={"course_id": 11}))
        self.assertEqual(raised.exception.status_code, 400)
        rows = db().rows("SELECT id,queue_pos FROM task ORDER BY id")
        self.assertEqual(len(rows), 1)
        self.assertEqual(int(rows[0]["queue_pos"]), 1)

    def test_retry_duplicate_rolls_back_without_changing_failed_task(self):
        retry_id = self.add_task(11, "failed", 0)
        active_id = self.add_task(11, "queued", 1)
        with self.assertRaises(HTTPException) as raised:
            api.task_retry(retry_id)
        self.assertEqual(raised.exception.status_code, 400)
        rows = db().rows("SELECT id,state,queue_pos FROM task ORDER BY id")
        self.assertEqual([(r["id"], r["state"], r["queue_pos"]) for r in rows],
                         [(retry_id, "failed", 0), (active_id, "queued", 1)])

    def test_retry_new_course_appends_queue_position_in_transaction(self):
        retry_id = self.add_task(12, "failed", 0)
        self.add_task(11, "queued", 1)
        self.assertEqual(api.task_retry(retry_id), {"ok": "1"})
        rows = db().rows("SELECT state,queue_pos FROM task ORDER BY queue_pos")
        self.assertEqual([(r["state"], r["queue_pos"]) for r in rows], [("queued", 1), ("queued", 2)])


if __name__ == "__main__":
    unittest.main()
