"""Backup and restore (lfgcore.backup): a fake home with data → back up → restore into an empty fake home → every item
identical; plus a repo that isn't cloned, data already present, damaged and half-copied zips, restoring twice, and no
secrets in the zip. Never touches the real ~/.lfg or ~/.claude."""
import contextlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import zipfile

os.environ.setdefault("LFG_HOME", tempfile.mkdtemp(prefix="lfg-test-home-"))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "plugin", "lib"))

SID = "aaaaaaaa-1111-2222-3333-444444444444"
LOOSE = "bbbbbbbb-1111-2222-3333-444444444444"
GH_TOKEN = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
B = C = P = S = CS = None


def _load():
    global B, C, P, S, CS
    from lfgcore import backup as B_, common as C_, prefs as P_, sessions as S_, claudesess as CS_
    B, C, P, S, CS = B_, C_, P_, S_, CS_


def _w(path, text, mode="w"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, mode) as f:
        f.write(text)


def _git_repo(path, remote, rid=None):
    os.makedirs(path, exist_ok=True)
    subprocess.run(["git", "init", "-q", path], check=True)
    subprocess.run(["git", "-C", path, "remote", "add", "origin", remote], check=True)
    if rid:
        _w(os.path.join(path, ".lfg", "repo-id"), rid + "\n")


class FakeGraphs:
    def __init__(self, data=None, down=False):
        self.data = data if data is not None else {}
        self.down = down
        self.loads = []

    def available(self, name):
        return "the server isn't running" if self.down else None

    def branches(self, name):
        return sorted({b for (g, b) in self.data if g == name} | {"main"})

    def export(self, name, branch):
        return [dict(r) for r in self.data.get((name, branch), [])]

    def ensure_branch(self, name, branch):
        self.data.setdefault((name, branch), [])

    def load(self, name, branch, rows):
        self.loads.append((name, branch, len(rows)))
        cur = self.data.setdefault((name, branch), [])
        for r in rows:
            if "type" in r:
                key = r["data"]["slug"]
                cur[:] = [x for x in cur if not ("type" in x and x["id"] == key)]
                cur.append({"type": r["type"], "id": key, "data": r["data"]})
            elif not any(x.get("edge") == r["edge"] and x["from"] == r["from"] and x["to"] == r["to"] for x in cur):
                cur.append({"edge": r["edge"], "id": "e%d" % len(cur), "from": r["from"], "to": r["to"],
                            "data": {}})


def _graph_data():
    return {
        ("dev-graph", "main"): [{"type": "Decision", "id": "dec-a", "data": {"slug": "dec-a", "title": "A"}}],
        ("dev-graph", "repo/app-1234"): [
            {"type": "Decision", "id": "dec-b", "data": {"slug": "dec-b", "title": "B", "embedding": [0.1]}},
            {"type": "Learning", "id": "lrn-c", "data": {"slug": "lrn-c", "title": "C"}},
            {"edge": "LearningReferencesDecision", "id": "x1", "from": "lrn-c", "to": "dec-b", "data": {}}],
        ("dev-graph", "repo/app-1234--wt-0000"): [{"type": "Decision", "id": "dec-wt", "data": {"slug": "dec-wt"}}],
        ("second-brain", "main"): [{"type": "Note", "id": "note-1", "data": {"slug": "note-1", "content": "hi"}}],
    }


class Home:
    """Points LFG at a fake home: C.HOME, C.LFG_HOME and the paths fixed at import time."""

    def __init__(self, root):
        self.root = root
        self.lfg = os.path.join(root, ".lfg")
        os.makedirs(self.lfg, exist_ok=True)
        os.makedirs(os.path.join(root, ".claude", "projects"), exist_ok=True)

    def __enter__(self):
        self.old = (C.HOME, C.LFG_HOME, P.PREFS_MD, S.PROJECTS, CS.PROJECTS)
        C.HOME, C.LFG_HOME = self.root, self.lfg
        P.PREFS_MD = os.path.join(self.root, ".claude", "lfg-preferences.md")
        S.PROJECTS = CS.PROJECTS = os.path.join(self.root, ".claude", "projects")
        return self

    def __exit__(self, *a):
        C.HOME, C.LFG_HOME, P.PREFS_MD, S.PROJECTS, CS.PROJECTS = self.old

    def p(self, *parts):
        return os.path.join(self.lfg, *parts)


