"""Backup and restore (Settings → Backup and restore, `lfg backup`, `lfg restore`).

A backup is one zip on this Mac: PR reviews, dev-graph and second-brain as data (`omnigraph export`), each repo's
`.lfg/`, Studio extras, settings, usage history, todos, notifications and the Claude Code sessions picked. Nothing is
uploaded. Only the files named here go in (an allow list), and every one is checked: a secret-looking value is
replaced with MASK, a file the guard calls secret is left out. Never in it: Omnigraph tokens, the dashboard key,
SonarQube, Dictate, Headroom, the plugin, server logs.

Restore merges and never deletes: a file or key missing here is written, an identical one is left alone, one that
carried on past the backup is kept, and anything else is a clash the user decides (keep mine / use the backup's).
Repos are matched by `.lfg/repo-id` or their GitHub remote, never by path. Where things go is worked out from the
backup and this Mac's repos only, so a second restore finds everything identical and changes nothing.
"""
import datetime
import hashlib
import json
import os
import re
import sqlite3
import threading
import zipfile

from . import common as C

FORMAT = "lfg-backup"
VERSION = 1
MANIFEST = "manifest.json"
MASK = "[secret removed]"
ITEMS = [
    ("reviews", "PR reviews"),
    ("graphs", "dev-graph and second-brain"),
    ("repos", "Each repo's LFG folder (.lfg)"),
    ("studio", "Studio extras: groups, labels, names, notes, checklists, tabs"),
    ("settings", "Settings, Preferences, your rules, skill edits and corrections"),
    ("usage", "Usage history"),
    ("todos", "Todos"),
    ("notifications", "Notifications"),
    ("sessions", "Claude Code sessions"),
]
KEYS = [k for k, _ in ITEMS]
LABEL = dict(ITEMS)
GRAPHS = ("dev-graph", "second-brain")
SKIP_FIELDS = {"embedding"}  # vectors the graph makes itself; `load` doesn't take them
SETTINGS_FILES = ["config.json", "state/prefs.json", "state/corrections.json", "state/skill-groups.json",
                  "state/onboarding.json", "state/knowledge-tags.json"]
SETTINGS_DIRS = ["overrides", "feedback"]
STUDIO_FILES = ["state/sessions.json", "state/studio-notes.json", "sessions/index.json", "state/briefings/_done.json"]
SECRET_KEY = re.compile(r"(token|secret|passw(or)?d|api_?key|credential|private_?key)", re.I)
KEY_BLOCK = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|(?=\")|\Z)", re.S)
SEARCH_DIRS = ("code", "src", "projects", "dev", "Developer", "GitHub", "repos", "work", "")


class Damaged(Exception):
    """The file isn't a whole LFG backup (damaged, half-copied or not one at all). Nothing was written."""


class Invalid(ValueError):
    pass


# ------------------------------------------------------------------ paths

def projects_dir():
    return os.path.join(C.HOME, ".claude", "projects")


def folder_for(path):
    """Claude Code's transcript folder for a working directory (claudesess.folder_for, against today's HOME)."""
    return os.path.join(projects_dir(), re.sub(r"[^A-Za-z0-9]", "-", os.path.realpath(path)))


def default_folder():
    raw = C.read_json(C.lfg_path("config.json"), {}) or {}
    d = ((raw.get("backup") or {}).get("folder") or "").strip()
    return d if d and os.path.isdir(d) else os.path.join(C.HOME, "Downloads")


def set_folder(path):
    path = os.path.abspath(os.path.expanduser(str(path or "").strip()))
    if not os.path.isdir(path):
        raise Invalid("There is no folder %s" % path)
    raw = C.read_json(C.lfg_path("config.json"), {}) or {}
    raw.setdefault("backup", {})["folder"] = path
    C.ensure_dir(C.LFG_HOME)
    C.write_json(C.lfg_path("config.json"), raw)
    return path


def _file_name(folder, day=None):
    day = day or datetime.date.today().isoformat()
    base = os.path.join(folder, "LFG backup %s" % day)
    path, n = base + ".zip", 2
    while os.path.exists(path):
        path, n = "%s (%d).zip" % (base, n), n + 1
    return path


# ------------------------------------------------------------------ secrets

def _secret_rx():
    from . import hooks as H
    return H.SECRET_OUTPUT_RX


def mask(text):
    """(text with every secret-looking value replaced by MASK, sorted kinds found)."""
    kinds = set()
    if "PRIVATE KEY-----" in text:
        text, n = KEY_BLOCK.subn(MASK, text)
        if n:
            kinds.add("private-key")
    for name, rx in _secret_rx():
        text, n = rx.subn(MASK, text)
        if n:
            kinds.add(name)
    return text, sorted(kinds)


def secret_kinds(text):
    return sorted({n for n, rx in _secret_rx() if rx.search(text)} |
                  ({"private-key"} if KEY_BLOCK.search(text) else set()))


def _secret_path(path):
    from . import guard as G
    return G.is_secret_path(path)


def _drop_secret_keys(obj):
    if isinstance(obj, dict):
        return {k: _drop_secret_keys(v) for k, v in obj.items() if not SECRET_KEY.search(str(k))}
    if isinstance(obj, list):
        return [_drop_secret_keys(v) for v in obj]
    return obj


# ------------------------------------------------------------------ repos on this Mac

def _git(root, *args):
    cp = C.run(["git", "-C", root] + list(args), timeout=15)
    return cp.stdout.strip() if cp.returncode == 0 else ""


def norm_remote(url):
    url = (url or "").strip()
    m = re.search(r"github\.com[:/]+([^/\s]+/[^/\s]+?)(?:\.git)?/?$", url)
    return ("github.com/" + m.group(1)).lower() if m else url.lower().rstrip("/")


def repo_meta(root):
    rid = C.read_text(os.path.join(root, ".lfg", "repo-id")).strip() or C.repo_id(root)
    return {"id": rid, "name": os.path.basename(root.rstrip("/")), "path": root,
            "remote": norm_remote(_git(root, "remote", "get-url", "origin"))}


def known_roots():
    """Main checkouts LFG knows on this Mac: where it is on, and the repos it keeps graphs for. Sorted."""
    cands = list((C.read_json(C.lfg_path("enabled.json"), {}) or {}).get("repos") or {})
    gdir = C.lfg_path("graphs")
    if os.path.isdir(gdir):
        for rid in os.listdir(gdir):
            st = C.read_json(os.path.join(gdir, rid, "state.json"), {}) or {}
            if st.get("repo_root"):
                cands.append(st["repo_root"])
    out = {}
    for p in cands:  # the path as LFG recorded it (the form transcripts use), one per real folder
        if p and os.path.isdir(os.path.join(p, ".git")):
            out.setdefault(os.path.realpath(p), os.path.abspath(p))
    return sorted(out.values())