def _fill(h):
    """Data in every item, the way LFG writes it."""
    repo = os.path.join(h.root, "code", "app")
    _git_repo(repo, "git@github.com:Acme/app.git", "app-1234")
    _w(os.path.join(repo, ".lfg", "docs", "GLOSSARY.md"), "# Glossary\n")
    _w(os.path.join(repo, ".lfg", "runs", "20261201-0000-x", "01-brief.md"), "brief\n")
    _w(h.p("enabled.json"), json.dumps({"everywhere": False, "repos": {repo: {"since": "x"}}}))
    _w(h.p("reviews", "Acme__app", "12.json"), json.dumps({"repo": "Acme/app", "number": 12, "passes": [
        {"n": 1, "summary": "ok", "findings": [{"id": "1.1", "title": "bug"}]}]}))
    _w(h.p("reviews", "Acme__app", "12.pass1.log"), "raw log\n")
    _w(h.p("reviews", "passes.json"), json.dumps({"passes": [{"id": "ps-1", "scope": "all", "title": "t"}]}))
    _w(h.p("reviews", "links.json"), json.dumps({"prs": {"Acme/app#12": ["Acme/app#13"]}, "sessions": {}}))
    _w(h.p("reviews", "jobs", "Acme__app__12.log"), "job log\n")
    _w(h.p("reviews", "snippets", "abc.json"), "{}")
    _w(h.p("config.json"), json.dumps({"linear": {"team": "ATO"}, "review": {"model": "opus"},
                                       "jira": {"api_token": "not-a-real-one"}}))
    _w(h.p("state", "prefs.json"), json.dumps({"catalog": [], "texts": {"x": "y"}, "defaults": {"commit": "ask"},
                                               "sessions": {}}))
    _w(h.p("state", "corrections.json"), json.dumps({"enabled": True, "items": [{"id": "c1", "said": "no"}]}))
    _w(h.p("overrides", "skills", "review", "SKILL.md"), "my edit\n")
    _w(h.p("feedback", "app-1234.json"), json.dumps({"f1": "accept"}))
    _w(h.p("state", "sessions.json"), json.dumps({"names": {SID: "my session", LOOSE: "loose"},
                                                  "folders": {"epic": [SID]}, "groups": ["epic"],
                                                  "labels": {SID: ["urgent"]}, "label_colors": {"urgent": "red"}}))
    _w(h.p("state", "studio-notes.json"), json.dumps({SID: {"notes": "remember", "checklist": {
        "title": "", "items": [{"id": "c1", "text": "a", "done": False, "by": "you", "at": ""}], "next": 2}}}))
    _w(h.p("sessions", "index.json"), json.dumps({SID: {"lfg": True, "rid": "app-1234", "mode": "default"}}))
    _w(h.p("todos.json"), json.dumps({"todos": [{"id": "t1", "text": "do it", "status": "open"}]}))
    _w(h.p("notifications.jsonl"), json.dumps({"id": "n1", "ts": "2026-12-01T00:00:00", "title": "one"}) + "\n" +
       json.dumps({"id": "n2", "ts": "2026-12-02T00:00:00", "title": "two"}) + "\n")
    _w(h.p("repos", "app-1234", "knowledge", "note.md"), "knowledge\n")
    # what must never go in
    _w(h.p("omnigraph", "tokens.json"), json.dumps({"act-reader": "r", "act-writer": "w"}))
    _w(h.p("omnigraph", "dev-graph", "server.log"), "log\n")
    _w(h.p("ui", "edit.key"), "key\n")
    _w(h.p("sonarqube", "credentials.json"), "{}")
    _w(h.p("headroom", "state.json"), "{}")
    _w(h.p("dictate", "state.json"), "{}")
    # sessions: one in the repo (with a subagent and a pasted token), one outside any repo
    proj = B.folder_for(repo)
    lines = [{"type": "user", "cwd": repo, "sessionId": SID, "message": {"content": "token " + GH_TOKEN}},
             {"type": "assistant", "cwd": repo, "message": {"content": "ok"}}]
    _w(os.path.join(proj, SID + ".jsonl"), "".join(json.dumps(x) + "\n" for x in lines))
    _w(os.path.join(proj, SID, "subagents", "agent-1.jsonl"), json.dumps({"cwd": repo, "x": 1}) + "\n")
    loose_dir = B.folder_for(os.path.join(h.root, "notes"))
    _w(os.path.join(loose_dir, LOOSE + ".jsonl"), json.dumps({"cwd": os.path.join(h.root, "notes")}) + "\n")
    # usage
    _w(h.p("state", "usage-index.json"), json.dumps({"v": S.USAGE_V, "files": {
        os.path.join(proj, SID + ".jsonl"): {"size": 1, "mtime": 1, "review": "", "session": SID,
                                            "days": {"2026-12-01": {"claude-opus-5-5": dict(
                                                dict.fromkeys(S.FIELDS, 0), input=10, output=5, usd=1.5)}}}}}))
    from lfgcore import hooks as H
    db = H.usage_db()
    db.execute("INSERT INTO usage VALUES (?,?,?,?,?,?,?,?,?)", (SID, "2026-12-01", "app-1234", "", "opus", 10, 5, 0, 0))
    db.commit()
    db.close()
    return repo


def _tree(base, skip=()):
    out = {}
    for dp, _d, fns in os.walk(base):
        for fn in fns:
            p = os.path.join(dp, fn)
            rel = os.path.relpath(p, base)
            if not any(rel.startswith(s) for s in skip):
                with open(p, "rb") as f:
                    out[rel] = f.read()
    return out


class Base(unittest.TestCase):
    def setUp(self):
        _load()
        self.tmp = tempfile.mkdtemp(prefix="lfg-bk-")
        self.a = Home(os.path.join(self.tmp, "old", "lee"))
        self.b = Home(os.path.join(self.tmp, "new", "lee"))
        self.out = os.path.join(self.tmp, "out")
        os.makedirs(self.out)
        self.graphs = FakeGraphs(_graph_data())
        with self.a:
            self.repo_a = _fill(self.a)
            self.res = B.make(sessions=[SID, LOOSE], dest_dir=self.out, graph_io=self.graphs, tabs={"prs": ["x"]})
        self.zip = self.res["path"]

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def new_repo(self):
        path = os.path.join(self.b.root, "code", "app")
        _git_repo(path, "https://github.com/acme/app")
        return path


class BackupTest(Base):
    def test_backup_has_manifest_and_hashes(self):
        z = zipfile.ZipFile(self.zip)
        m = json.loads(z.read("manifest.json"))
        self.assertEqual(m["format"], "lfg-backup")
        self.assertEqual(set(m["items"]), set(B.KEYS))
        self.assertTrue(os.path.basename(self.zip).startswith("LFG backup "))
        self.assertFalse(os.path.exists(self.zip + ".partial"))
        for arc in m["files"]:
            self.assertIn(arc, z.namelist())
        self.assertEqual(m["items"]["reviews"]["count"], 1)
        self.assertEqual(m["items"]["sessions"]["count"], 2)
        self.assertEqual(sorted(g["branch"] for g in m["graphs"] if g["graph"] == "dev-graph"),
                         ["main", "repo/app-1234"])  # not the per-worktree copy

    def test_no_secrets_in_zip(self):
        z = zipfile.ZipFile(self.zip)
        names = z.namelist()
        for bad in ("tokens.json", "edit.key", "sonarqube", "headroom", "dictate", "server.log", "plugin/"):
            self.assertFalse([n for n in names if bad in n], bad)
        from lfgcore import hooks as H
        for n in names:
            text = z.read(n).decode("utf-8", "replace")
            for kind, rx in H.SECRET_OUTPUT_RX:
                self.assertIsNone(rx.search(text), "%s in %s" % (kind, n))
        self.assertNotIn("api_token", z.read("lfg/config.json").decode())
        self.assertIn(B.MASK, z.read("claude/%s.jsonl" % SID).decode())
        self.assertEqual([x["file"] for x in self.res["masked"]], ["claude/%s.jsonl" % SID])

    def test_job_logs_left_out_by_default(self):
        names = zipfile.ZipFile(self.zip).namelist()
        self.assertFalse([n for n in names if n.endswith(".log")])
        self.assertFalse([n for n in names if "snippets" in n])
        with self.a:
            res = B.make(items=["reviews"], dest_dir=self.out, job_logs=True)
        names = zipfile.ZipFile(res["path"]).namelist()
        self.assertIn("lfg/reviews/Acme__app/12.pass1.log", names)
        self.assertIn("lfg/reviews/jobs/Acme__app__12.log", names)
        self.assertTrue(res["path"].endswith("(2).zip"))

    def test_folder_is_remembered(self):
        with self.a:
            self.assertEqual(B.default_folder(), os.path.join(self.a.root, "Downloads"))
            B.set_folder(self.out)
            self.assertEqual(B.default_folder(), self.out)
            with self.assertRaises(B.Invalid):
                B.set_folder(os.path.join(self.tmp, "nope"))