def _repo_of(cwd, roots):
    """(root, repo meta) for a session folder: the checkout or one of its `<repo>.worktrees/` folders."""
    for c, real in ((cwd, False), (os.path.realpath(cwd), True)):
        for r in sorted(roots, key=lambda x: -len(x["path"])):
            p = os.path.realpath(r["path"]) if real else r["path"]
            wt = os.path.join(os.path.dirname(p), os.path.basename(p) + ".worktrees")
            if c == p or c.startswith(p + "/") or c.startswith(wt + "/"):
                return r
    return None


class Finder:
    """Finds a backup's repos on this Mac by `.lfg/repo-id` or GitHub remote, never by path alone. The order the
    folders are tried in is fixed, so the same backup always lands in the same places."""

    def __init__(self, old_home, given=None):
        self.old_home, self.given = old_home or "", dict(given or {})
        self._meta = {}

    def meta(self, path):
        path = os.path.realpath(path)
        if path not in self._meta:
            self._meta[path] = repo_meta(path) if os.path.isdir(os.path.join(path, ".git")) else None
        return self._meta[path]

    def _home_mapped(self, p):
        if self.old_home and p.startswith(self.old_home.rstrip("/") + "/"):
            return C.HOME + p[len(self.old_home.rstrip("/")):]
        return p

    def candidates(self, repo):
        first = [repo.get("path") or "", self._home_mapped(repo.get("path") or "")]
        rest = set(known_roots())
        parents = {os.path.dirname(p) for p in first + list(rest) if p}
        parents |= {os.path.join(C.HOME, d) if d else C.HOME for d in SEARCH_DIRS}
        for par in parents:
            try:
                for n in os.listdir(par):
                    if not n.startswith(".") and os.path.isdir(os.path.join(par, n, ".git")):
                        rest.add(os.path.realpath(os.path.join(par, n)))
            except OSError:
                pass
        seen, out = set(), []
        home = os.path.realpath(C.HOME) + "/"
        for p in [x for x in first if x] + sorted(rest):
            # only this home folder's repos: another user's folders are never searched (a path given by hand is)
            if p not in seen and os.path.realpath(p).startswith(home):
                seen.add(p)
                out.append(p)
        return out

    def matches(self, repo, path):
        m = self.meta(path) if path and os.path.isdir(path) else None
        if not m:
            return False
        if C.read_text(os.path.join(path, ".lfg", "repo-id")).strip() == repo["id"]:
            return True
        return bool(repo.get("remote")) and m["remote"] == repo["remote"]

    def find(self, repo):
        """(path or "", why) for one backup repo."""
        given = self.given.get(repo["id"])
        if given:
            given = os.path.realpath(os.path.expanduser(given))
            if not os.path.isdir(os.path.join(given, ".git")):
                return "", "%s isn't a git checkout" % given
            if not self.matches(repo, given):
                return "", "%s isn't %s (another repo id and remote)" % (given, repo["name"])
            return given, ""
        for p in self.candidates(repo):
            if self.matches(repo, p):
                return os.path.realpath(p), ""
        return "", "not cloned on this Mac, or in a folder LFG didn't look in"


# ------------------------------------------------------------------ writing a backup