class RestoreTest(Base):
    def restore(self, **kw):
        with self.b:
            return B.restore(self.zip, graph_io=kw.pop("graph_io", self.graphs_b), **kw)

    def setUp(self):
        super().setUp()
        self.graphs_b = FakeGraphs({})
        # a new Mac doesn't have the old one's checkout: keep what it held, then remove it
        self.lfg_a = _tree(os.path.join(self.repo_a, ".lfg"))
        shutil.rmtree(self.repo_a)

    def test_round_trip_every_item_identical(self):
        repo_b = self.new_repo()
        res = self.restore()
        self.assertEqual(res["waiting"], [])
        self.assertEqual(res["kept"], 0)
        skip = ("omnigraph", "ui", "sonarqube", "headroom", "dictate", "enabled.json", "reviews/jobs",
                "reviews/snippets", "reviews/Acme__app/12.pass1.log", "state/usage-index.json", "state/usage-archive",
                "usage.db", "config.json", "state/version.json")
        before, after = _tree(self.a.lfg, skip), _tree(self.b.lfg, skip)
        self.assertEqual(sorted(before), sorted(after))
        for k in before:
            self.assertEqual(before[k], after[k], k)
        cfg = json.load(open(self.b.p("config.json")))
        self.assertEqual(cfg["linear"], {"team": "ATO"})
        self.assertEqual(cfg["jira"], {})  # its api_token was left out
        self.assertTrue(os.path.exists(os.path.join(self.b.root, ".claude", "lfg-preferences.md")))
        self.assertEqual(self.lfg_a, _tree(os.path.join(repo_b, ".lfg")))
        with self.b:
            db = sqlite3.connect(self.b.p("usage.db"))
            self.assertEqual(db.execute("SELECT count(1) FROM usage").fetchone()[0], 1)
            db.close()
        self.assertEqual({k: [r.get("id") if "type" in r else (r["from"], r["to"]) for r in rows]
                          for k, rows in self.graphs_b.data.items() if rows},
                         {("dev-graph", "main"): ["dec-a"],
                          ("dev-graph", "repo/app-1234"): ["dec-b", "lrn-c", ("lrn-c", "dec-b")],
                          ("second-brain", "main"): ["note-1"]})
        self.assertNotIn("embedding", self.graphs_b.data[("dev-graph", "repo/app-1234")][0]["data"])
        self.assertEqual(res["tabs"], {"prs": ["x"]})
        self.assertEqual(res["turn_on"], [{"name": "app", "path": os.path.realpath(repo_b)}])

    def test_session_moves_with_repo(self):
        repo_b = self.new_repo()
        self.restore()
        with self.b:
            path = os.path.join(B.folder_for(os.path.realpath(repo_b)), SID + ".jsonl")
            lines = [json.loads(x) for x in open(path)]
            self.assertEqual({x["cwd"] for x in lines}, {os.path.realpath(repo_b)})
            self.assertIn(B.MASK, lines[0]["message"]["content"])
            sub = os.path.join(B.folder_for(os.path.realpath(repo_b)), SID, "subagents", "agent-1.jsonl")
            self.assertEqual(json.loads(open(sub).read())["cwd"], os.path.realpath(repo_b))
            loose = os.path.join(B.folder_for(os.path.join(self.b.root, "notes")), LOOSE + ".jsonl")
            self.assertEqual(json.loads(open(loose).read())["cwd"], os.path.join(self.b.root, "notes"))
            # Studio reads it as a session of the repo on this Mac
            rows = {r["id"]: r for r in S.listing(scripted=True)["sessions"]}
            self.assertEqual(rows[SID]["repo"], "app")
            self.assertEqual(rows[SID]["name"], "my session")

    def test_usage_counts_archived_sessions(self):
        self.restore(items=["usage"])
        with self.b:
            u = S.usage(days=4000)
        self.assertEqual(sum(d["input"] for d in u["days"]), 10)

    def test_repo_not_cloned(self):
        res = self.restore()
        waits = {(w["item"], w["what"]) for w in res["waiting"]}
        self.assertIn(("repos", "app/.lfg (3 files)"), waits)
        self.assertIn(("sessions", "Session %s (in app)" % SID[:8]), waits)
        self.assertTrue(os.path.exists(self.b.p("reviews", "Acme__app", "12.json")))
        self.assertTrue(os.path.exists(self.b.p("repos", "app-1234", "knowledge", "note.md")))
        # then cloned somewhere LFG doesn't look: given by hand
        odd = os.path.join(self.tmp, "elsewhere", "my-app")
        _git_repo(odd, "git@github.com:acme/app.git")
        with self.b:
            pv = B.preview(self.zip, repo_paths={"app-1234": odd}, graph_io=self.graphs_b)
        self.assertEqual(pv["repos"][0]["found"], os.path.realpath(odd))
        res = self.restore(repo_paths={"app-1234": odd})
        self.assertEqual(res["waiting"], [])
        self.assertTrue(os.path.exists(os.path.join(odd, ".lfg", "docs", "GLOSSARY.md")))

    def test_other_users_folders_not_searched(self):
        _git_repo(self.repo_a, "git@github.com:Acme/app.git", "app-1234")  # the old path still exists here
        with self.b:
            pv = B.preview(self.zip, graph_io=self.graphs_b)
        self.assertEqual(pv["repos"][0]["found"], "")

    def test_graphs_wait_without_knowledge_set_up(self):
        with self.b:
            self.assertTrue(B.GraphIO().available("dev-graph"))
            self.assertFalse(os.path.exists(self.b.p("omnigraph", "tokens.json")))

    def test_wrong_repo_given_is_refused(self):
        other = os.path.join(self.tmp, "other")
        _git_repo(other, "git@github.com:acme/other.git")
        with self.b:
            pv = B.preview(self.zip, repo_paths={"app-1234": other}, graph_io=self.graphs_b)
        self.assertEqual(pv["repos"][0]["found"], "")
        self.assertIn("isn't app", pv["repos"][0]["why"])

    def test_clash_keep_and_take(self):
        self.new_repo()
        _w(self.b.p("todos.json"), json.dumps({"todos": [{"id": "t1", "text": "mine", "status": "open"},
                                                         {"id": "t9", "text": "only here", "status": "open"}]}))
        with self.b:
            pv = B.preview(self.zip, graph_io=self.graphs_b)
        todos = next(i for i in pv["items"] if i["key"] == "todos")
        self.assertEqual([c["id"] for c in todos["clashes"]], ["todos:/todos/t1/text"])
        self.restore(items=["todos"])
        self.assertEqual([t["text"] for t in json.load(open(self.b.p("todos.json")))["todos"]], ["mine", "only here"])
        self.restore(items=["todos"], choices={"todos:/todos/t1/text": "take"})
        self.assertEqual([t["text"] for t in json.load(open(self.b.p("todos.json")))["todos"]],
                         ["do it", "only here"])

    def test_data_already_present_is_kept(self):
        self.new_repo()
        _w(self.b.p("reviews", "Acme__app", "12.json"), json.dumps({"repo": "Acme/app", "number": 12, "passes": [
            {"n": 1, "summary": "ok", "findings": [{"id": "1.1", "title": "bug"}]}, {"n": 2, "summary": "later"}]}))
        _w(self.b.p("notifications.jsonl"), json.dumps({"id": "n3", "ts": "2026-12-03", "title": "new"}) + "\n")
        res = self.restore()
        self.assertEqual(len(json.load(open(self.b.p("reviews", "Acme__app", "12.json")))["passes"]), 2)
        ids = [json.loads(x)["id"] for x in open(self.b.p("notifications.jsonl"))]
        self.assertEqual(ids, ["n1", "n2", "n3"])
        self.assertEqual(res["kept"], 0)

    def test_session_carried_on_is_kept(self):
        repo_b = self.new_repo()
        self.restore()
        with self.b:
            path = os.path.join(B.folder_for(os.path.realpath(repo_b)), SID + ".jsonl")
        with open(path, "a") as f:
            f.write(json.dumps({"type": "user", "cwd": repo_b, "message": {"content": "carried on"}}) + "\n")
        grown = open(path).read()
        res = self.restore()
        self.assertEqual(open(path).read(), grown)
        self.assertEqual(res["kept"], 0)

    def test_restore_twice_changes_nothing(self):
        self.new_repo()
        self.restore()
        snap = _tree(self.b.root)
        res = self.restore()
        self.assertEqual(res["written"], 0)
        self.assertEqual(_tree(self.b.root), snap)
        self.assertEqual(len(self.graphs_b.loads), 3)

    def test_graphs_skipped_when_down(self):
        self.new_repo()
        res = self.restore(graph_io=FakeGraphs({}, down=True))
        self.assertEqual({w["item"] for w in res["waiting"]}, {"graphs"})
        self.assertTrue(os.path.exists(self.b.p("todos.json")))

    def test_graph_clash(self):
        self.new_repo()
        self.graphs_b.data[("second-brain", "main")] = [
            {"type": "Note", "id": "note-1", "data": {"slug": "note-1", "content": "edited here"}}]
        with self.b:
            pv = B.preview(self.zip, graph_io=self.graphs_b)
        g = next(i for i in pv["items"] if i["key"] == "graphs")
        self.assertEqual([c["id"] for c in g["clashes"]], ["graph:second-brain:main:Note/note-1"])
        self.restore()
        self.assertEqual(self.graphs_b.data[("second-brain", "main")][0]["data"]["content"], "edited here")

    def test_damaged_zip_refused(self):
        data = bytearray(open(self.zip, "rb").read())
        z = zipfile.ZipFile(self.zip)
        info = z.getinfo("lfg/todos.json")
        start = info.header_offset + 30 + len(info.filename) + len(info.extra)
        data[start + 2] ^= 0xFF
        bad = os.path.join(self.tmp, "bad.zip")
        open(bad, "wb").write(bytes(data))
        with self.b, self.assertRaises(B.Damaged):
            B.restore(bad, graph_io=self.graphs_b)
        self.assertFalse(os.path.exists(self.b.p("todos.json")))

    def test_half_copied_zip_refused(self):
        data = open(self.zip, "rb").read()
        half = os.path.join(self.tmp, "half.zip")
        open(half, "wb").write(data[: len(data) // 2])
        with self.b, self.assertRaises(B.Damaged):
            B.preview(half, graph_io=self.graphs_b)
        self.assertEqual(os.listdir(self.b.lfg), [])
        with self.b, self.assertRaises(B.Damaged):
            B.preview(os.path.join(self.tmp, "missing.zip"))


class CliTest(Base):
    def test_cli_backup_and_restore(self):
        from lfgcore import cli
        out = io.StringIO()
        with self.a, contextlib.redirect_stdout(out):
            cli.main(["backup", "--to", self.out, "--only", "todos,notifications", "--json"])
        path = json.loads(out.getvalue())["path"]
        self.assertEqual(sorted(json.loads(zipfile.ZipFile(path).read("manifest.json"))["items"]),
                         ["notifications", "todos"])
        out = io.StringIO()
        with self.b, contextlib.redirect_stdout(out):
            cli.main(["restore", path, "--preview", "--json"])
        self.assertEqual([i["key"] for i in json.loads(out.getvalue())["items"]], ["todos", "notifications"])
        self.assertFalse(os.path.exists(self.b.p("todos.json")))
        out = io.StringIO()
        with self.b, contextlib.redirect_stdout(out):
            cli.main(["restore", path, "--on-clash", "keep", "--json"])
        self.assertTrue(os.path.exists(self.b.p("todos.json")))


if __name__ == "__main__":
    unittest.main()