class _Writer:
    def __init__(self, path):
        self.path, self.tmp = path, path + ".partial"
        self.z = zipfile.ZipFile(self.tmp, "w", zipfile.ZIP_DEFLATED, allowZip64=True)
        self.files, self.masked, self.left_out = {}, [], []

    def add(self, arc, data, scan=True):
        if scan:
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                if secret_kinds(data.decode("latin-1")):
                    self.left_out.append({"file": arc, "why": "looks like it holds a secret"})
                    return False
            else:
                text, kinds = mask(text)
                if kinds:
                    self.masked.append({"file": arc, "kinds": kinds})
                    data = text.encode("utf-8")
        self.z.writestr(arc, data)
        self.files[arc] = {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
        return True

    def add_file(self, arc, path):
        if _secret_path(path):
            self.left_out.append({"file": arc, "why": "a secret file"})
            return False
        try:
            with open(path, "rb") as f:
                data = f.read()
        except OSError:
            return False
        return self.add(arc, data)

    def add_json(self, arc, obj):
        return self.add(arc, json.dumps(obj, indent=1, sort_keys=True).encode("utf-8"))

    def add_tree(self, arc_base, base, keep=None):
        n = 0
        for dp, dns, fns in os.walk(base):
            dns[:] = sorted(d for d in dns if not os.path.islink(os.path.join(dp, d)))
            for fn in sorted(fns):
                p = os.path.join(dp, fn)
                rel = os.path.relpath(p, base)
                if os.path.islink(p) or (keep and not keep(rel)):
                    continue
                n += bool(self.add_file(arc_base + "/" + rel.replace(os.sep, "/"), p))
        return n

    def finish(self, manifest):
        manifest["files"] = self.files
        manifest["masked"], manifest["left_out"] = self.masked, self.left_out
        self.z.writestr(MANIFEST, json.dumps(manifest, indent=1, sort_keys=True))
        self.z.close()
        os.replace(self.tmp, self.path)

    def abort(self):
        try:
            self.z.close()
        finally:
            if os.path.exists(self.tmp):
                os.remove(self.tmp)


def _bytes_of(files, prefix):
    return sum(v["size"] for k, v in files.items() if k.startswith(prefix))


def _sessions_found(ids):
    """{session id: transcript path} for the ids asked, newest copy when one shows up twice."""
    out, want = {}, set(ids)
    base = projects_dir()
    if not os.path.isdir(base):
        return out
    for proj in os.listdir(base):
        d = os.path.join(base, proj)
        if not os.path.isdir(d):
            continue
        for fn in os.listdir(d):
            if fn.endswith(".jsonl") and fn[:-6] in want:
                p = os.path.join(d, fn)
                if fn[:-6] not in out or os.path.getmtime(p) > os.path.getmtime(out[fn[:-6]]):
                    out[fn[:-6]] = p
    return out


def _transcript_cwd(path):
    try:
        with open(path, "rb") as f:
            for i, line in enumerate(f):
                if b'"cwd"' in line:
                    try:
                        cwd = json.loads(line).get("cwd")
                    except ValueError:
                        continue
                    if cwd:
                        return cwd
                if i > 400:
                    break
    except OSError:
        pass
    return ""


def _session_extras(d_sessions, d_notes, d_index, ids):
    """Only these sessions' entries in Studio's files (a ticked session brings its extras when the whole Studio item
    isn't ticked)."""
    ids = set(ids)
    s = d_sessions or {}
    groups = {g for g, members in (s.get("folders") or {}).items() if ids & set(members or [])}
    parents = s.get("group_parent") or {}
    for g in list(groups):
        while parents.get(g) and parents[g] not in groups:
            g = parents[g]
            groups.add(g)
    labels = {lb.lower() for i in ids for lb in (s.get("labels") or {}).get(i, [])}
    out = {
        "names": {k: v for k, v in (s.get("names") or {}).items() if k in ids},
        "labels": {k: v for k, v in (s.get("labels") or {}).items() if k in ids},
        "folders": {g: [x for x in m if x in ids] for g, m in (s.get("folders") or {}).items() if g in groups},
        "hidden": [x for x in s.get("hidden") or [] if x in ids],
        "starred": [x for x in s.get("starred") or [] if x in ids],
        "groups": [g for g in s.get("groups") or [] if g in groups],
        "group_parent": {k: v for k, v in parents.items() if k in groups},
        "label_colors": {k: v for k, v in (s.get("label_colors") or {}).items() if k in labels},
    }
    return ({k: v for k, v in out.items() if v}, {k: v for k, v in (d_notes or {}).items() if k in ids},
            {k: v for k, v in (d_index or {}).items() if k in ids})


def _graph_file(name, branch):
    return "graph/%s/%s.jsonl" % (name, branch.replace("/", "__"))


class GraphIO:
    """dev-graph and second-brain through the omnigraph CLI against this Mac's servers. Tests pass a fake."""

    def available(self, name):
        from . import omnigraph as OG
        try:
            if not OG._which("omnigraph"):
                return "Omnigraph isn't installed (the Knowledge feature is off)"
            if name not in (OG.cfg().get("graphs") or {}) or not os.path.exists(OG.root("tokens.json")):
                return "%s isn't set up on this Mac (Integrations → Knowledge graphs)" % name
            if not OG.ready(name):
                return "%s's server isn't running" % name
        except Exception as e:  # noqa: BLE001 - any failure means "not here", with the reason
            return str(e) or "Knowledge isn't set up"
        return None

    def _og(self, name, args, role="act-reader", data=None):
        from . import omnigraph as OG
        g = OG.cfg()["graphs"][name]
        env = {"OMNIGRAPH_BEARER_TOKEN": OG.tokens()[role], "OMNIGRAPH_TOKEN": ""}
        argv = [OG._which("omnigraph"), args[0], "--server", OG.url(name), "--graph", g["graph"]] + args[1:]
        cp = C.run(argv + (["--quiet"] if args[0] != "export" else []), timeout=600, env=env)
        if cp.returncode:
            raise RuntimeError("omnigraph %s: %s" % (args[0], (cp.stderr or cp.stdout).strip()[-400:]))
        return cp.stdout

    def branches(self, name):
        return json.loads(self._og(name, ["branch", "list", "--json"]) or "{}").get("branches", [])

    def export(self, name, branch):
        return [json.loads(x) for x in self._og(name, ["export", "--branch", branch]).splitlines() if x.strip()]

    def ensure_branch(self, name, branch):
        if name == "dev-graph":
            from . import teamknowledge as K
            K.ensure_branch(branch)
        else:
            self._og(name, ["branch", "create", branch], role="act-writer")

    def load(self, name, branch, rows):
        import tempfile
        fd, path = tempfile.mkstemp(suffix=".jsonl", prefix="lfg-restore-")
        try:
            with os.fdopen(fd, "w") as f:
                f.write("".join(json.dumps(r) + "\n" for r in rows))
            self._og(name, ["load", "--branch", branch, "--mode", "merge", "--data", path], role="act-writer")
        finally:
            os.remove(path)


def backup_branches(name, branches):
    """second-brain: main. dev-graph: main and each repo's branch, not the per-worktree copies (rebuilt from files)."""
    if name == "second-brain":
        return ["main"] if "main" in branches else []
    return sorted(b for b in branches if b == "main" or (b.startswith("repo/") and "--wt-" not in b))


def plan_backup():
    """What each item holds today, for the checkboxes: {items: [{key, label, count, bytes, note}]}."""
    L = C.lfg_path
    out = []

    def tree(base, keep=None):
        n = b = 0
        for dp, _dn, fns in os.walk(base):
            for fn in fns:
                rel = os.path.relpath(os.path.join(dp, fn), base)
                if keep and not keep(rel):
                    continue
                n += 1
                try:
                    b += os.path.getsize(os.path.join(dp, fn))
                except OSError:
                    pass
        return n, b
    rv, rvb = tree(L("reviews"), lambda r: "__" in r.split(os.sep)[0] and r.endswith(".json") and os.sep in r)
    logs, logb = tree(L("reviews"), lambda r: r.endswith(".log") and ("__" in r.split(os.sep)[0] or
                                                                      r.startswith("jobs" + os.sep)))
    out.append({"key": "reviews", "count": rv, "bytes": rvb, "note": "raw job logs: %d MB more" % (logb >> 20),
                "job_logs_bytes": logb})
    out.append({"key": "graphs", "count": None, "bytes": None, "note": ""})
    roots = known_roots()
    out.append({"key": "repos", "count": len(roots), "bytes": sum(tree(os.path.join(r, ".lfg"))[1] for r in roots),
                "note": ", ".join(os.path.basename(r) for r in roots)})
    out.append({"key": "studio", "count": len((C.read_json(L("state", "sessions.json"), {}) or {}).get("names") or {}),
                "bytes": sum(os.path.getsize(L(f)) for f in STUDIO_FILES if os.path.exists(L(f))), "note": ""})
    sb = sum(os.path.getsize(L(f)) for f in SETTINGS_FILES if os.path.exists(L(f))) + \
        sum(tree(L(d))[1] for d in SETTINGS_DIRS)
    out.append({"key": "settings", "count": None, "bytes": sb, "note": ""})
    ui = C.read_json(L("state", "usage-index.json"), {}) or {}
    out.append({"key": "usage", "count": len(ui.get("files") or {}), "bytes": None, "note": ""})
    out.append({"key": "todos", "count": len((C.read_json(L("todos.json"), {}) or {}).get("todos") or []),
                "bytes": None, "note": ""})
    notes = C.read_text(L("notifications.jsonl"))
    out.append({"key": "notifications", "count": len([x for x in notes.splitlines() if x.strip()]), "bytes": None,
                "note": ""})
    for it in out:
        it["label"] = LABEL[it["key"]]
    return {"items": out, "folder": default_folder()}


def session_choices():
    """Every Claude Code session for the picker, newest first: {id, title, repo, kind, updated, bytes, folder}."""
    from . import sessions as S
    rows = S.listing(scripted=True, with_path=True).get("sessions") or []
    out = []
    for r in rows:
        out.append({"id": r["id"], "title": r.get("name") or r.get("ai_title") or r.get("first", "")[:80],
                    "repo": r.get("repo") or "", "branch": r.get("branch") or "", "updated": r.get("modified") or "",
                    "bytes": r.get("size") or 0, "background": r.get("entrypoint") == "sdk-cli",
                    "group": r.get("group") or "", "labels": r.get("labels") or [], "ticket": r.get("ticket") or ""})
    return out


def make(items=None, sessions=(), dest_dir=None, job_logs=False, tabs=None, graph_io=None, progress=None,
         path=None):
    """Write a backup zip. `items`: keys from KEYS (default all but sessions); `sessions`: session ids. Returns
    {path, items, masked, left_out, notes}."""
    items = [k for k in (KEYS if items is None else items) if k in KEYS]
    sessions = [s for s in dict.fromkeys(sessions or []) if s]
    if sessions and "sessions" not in items:
        items.append("sessions")
    say = progress or (lambda *_a: None)
    folder = dest_dir or default_folder()
    if not os.path.isdir(folder):
        raise Invalid("There is no folder %s" % folder)
    path = path or _file_name(folder)
    w = _Writer(path)
    L = C.lfg_path
    notes, counts = [], {}
    roots = [repo_meta(r) for r in known_roots()]
    try:
        if "reviews" in items:
            say("PR reviews")
            n, base = 0, L("reviews")
            if os.path.isdir(base):
                for name in sorted(os.listdir(base)):
                    p = os.path.join(base, name)
                    if os.path.isdir(p) and "__" in name:
                        for fn in sorted(os.listdir(p)):
                            if fn.endswith(".json") or (job_logs and fn.endswith(".log")):
                                ok = w.add_file("lfg/reviews/%s/%s" % (name, fn), os.path.join(p, fn))
                                n += ok and fn.endswith(".json")
                    elif name in ("passes.json", "links.json"):
                        w.add_file("lfg/reviews/" + name, p)
                    elif name == "jobs" and job_logs:
                        w.add_tree("lfg/reviews/jobs", p, keep=lambda r: r.endswith(".log"))
            counts["reviews"] = n
        if "settings" in items:
            say("Settings")
            n = 0
            for f in SETTINGS_FILES:
                if not os.path.exists(L(f)):
                    continue
                if f == "config.json":
                    n += w.add_json("lfg/config.json", _drop_secret_keys(C.read_json(L(f), {}) or {}))
                else:
                    n += w.add_file("lfg/" + f, L(f))
            for d in SETTINGS_DIRS:
                if os.path.isdir(L(d)):
                    n += w.add_tree("lfg/" + d, L(d))
            counts["settings"] = n
        if "studio" in items:
            say("Studio extras")
            for f in STUDIO_FILES:
                if os.path.exists(L(f)):
                    w.add_file("lfg/" + f, L(f))
            if tabs:
                w.add_json("browser/tabs.json", tabs)
            counts["studio"] = len((C.read_json(L("state", "sessions.json"), {}) or {}).get("names") or {})
        elif sessions:
            ex = _session_extras(C.read_json(L("state", "sessions.json"), {}), C.read_json(L("state",
                                 "studio-notes.json"), {}), C.read_json(L("sessions", "index.json"), {}), sessions)
            for f, d in zip(STUDIO_FILES[:3], ex):
                if d:
                    w.add_json("lfg/" + f, d)
        if "usage" in items:
            say("Usage history")
            idx = C.read_json(L("state", "usage-index.json"), {}) or {}
            arch = C.read_json(L("state", "usage-archive.json"), {}) or {}
            base = projects_dir() + os.sep
            files = {}
            if arch.get("v") == idx.get("v"):
                files.update(arch.get("files") or {})
            for p, e in (idx.get("files") or {}).items():
                files[p[len(base):] if p.startswith(base) else p] = e
            w.add_json("usage/index.json", {"v": idx.get("v") or arch.get("v"), "files": files})
            if os.path.exists(L("usage.db")):
                db = sqlite3.connect(L("usage.db"))
                try:
                    dump = {t: [list(r) for r in db.execute("SELECT * FROM %s ORDER BY 1, 2" % t)]
                            for t in ("usage", "replies")}
                except sqlite3.Error:
                    dump = {}
                finally:
                    db.close()
                w.add_json("usage/db.json", dump)
            counts["usage"] = len(files)
        if "todos" in items and os.path.exists(L("todos.json")):
            w.add_file("lfg/todos.json", L("todos.json"))
            counts["todos"] = len((C.read_json(L("todos.json"), {}) or {}).get("todos") or [])
        if "notifications" in items and os.path.exists(L("notifications.jsonl")):
            w.add_file("lfg/notifications.jsonl", L("notifications.jsonl"))
            counts["notifications"] = len([x for x in C.read_text(L("notifications.jsonl")).splitlines() if x.strip()])
        if "repos" in items:
            say("Repo folders")
            for r in roots:
                if os.path.isdir(os.path.join(r["path"], ".lfg")):
                    w.add_tree("repo/%s/lfg" % r["id"], os.path.join(r["path"], ".lfg"))
            kbase = L("repos")
            if os.path.isdir(kbase):
                for rid in sorted(os.listdir(kbase)):
                    if os.path.isdir(os.path.join(kbase, rid, "knowledge")):
                        w.add_tree("repo/%s/knowledge" % rid, os.path.join(kbase, rid, "knowledge"))
            counts["repos"] = len(roots)
        graphs = []
        if "graphs" in items:
            gio = graph_io or GraphIO()
            for name in GRAPHS:
                say("Graph " + name)
                why = gio.available(name)
                if why:
                    notes.append("%s left out: %s" % (name, why))
                    continue
                for b in backup_branches(name, gio.branches(name)):
                    rows = gio.export(name, b)
                    arc = _graph_file(name, b)
                    w.add(arc, "".join(json.dumps(x, sort_keys=True) + "\n" for x in rows).encode("utf-8"))
                    graphs.append({"graph": name, "branch": b, "file": arc, "rows": len(rows)})
            counts["graphs"] = sum(g["rows"] for g in graphs)
        sess = []
        if sessions:
            say("Claude Code sessions")
            found = _sessions_found(sessions)
            for sid in sessions:
                p = found.get(sid)
                if not p:
                    notes.append("session %s not found on this Mac" % sid)
                    continue
                cwd = _transcript_cwd(p)
                arcs = []
                if w.add_file("claude/%s.jsonl" % sid, p):
                    arcs.append("claude/%s.jsonl" % sid)
                side = p[:-6]
                if os.path.isdir(side):
                    before = set(w.files)
                    w.add_tree("claude/" + sid, side)
                    arcs += sorted(set(w.files) - before)
                r = _repo_of(cwd, roots) if cwd else None
                sess.append({"id": sid, "cwd": cwd, "project": os.path.basename(os.path.dirname(p)),
                             "repo": r["id"] if r else "", "repo_path": r["path"] if r else "", "files": arcs})
            counts["sessions"] = len(sess)
        enabled = sorted((C.read_json(L("enabled.json"), {}) or {}).get("repos") or {})
        manifest = {"format": FORMAT, "version": VERSION, "made": C.now_iso(), "lfg_version": C.VERSION,
                    "home": C.HOME, "items": {}, "repos": roots, "sessions": sess, "graphs": graphs,
                    "enabled": [r["id"] for r in roots
                                if os.path.realpath(r["path"]) in {os.path.realpath(e) for e in enabled}],
                    "notes": notes, "job_logs": bool(job_logs)}
        prefix = {"reviews": "lfg/reviews/", "settings": ("lfg/config.json", "lfg/state/prefs", "lfg/overrides",
                                                          "lfg/feedback", "lfg/state/corr", "lfg/state/skill",
                                                          "lfg/state/onb", "lfg/state/know"),
                  "studio": ("lfg/state/sessions.json", "lfg/state/studio-notes", "lfg/sessions/", "lfg/state/brief",
                             "browser/"),
                  "usage": "usage/", "todos": "lfg/todos", "notifications": "lfg/notif", "repos": "repo/",
                  "graphs": "graph/", "sessions": "claude/"}
        for k in items:
            pre = prefix[k] if isinstance(prefix[k], tuple) else (prefix[k],)
            manifest["items"][k] = {"count": counts.get(k, 0),
                                    "bytes": sum(_bytes_of(w.files, p) for p in pre)}
        say("Finishing")
        w.finish(manifest)
    except BaseException:
        w.abort()
        raise
    return {"path": path, "items": manifest["items"], "masked": w.masked, "left_out": w.left_out, "notes": notes,
            "bytes": os.path.getsize(path)}


# ------------------------------------------------------------------ reading a backup

class Backup:
    def __init__(self, path):
        self.path = os.path.abspath(os.path.expanduser(str(path or "")))
        if not os.path.isfile(self.path):
            raise Damaged("There is no file %s" % self.path)
        try:
            self.z = zipfile.ZipFile(self.path)
            names = set(self.z.namelist())
            if MANIFEST not in names:
                raise Damaged("This isn't a whole LFG backup: it has no list of contents (it may be half-copied).")
            self.m = json.loads(self.z.read(MANIFEST))
        except (zipfile.BadZipFile, ValueError, OSError, EOFError) as e:
            raise Damaged("This file is damaged or half-copied (%s). Nothing was restored." % e) from e
        if self.m.get("format") != FORMAT:
            raise Damaged("This isn't an LFG backup.")
        if int(self.m.get("version") or 0) > VERSION:
            raise Damaged("This backup was made by a newer LFG. Update LFG, then restore it.")
        for arc, info in sorted((self.m.get("files") or {}).items()):
            if arc not in names:
                raise Damaged("This backup is missing %s (half-copied?). Nothing was restored." % arc)
            try:
                data = self.z.read(arc)
            except (zipfile.BadZipFile, OSError, EOFError, ValueError) as e:
                raise Damaged("This backup is damaged at %s (%s). Nothing was restored." % (arc, e)) from e
            if hashlib.sha256(data).hexdigest() != info.get("sha256"):
                raise Damaged("This backup is damaged: %s doesn't match what was written. Nothing was restored."
                              % arc)

    def has(self, arc):
        return arc in (self.m.get("files") or {})

    def read(self, arc):
        return self.z.read(arc)

    def json(self, arc, default=None):
        return json.loads(self.read(arc)) if self.has(arc) else default

    def under(self, prefix):
        return sorted(a for a in (self.m.get("files") or {}) if a.startswith(prefix))

    def close(self):
        self.z.close()


# ------------------------------------------------------------------ merging

def _short(v, n=90):
    s = v if isinstance(v, str) else json.dumps(v, sort_keys=True)
    return s if len(s) <= n else s[:n - 1] + "…"


def merge_json(mine, theirs, choices, cid, clashes, path=""):
    """Merge `theirs` into `mine` (never removing anything). Returns (merged, adds). A value both have that differs
    is a clash {id, where, mine, theirs}, decided by choices[id] ("take" = the backup's; default keep)."""
    if isinstance(mine, dict) and isinstance(theirs, dict):
        out, adds = dict(mine), 0
        for k, v in theirs.items():
            if k not in mine:
                out[k] = v
                adds += 1
            elif mine[k] != v:
                out[k], a = merge_json(mine[k], v, choices, cid, clashes, path + "/" + str(k))
                adds += a
        return out, adds
    if isinstance(mine, list) and isinstance(theirs, list):
        if all(isinstance(x, dict) and "id" in x for x in mine + theirs) and (mine or theirs):
            out, adds, at = list(mine), 0, {x["id"]: i for i, x in enumerate(mine)}
            for x in theirs:
                if x["id"] not in at:
                    out.append(x)
                    adds += 1
                elif out[at[x["id"]]] != x:
                    i = at[x["id"]]
                    out[i], a = merge_json(out[i], x, choices, cid, clashes, "%s/%s" % (path, x["id"]))
                    adds += a
            return out, adds
        out = list(mine)
        new = [x for x in theirs if x not in mine]
        return out + new, len(new)
    if mine == theirs:
        return mine, 0
    key = "%s:%s" % (cid, path or "/")
    clashes.append({"id": key, "where": path or "(whole file)", "mine": _short(mine), "theirs": _short(theirs)})
    if choices.get(key) == "take":
        return theirs, 1
    return mine, 0


class Change:
    """One thing restore would do: write a file, merge a store, load a graph branch, or wait (repo not here)."""

    def __init__(self, item, target, label, adds=0, clashes=None, wait="", apply=None, same=False):
        self.item, self.target, self.label = item, target, label
        self.adds, self.clashes, self.wait, self.apply, self.same = adds, clashes or [], wait, apply, same

    def view(self):
        return {"item": self.item, "target": self.target, "label": self.label, "adds": self.adds,
                "clashes": self.clashes, "wait": self.wait, "same": self.same}


def _write_bytes(path, data, mode=0o600):
    C.ensure_dir(os.path.dirname(path))
    tmp = path + ".lfg-restore"
    with open(tmp, "wb") as f:
        f.write(data)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def _file_change(item, target, label, data, cid):
    """A whole file: missing → write; same → nothing; one carried on past the other → keep the longer; else clash."""
    try:
        with open(target, "rb") as f:
            mine = f.read()
    except OSError:
        mine = None
    if mine is None:
        return Change(item, target, label, adds=1, apply=lambda ch: _write_bytes(target, data))
    if mine == data or mine.startswith(data):
        return Change(item, target, label, same=True)
    if data.startswith(mine):
        return Change(item, target, label, adds=1, apply=lambda ch: _write_bytes(target, data))
    clash = {"id": cid, "where": "(whole file)", "mine": "%d bytes here" % len(mine),
             "theirs": "%d bytes in the backup" % len(data)}
    return Change(item, target, label, clashes=[clash],
                  apply=lambda ch: _write_bytes(target, data) if ch.get(cid) == "take" else None)


def _json_change(item, target, label, raw, cid, after=None):
    """A JSON store merged key by key (merge_json). `raw`: the backup's bytes, written as they are when this Mac has
    no such file."""
    theirs = json.loads(raw) if isinstance(raw, (bytes, str)) else raw
    raw = raw if isinstance(raw, bytes) else json.dumps(theirs, indent=1, sort_keys=True).encode("utf-8")
    mine = C.read_json(target, None) if os.path.exists(target) else None
    if mine is None:
        def write_new(ch):
            _write_bytes(target, raw)
            if after:
                after()
        return Change(item, target, label, adds=1, apply=write_new)
    probe = []
    _m, adds = merge_json(mine, theirs, {}, cid, probe)
    if not adds and not probe:
        return Change(item, target, label, same=True)

    def apply(ch):
        merged, _a = merge_json(C.read_json(target, {}), theirs, ch, cid, [])
        if merged != C.read_json(target, None):
            C.write_json(target, merged)
            if after:
                after()
    return Change(item, target, label, adds=adds, clashes=probe, apply=apply)


def _review_change(target, label, data, cid):
    """A PR review record: the copy holding every pass of the other wins quietly; else a clash."""
    try:
        theirs = json.loads(data)
    except ValueError:
        return _file_change("reviews", target, label, data, cid)
    mine = C.read_json(target, None) if os.path.exists(target) else None
    if mine is None:
        return Change("reviews", target, label, adds=1, apply=lambda ch: _write_bytes(target, data))
    if mine == theirs:
        return Change("reviews", target, label, same=True)
    mp = {p.get("n"): p for p in mine.get("passes") or []}
    tp = {p.get("n"): p for p in theirs.get("passes") or []}
    if all(mp.get(n) == p for n, p in tp.items()):
        return Change("reviews", target, label, same=True)  # this Mac has every pass the backup has, and more
    if all(tp.get(n) == p for n, p in mp.items()):
        return Change("reviews", target, label, adds=1, apply=lambda ch: _write_bytes(target, data))
    return _file_change("reviews", target, label, data, cid)


def _notifications_change(target, data):
    mine_lines = [x for x in C.read_text(target).splitlines() if x.strip()]

    def ids(lines):
        out = {}
        for x in lines:
            try:
                out[json.loads(x).get("id") or x] = x
            except ValueError:
                out[x] = x
        return out
    have, theirs = ids(mine_lines), ids([x for x in data.decode("utf-8").splitlines() if x.strip()])
    new = [v for k, v in theirs.items() if k not in have]
    if not new:
        return Change("notifications", target, "Notifications", same=True)

    def apply(ch):
        cur = [x for x in C.read_text(target).splitlines() if x.strip()]
        known = ids(cur)
        add = [v for k, v in theirs.items() if k not in known]

        def ts(x):
            try:
                return json.loads(x).get("ts") or ""
            except ValueError:
                return ""
        _write_bytes(target, ("\n".join(sorted(cur + add, key=ts)) + "\n").encode("utf-8"))
    return Change("notifications", target, "Notifications", adds=len(new), apply=apply)


def _usage_changes(bk):
    out = []
    idx = bk.json("usage/index.json")
    if idx:
        target = C.lfg_path("state", "usage-archive.json")
        out.append(_json_change("usage", target, "Usage history (per day, per session)",
                                {"v": idx.get("v"), "files": idx.get("files") or {}}, "usage:archive"))
    dump = bk.json("usage/db.json")
    if dump:
        path = C.lfg_path("usage.db")
        rows = dump.get("usage") or []
        rep = dump.get("replies") or []

        def pending():
            if not os.path.exists(path):
                return len(rows), len(rep)
            db = sqlite3.connect(path)
            try:
                have = {(r[0], r[4]): sum(x or 0 for x in r[5:9]) for r in db.execute("SELECT * FROM usage")}
                hp = {r[0] for r in db.execute("SELECT prompt FROM replies")}
            except sqlite3.Error:
                have, hp = {}, set()
            finally:
                db.close()
            u = [r for r in rows if (r[0], r[4]) not in have or sum(x or 0 for x in r[5:9]) > have[(r[0], r[4])]]
            return len(u), len([r for r in rep if r[0] not in hp])
        nu, nr = pending()

        def apply(ch):
            from . import hooks as H
            C.ensure_dir(C.LFG_HOME)
            db = H.usage_db()
            try:
                have = {(r[0], r[4]): sum(x or 0 for x in r[5:9]) for r in db.execute("SELECT * FROM usage")}
                for r in rows:
                    if (r[0], r[4]) not in have or sum(x or 0 for x in r[5:9]) > have[(r[0], r[4])]:
                        db.execute("INSERT OR REPLACE INTO usage VALUES (?,?,?,?,?,?,?,?,?)", r)
                for r in rep:
                    db.execute("INSERT OR IGNORE INTO replies VALUES (?,?,?,?,?,?)", r)
                db.commit()
            finally:
                db.close()
        if nu or nr:
            out.append(Change("usage", path, "Usage per session (usage.db)", adds=nu + nr, apply=apply))
        else:
            out.append(Change("usage", path, "Usage per session (usage.db)", same=True))
    return out


def _clean_row(row):
    if "edge" in row:
        out = {"edge": row["edge"], "from": row["from"], "to": row["to"]}
        data = {k: v for k, v in (row.get("data") or {}).items() if v is not None}
        if data:
            out["data"] = data
        return out
    return {"type": row["type"], "data": {k: v for k, v in (row.get("data") or {}).items()
                                          if v is not None and k not in SKIP_FIELDS}}


def _graph_changes(bk, gio):
    out = []
    by_graph = {}
    for g in bk.m.get("graphs") or []:
        by_graph.setdefault(g["graph"], []).append(g)
    for name, entries in by_graph.items():
        why = gio.available(name)
        if why:
            for g in entries:
                out.append(Change("graphs", "%s %s" % (name, g["branch"]), "%s, %s" % (name, g["branch"]),
                                  wait=why))
            continue
        present = set(gio.branches(name))
        for g in entries:
            rows = [json.loads(x) for x in bk.read(g["file"]).decode("utf-8").splitlines() if x.strip()]
            out.append(_branch_change(gio, name, g["branch"], rows, g["branch"] in present))
    return out


def _branch_change(gio, name, branch, rows, exists):
    label = "%s, %s" % (name, branch)
    cid = "graph:%s:%s" % (name, branch)
    local = gio.export(name, branch) if exists else []
    nodes = {(r["type"], r["id"]): _clean_row(r) for r in local if "type" in r}
    edges = {(r["edge"], r["from"], r["to"]) for r in local if "edge" in r}
    new, clashes, clash_rows, new_edges = [], [], {}, []
    for r in rows:
        if "type" in r:
            k, c = (r["type"], r["id"]), _clean_row(r)
            if k not in nodes:
                new.append(c)
            elif nodes[k] != c:
                key = "%s:%s/%s" % (cid, r["type"], r["id"])
                clashes.append({"id": key, "where": "%s %s" % (r["type"], r["id"]),
                                "mine": _short(nodes[k]["data"]), "theirs": _short(c["data"])})
                clash_rows[key] = c
        elif (r["edge"], r["from"], r["to"]) not in edges:
            new_edges.append(_clean_row(r))
    if not new and not clashes and not new_edges and exists:
        return Change("graphs", label, label, same=True)

    def apply(ch):
        if not exists and branch not in set(gio.branches(name)):
            gio.ensure_branch(name, branch)
        load = new + [r for k, r in sorted(clash_rows.items()) if ch.get(k) == "take"] + new_edges
        if load:
            gio.load(name, branch, load)
    return Change("graphs", label, label, adds=len(new) + len(new_edges) or (0 if exists else 1),
                  clashes=clashes, apply=apply)


def _rewrite_cwd(data, pairs):
    """The transcript with every `cwd` under an old path moved to the new one; other lines byte for byte."""
    if not pairs:
        return data
    lines = data.split(b"\n")
    for i, line in enumerate(lines):
        if b'"cwd"' not in line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        cwd = obj.get("cwd") if isinstance(obj, dict) else None
        if not isinstance(cwd, str):
            continue
        for old, new in pairs:
            if cwd == old or cwd.startswith(old + "/"):
                obj["cwd"] = new + cwd[len(old):]
                lines[i] = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                break
    return b"\n".join(lines)


def _move_pairs(old_root, new_root):
    out = [(old_root, new_root)]
    ow = os.path.join(os.path.dirname(old_root), os.path.basename(old_root) + ".worktrees")
    nw = os.path.join(os.path.dirname(new_root), os.path.basename(new_root) + ".worktrees")
    out.insert(0, (ow, nw))
    return [(o, n) for o, n in out if o != n]


def plan(bk, items=None, repo_paths=None, graph_io=None):
    """Every Change restoring `items` would make, nothing written. Also {repos: [...]}, the repos found or not."""
    have = list((bk.m.get("items") or {}).keys())
    items = [k for k in (have if items is None else items) if k in have]
    L = C.lfg_path
    changes = []
    finder = Finder(bk.m.get("home"), repo_paths)
    repos = []
    where = {}
    for r in bk.m.get("repos") or []:
        path, why = finder.find(r)
        where[r["id"]] = path
        repos.append(dict(r, found=path, why=why, old_path=r.get("path")))
    if "reviews" in items:
        for arc in bk.under("lfg/reviews/"):
            rel = arc[len("lfg/"):]
            target = L(*rel.split("/"))
            label = "Review " + rel[len("reviews/"):]
            if rel in ("reviews/passes.json", "reviews/links.json"):
                changes.append(_json_change("reviews", target, label, bk.read(arc), "reviews:" + rel))
            elif arc.endswith(".json"):
                changes.append(_review_change(target, label, bk.read(arc), "reviews:" + rel))
            else:
                changes.append(_file_change("reviews", target, label, bk.read(arc), "reviews:" + rel))
    if "settings" in items:
        from . import prefs as P
        for arc in bk.under("lfg/"):
            rel = arc[len("lfg/"):]
            if not (rel in SETTINGS_FILES or rel.split("/")[0] in SETTINGS_DIRS):
                continue
            target = L(*rel.split("/"))
            if rel.endswith(".json"):
                after = (lambda: P.write_defaults_file()) if rel == "state/prefs.json" else None
                changes.append(_json_change("settings", target, rel, bk.read(arc), "settings:" + rel, after=after))
            else:
                changes.append(_file_change("settings", target, rel, bk.read(arc), "settings:" + rel))
    if "studio" in items or "sessions" in items:
        for rel in STUDIO_FILES:
            if bk.has("lfg/" + rel):
                changes.append(_json_change("studio" if "studio" in items else "sessions", L(*rel.split("/")), rel,
                                            bk.read("lfg/" + rel), "studio:" + rel))
    if "usage" in items:
        changes += _usage_changes(bk)
    if "todos" in items and bk.has("lfg/todos.json"):
        changes.append(_json_change("todos", L("todos.json"), "Todos", bk.read("lfg/todos.json"), "todos"))
    if "notifications" in items and bk.has("lfg/notifications.jsonl"):
        changes.append(_notifications_change(L("notifications.jsonl"), bk.read("lfg/notifications.jsonl")))
    if "repos" in items:
        for r in repos:
            arcs = bk.under("repo/%s/lfg/" % r["id"])
            if not arcs:
                continue
            if not r["found"]:
                changes.append(Change("repos", r["name"], "%s/.lfg (%d files)" % (r["name"], len(arcs)),
                                      wait=r["why"]))
                continue
            for arc in arcs:
                rel = arc[len("repo/%s/lfg/" % r["id"]):]
                changes.append(_file_change("repos", os.path.join(r["found"], ".lfg", rel),
                                            "%s/.lfg/%s" % (r["name"], rel), bk.read(arc),
                                            "repos:%s:%s" % (r["id"], rel)))
        for arc in bk.under("repo/"):
            parts = arc.split("/")
            if len(parts) > 3 and parts[2] == "knowledge":
                rel = "/".join(parts[3:])
                changes.append(_file_change("repos", L("repos", parts[1], "knowledge", *rel.split("/")),
                                            "knowledge %s/%s" % (parts[1], rel), bk.read(arc),
                                            "knowledge:%s:%s" % (parts[1], rel)))
    if "graphs" in items:
        changes += _graph_changes(bk, graph_io or GraphIO())
    if "sessions" in items:
        old_home = (bk.m.get("home") or "").rstrip("/")
        moves = []
        for r in repos:
            if r["found"] and r.get("old_path"):
                moves += _move_pairs(r["old_path"], r["found"])
        if old_home and old_home != C.HOME:
            moves.append((old_home, C.HOME))
        moves.sort(key=lambda p: -len(p[0]))
        for s in bk.m.get("sessions") or []:
            title = s["id"][:8]
            if s.get("repo") and not where.get(s["repo"]):
                name = next((r["name"] for r in repos if r["id"] == s["repo"]), s["repo"])
                changes.append(Change("sessions", s["id"], "Session %s (in %s)" % (title, name),
                                      wait="its repo %s isn't on this Mac yet" % name))
                continue
            cwd = s.get("cwd") or ""
            new_cwd = cwd
            for o, n in moves:
                if cwd == o or cwd.startswith(o + "/"):
                    new_cwd = n + cwd[len(o):]
                    break
            folder = folder_for(new_cwd) if new_cwd else os.path.join(projects_dir(), s.get("project") or "-")
            pairs = moves if new_cwd != cwd else []
            for arc in s.get("files") or []:
                rel = arc[len("claude/"):]
                data = bk.read(arc)
                if arc.endswith(".jsonl"):
                    data = _rewrite_cwd(data, pairs)
                changes.append(_file_change("sessions", os.path.join(folder, *rel.split("/")),
                                            "Session %s: %s" % (title, rel), data, "session:%s:%s" % (s["id"], rel)))
    return changes, repos


def preview(path, items=None, repo_paths=None, graph_io=None):
    """What a restore would change, nothing written: {made, home, items: [...], repos, notes, tabs}."""
    bk = Backup(path)
    try:
        changes, repos = plan(bk, items, repo_paths, graph_io)
        return _summary(bk, changes, repos)
    finally:
        bk.close()


def _summary(bk, changes, repos):
    by = {}
    for c in changes:
        it = by.setdefault(c.item, {"key": c.item, "label": LABEL.get(c.item, c.item), "add": 0, "same": 0,
                                    "clashes": [], "waiting": [], "changes": []})
        if c.wait:
            it["waiting"].append({"what": c.label, "why": c.wait})
        elif c.same:
            it["same"] += 1
        else:
            it["add"] += 1 if c.adds else 0
            it["changes"].append(c.label) if c.adds and len(it["changes"]) < 200 else None
        for x in c.clashes:
            it["clashes"].append(dict(x, what=c.label))
    m = bk.m
    items = []
    for k in KEYS:
        if k in (m.get("items") or {}):
            it = by.get(k) or {"key": k, "label": LABEL[k], "add": 0, "same": 0, "clashes": [], "waiting": [],
                               "changes": []}
            it["count"] = m["items"][k].get("count")
            it["bytes"] = m["items"][k].get("bytes")
            items.append(it)
    return {"path": bk.path, "made": m.get("made"), "home": m.get("home"), "lfg_version": m.get("lfg_version"),
            "items": items, "repos": [{k: r.get(k) for k in ("id", "name", "remote", "old_path", "found", "why")}
                                      for r in repos],
            "notes": m.get("notes") or [], "masked": len(m.get("masked") or []),
            "tabs": bool(bk.has("browser/tabs.json")),
            "sessions": [{"id": s["id"], "repo": s.get("repo"), "cwd": s.get("cwd")} for s in m.get("sessions") or []]}


def restore(path, items=None, choices=None, repo_paths=None, on_clash="keep", graph_io=None, progress=None):
    """Restore a backup: every change that adds something is written, a clash follows choices[id] (else on_clash).
    Returns {written, same, kept, took, waiting, turn_on, tabs, notes}."""
    if on_clash not in ("keep", "take"):
        raise Invalid("on_clash is keep or take")
    say = progress or (lambda *_a: None)
    bk = Backup(path)
    try:
        changes, repos = plan(bk, items, repo_paths, graph_io)
        ch = {}
        for c in changes:
            for x in c.clashes:
                ch[x["id"]] = (choices or {}).get(x["id"]) or on_clash
        res = {"written": 0, "same": 0, "kept": 0, "took": 0, "waiting": [], "failed": [],
               "notes": bk.m.get("notes") or []}
        for i, c in enumerate(changes):
            if c.wait:
                res["waiting"].append({"item": c.item, "what": c.label, "why": c.wait})
                continue
            if c.same:
                res["same"] += 1
                continue
            took = [x for x in c.clashes if ch.get(x["id"]) == "take"]
            res["kept"] += len(c.clashes) - len(took)
            res["took"] += len(took)
            if c.adds or took:
                if i % 25 == 0:
                    say(c.label, i / max(1, len(changes)))
                try:
                    c.apply(ch)
                except (RuntimeError, OSError, sqlite3.Error) as e:  # one failure doesn't stop the rest
                    res["failed"].append({"item": c.item, "what": c.label, "why": str(e)[-300:]})
                    continue
                res["written"] += 1
        enabled = set((C.read_json(C.lfg_path("enabled.json"), {}) or {}).get("repos") or {})
        on = set(bk.m.get("enabled") or [])
        res["turn_on"] = [{"name": r["name"], "path": r["found"]} for r in repos
                          if r["id"] in on and r["found"] and
                          os.path.realpath(r["found"]) not in {os.path.realpath(e) for e in enabled}]
        tabs = bk.json("browser/tabs.json") if (items is None or "studio" in items) else None
        res["tabs"] = tabs
        return res
    finally:
        bk.close()


# ------------------------------------------------------------------ dashboard jobs

JOBS = {}
_LOCK = threading.Lock()


def start(kind, fn, **kw):
    """Run backup or restore in the background for the dashboard; one of each at a time."""
    with _LOCK:
        cur = JOBS.get(kind)
        if cur and cur.get("running"):
            raise Invalid("A %s is already running" % kind)
        job = JOBS[kind] = {"running": True, "step": "Starting", "frac": 0, "result": None, "error": None,
                            "started": C.now_iso()}

    def progress(step, frac=None):
        job["step"] = step
        if frac is not None:
            job["frac"] = frac

    def run():
        try:
            job["result"] = fn(progress=progress, **kw)
        except (Damaged, Invalid, RuntimeError, OSError, ValueError) as e:
            job["error"] = str(e)
        except Exception as e:  # noqa: BLE001 - shown on the page rather than lost in a thread
            job["error"] = "%s: %s" % (type(e).__name__, e)
        finally:
            job["running"] = False
            job["step"] = "Done" if not job["error"] else "Failed"
    threading.Thread(target=run, daemon=True).start()
    return dict(job)


def job(kind):
    return dict(JOBS.get(kind) or {"running": False, "result": None, "error": None})


def pick(kind, start_in=None):
    """A macOS Finder dialog for a folder ("folder") or a backup zip ("file"). Returns the path, or "" if cancelled."""
    import subprocess
    import sys
    if sys.platform != "darwin" or not C.which("osascript"):
        raise Invalid("Type the path instead: this isn't a Mac")
    where = start_in or default_folder()
    if kind == "folder":
        script = ('POSIX path of (choose folder with prompt "Where should LFG save backups?" '
                  'default location (POSIX file "%s"))' % where.replace('"', ''))
    else:
        script = ('POSIX path of (choose file with prompt "Pick an LFG backup" of type {"zip", "public.zip-archive"} '
                  'default location (POSIX file "%s"))' % where.replace('"', ''))
    cp = subprocess.run(["/usr/bin/osascript", "-e", script], capture_output=True, text=True, timeout=600)
    return cp.stdout.strip() if cp.returncode == 0 else ""
