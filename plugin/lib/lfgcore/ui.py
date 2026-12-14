"""`lfg ui`: the LFG dashboard on 127.0.0.1.

One place for everything LFG knows about a repo: runs, the Linear mirror, reviews, security, both code
graphs, generated docs/playbooks, dev-graph, second-brain, token usage (incl. Headroom), tool health, the Claude Code
settings that matter for LFG and every skill Claude Code loads (control.py).
Data comes from dash.py; the page is ui_assets/ (no external resources). Serves files only from ~/.lfg,
never from the repo, never secrets. Changes (settings, todos, reviews...) are POSTs that only the dashboard's own
page can send: Host and Origin must be this dashboard on 127.0.0.1/localhost, with its X-LFG header (which no other
site can add without a CORS preflight this server never grants) and a JSON body. Author: Varun Singh.
"""
import concurrent.futures
import glob
import gzip
import html
import hmac
import http.server
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.parse
import webbrowser

from . import common as C
from . import dash
from . import settings as S

ASSETS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui_assets")


def build_id():
    """Which version of the dashboard's own files is installed: a short fingerprint of index.html, app.js and app.css.
    Each page carries the one it loaded (meta lfg-build); a tab whose differs from the server's reloads itself, so a
    tab left open across an Update doesn't keep running the old script."""
    import hashlib
    h = hashlib.sha1()
    for name in ("index.html", "app.js", "app.css"):
        try:
            with open(os.path.join(ASSETS, name), "rb") as fh:
                h.update(fh.read())
        except OSError:
            pass
    return h.hexdigest()[:12]
ASSET_TYPES = {"html": "text/html", "js": "text/javascript", "css": "text/css", "svg": "image/svg+xml"}

# The dashboard itself loads nothing from outside 127.0.0.1.
PAGE_CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
            "media-src 'self' https://github.com https://github-production-user-asset-6210df.s3.amazonaws.com; "
            "connect-src 'self'; frame-src 'self'; object-src 'none'; base-uri 'none'; form-action 'none'; "
            "frame-ancestors 'none'")
# Tool-generated views (graphify graph/call-flow, code-review-graph graph) pull their chart libraries from
# these CDNs. They may load scripts from there, but cannot send data anywhere: no fetch/XHR/beacons, no
# images from other hosts, no forms, and they only render inside the dashboard.
STATIC_CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline' 'unsafe-eval' https://unpkg.com "
              "https://cdn.jsdelivr.net https://d3js.org; style-src 'self' 'unsafe-inline' https://unpkg.com "
              "https://cdn.jsdelivr.net; img-src 'self' data: blob:; font-src 'self' data:; connect-src 'self'; "
              "object-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'self'")


def _rid(q):
    s = (q.get("repo") or [""])[0]
    return s if s and "/" not in s and ".." not in s and not s.startswith(".") else None


def _arg(q, k):
    return (q.get(k) or [""])[0]


def _only(q):
    """The picked repo's main checkout for the pages that list every repo (Sessions, PR reviews, Environment), or
    None when "Show all repos" is on or no repo is picked."""
    return None if _arg(q, "all") == "1" else dash.repo_root(_rid(q)) if _rid(q) else None


def ticket_titles():
    """{"ATO-4223": title} from the Linear issues LFG mirrors into dev-graph (`/lfg:inbox`); the dashboard never asks
    Linear itself."""
    def build():
        out = {}
        for rid in dash.repo_ids():
            d = dash.issues(rid)
            for i in d.get("issues") or [] if isinstance(d, dict) else []:
                if i.get("legacyRef") and i.get("title"):
                    out.setdefault(str(i["legacyRef"]).upper(), i["title"])
            if out:  # one dev-graph serves every repo
                break
        return out
    return dash.cached("ticket-titles", 300, build)


def linked_pr(pr):
    """A linked PR as the detail page shows it: where it is and whether it has a review."""
    from . import review as R
    repo, number = R.parse_pr(pr)
    rec = R.load(repo, number) or {}
    return {"pr": pr, "title": rec.get("title") or "", "reviewed": bool(rec.get("passes"))}


def pr_sessions(rows, linked=()):
    """Sessions about a PR, each with its resume command: the ones you linked by hand first, then every session that
    mentions it. The dashboard's own review runs are named as such: they were started with `claude -p` but resume
    like any other session."""
    from . import sessions as SS
    run = "Read %s" % os.path.join(C.PLUGIN_ROOT, "skills", "review")
    out = []
    if linked:
        known = {s["id"]: s for s in SS.listing(scripted=True, hidden=True)["sessions"]}
        for sid in linked:
            s = known.get(sid)
            if s:
                out.append({"id": sid, "title": s.get("name") or sid, "cwd": s.get("cwd") or "",
                            "modified": s.get("modified"), "linked": True, "resume": s.get("resume")})
        rows = [s for s in rows if s.get("id") not in set(linked)]
    for s in rows:
        mine = s["title"].startswith(run) or s["title"].startswith("Read ") and "/skills/review/SKILL.md" in s["title"]
        out.append(dict(s, dashboard=mine, title="Review run from the dashboard" if mine else s["title"],
                        resume=SS.resume_command(s)))
    return out


def graph_view(rid, kind):
    """URL of a tool-generated interactive view, generating it on first request. Graph views live in the repo's
    graph data (served by /graphdata/), the health report under ~/.lfg (served by /static/)."""
    from . import graphs as G
    root = dash.repo_root(rid)
    crg, gout = G.data_dir(rid, "crg") or "", G.data_dir(rid, "graphify") or ""
    if kind == "code":
        cands = glob.glob(os.path.join(crg, "*.html")) if crg else []
        if crg and not cands and root and C.which("code-review-graph"):
            C.run(["code-review-graph", "visualize", "--repo", root, "--data-dir", crg],
                  cwd=root, timeout=600, env={"CRG_DATA_DIR": crg})
            cands = glob.glob(os.path.join(crg, "*.html"))
    elif kind == "architecture":
        cands = glob.glob(os.path.join(gout, "graph.html")) if gout else []
        gj = os.path.join(gout, "graph.json")
        if gout and not cands and os.path.exists(gj) and C.which("graphify"):
            C.run(["graphify", "export", "html", "--graph", gj], cwd=gout, timeout=600,
                  env={"GRAPHIFY_OUT": gout, "GRAPHIFY_NO_AUTO_REFRESH": "1"})
            cands = glob.glob(os.path.join(gout, "graph.html"))
    elif kind == "callflow":
        cands = glob.glob(os.path.join(gout, "callflow.html")) if gout else []
    elif kind == "health":
        cands = glob.glob(C.lfg_path("ui", "static", "arch-health", "%s.html" % rid))
    else:
        cands = []
    if not cands:
        return {"message": {"code": "No code graph view yet. Run `lfg graphs ensure` in the repo.",
                            "architecture": "No architecture graph yet. Run `lfg graphs ensure` in the repo.",
                            "callflow": "No call-flow view yet. Run `lfg graphs docs` in the repo.",
                            "health": "No architecture-health report yet. Run /health in the repo."}.get(kind, "?")}
    p = cands[0]
    if kind == "health":
        return {"src": "/static/" + urllib.parse.quote(os.path.relpath(p, C.LFG_HOME)), "size": os.path.getsize(p)}
    sub = "crg" if kind == "code" else "graphify"
    return {"src": "/graphdata/%s/%s/%s" % (urllib.parse.quote(rid), sub, urllib.parse.quote(os.path.basename(p))),
            "size": os.path.getsize(p)}


def api(view, q):
    if view.startswith("desktop_"):  # LFG Desktop: local discovery, power, memory and editor actions
        from . import desktop as D
        try:
            if view == "desktop_health":
                return D.health()
            if view == "desktop_status":
                return D.status()
            if view == "desktop_setup":
                return D.discovery()
            if view == "desktop_preferences":
                return D.preferences()
            if view == "desktop_power":
                return {"power": D.reconcile()}
            if view == "desktop_memory":
                return D.memory_snapshot(int(_arg(q, "limit") or 12))
            if view == "desktop_offer":
                from . import desktop_install as DI
                return DI.offer(fresh=_arg(q, "fresh") == "1")
            if view in ("desktop_overview", "overview"):
                from . import overview as O
                return O.overview()
            if view in ("desktop_work", "work"):
                from . import workgraph as WG
                return WG.overview(_rid(q))
            if view in ("desktop_work_item", "work_item"):
                from . import workgraph as WG
                return WG.item(_rid(q), _arg(q, "id"))
            if view in ("desktop_work_summary", "work_summary"):
                from . import workgraph as WG
                return WG.status_summary(_rid(q))
            if view in ("desktop_work_integrations", "work_integrations"):
                from . import workgraph as WG
                from .integrations import manager as IM
                wid = _arg(q, "id")
                it = WG.item(_rid(q), wid)
                if it.get("available") is False:
                    return it
                root = it.get("root") or WG.build(_rid(q)).get("root") or dash.repo_root(_rid(q))
                return IM.work_context(_rid(q), it, root)
            if view == "desktop_brain":
                from . import brain as B
                return B.rebuild(_rid(q)) if _arg(q, "refresh") == "1" else {
                    "items": B.items(_rid(q), scope=_arg(q, "scope") or None,
                                     status=_arg(q, "status") or None, typ=_arg(q, "type") or None,
                                     query=_arg(q, "q") or None),
                    "stats": B.stats(_rid(q))}
            if view == "desktop_brain_item":
                from . import brain as B
                item = B.get(_arg(q, "id"))
                return item or {"available": False, "why": "knowledge item not found"}
            if view == "desktop_integrations":
                from .integrations import manager as IM
                return IM.status()
            if view == "desktop_brain_for_work":
                from . import brain as B
                from . import workgraph as WG
                wid = _arg(q, "id")
                it = WG.item(_rid(q), wid)
                if it.get("available") is False:
                    return []
                return B.for_work(_rid(q), it)
            return {"available": False, "why": "unknown desktop view"}
        except (D.Invalid, ValueError) as e:
            return {"available": False, "why": str(e)}
    if view in ("term_poll", "terms"):  # the terminal panel: new output (waits for some), the open terminals
        from . import term as TM
        try:
            return TM.poll(_arg(q, "id"), _arg(q, "since"), _arg(q, "wait") or TM.POLL_WAIT) if view == "term_poll" \
                else TM.listing(_rid(q) if _arg(q, "scope") == "repo" else None)
        except (TM.Invalid, ValueError) as e:
            return {"available": False, "why": str(e)}
    if view == "repos":
        return dash.repos()
    if view == "tools":
        return dash.tools()
    if view == "knowledge":
        from . import knowledge as KN
        k = dash.knowledge(_rid(q))
        if k.get("available"):
            KN.enrich(k["decisions"], k["learnings"])
        return k
    if view == "brain":
        return dash.brain()
    if view == "guide":
        return dash.guide()
    if view == "guide_doc":
        return dash.guide_doc(_arg(q, "id"))
    if view == "settings":
        return S.config_view()
    if view == "skills":
        return S.skills()
    if view == "skill":
        try:
            return S.skill(_arg(q, "name"))
        except S.Invalid as e:
            return {"available": False, "why": str(e)}
    if view == "claudemd":
        return S.claude_md()
    if view == "ollama":
        return S.ollama_models()
    if view == "rules":
        return S.rules()
    if view in ("backup_plan", "backup_job", "restore_job"):  # Settings → Backup and restore
        from . import backup as BK
        if view == "backup_plan":
            return dict(BK.plan_backup(), sessions=BK.session_choices(), job=BK.job("backup"))
        return BK.job("backup" if view == "backup_job" else "restore")
    if view == "storage":
        return S.storage()
    if view == "prefs":
        from . import prefs as P
        d = P.load()
        sid = _arg(q, "session") or None
        return {"catalog": P.catalog(d), "defaults": P.effective(None, d), "values": P.effective(sid, d),
                "overrides": d["sessions"].get(sid or "", {}), "session": sid, "installed": P.installed(),
                "file": P.PREFS_MD, "sessions_with_changes": len(d["sessions"])}
    if view == "corrections":
        from . import corrections as CR
        from . import prefs as P
        pend = CR.items("pending")
        for x in pend:
            x["similar"] = CR.similar(x["said"] + " " + (x.get("note") or ""))
        return {"enabled": CR.enabled(), "pending": pend, "done": CR.items("all")[:40], "rules": CR.rules(),
                "installed": P.installed(), "file": P.PREFS_MD}
    if view == "mylibrary":
        return S.personal_library()
    if view == "myfile":
        try:
            return S.read_personal(_arg(q, "path"))
        except S.Invalid as e:
            return {"available": False, "why": str(e)}
    if view == "skillgroups":
        return S.skill_groups()
    if view == "headroom":
        return dash.headroom_detail(int(_arg(q, "days") or 30) if (_arg(q, "days") or "").isdigit() else 30)
    if view == "environment":
        from . import env as E
        if _arg(q, "fresh") == "1":
            dash.forget("environment")
        snap = dash.in_background("environment", 300, E.snapshot, "looking at every repo and worktree")
        return E.only(snap, _only(q))
    if view == "update":
        from . import updates as U
        if _arg(q, "fresh") == "1":
            dash.stale("update")
        d = dash.in_background("update", 60, lambda: U.check(max_age=0), "checking for updates")  # one cache, not two
        j = U.job() or {}
        if j.get("ended") and str(d.get("checked_at") or "~") < j["ended"]:  # checked before the last install: stale
            dash.forget("update")
            d = dash.in_background("update", 60, lambda: U.check(max_age=0), "checking for updates")
        # the jobs even while the check is still running, e.g. right after a restart
        return dict(d, job=U.job(), fix=U.fix_job(), build=build_id())
    if view == "sessions":
        from . import sessions as SS
        return SS.listing(hidden=_arg(q, "hidden") == "1", only=_only(q), loose=_arg(q, "loose") == "1")
    if view == "sessionrecent":
        from . import sessions as SS
        try:
            return dict(SS.recent(_arg(q, "id")), used=SS.usage_of(_arg(q, "id")))
        except ValueError as e:
            return {"available": False, "why": str(e)}
    if view == "session_notes":  # a Studio session's notes and pinned checklist
        from . import checklist as CK
        return CK.get(_arg(q, "id"))
    if view in ("sessionchanges", "sessionwork"):  # what a session changed, what it has running (read only)
        from . import sesswork as SW
        try:
            return (SW.changes if view == "sessionchanges" else SW.work)(_arg(q, "id"))
        except ValueError as e:
            return {"available": False, "why": str(e)}
    if view == "skillruns":
        from . import review as R
        from . import skillrun as SR
        sid = _arg(q, "id")
        runs = [SR.view(j) for j in SR.listing(sid or None)]
        if _arg(q, "runs_only") == "1":
            return {"runs": runs}
        return {"runs": runs, "skills": SR.skills(_rid(q)),
                "modes": [{"id": k, "label": v} for k, v in SR.MODES.items()], "models": R.models(),
                "model": R.chosen_model()}
    if view == "sessiondone":
        from . import sessions as SS
        return SS.group_cleanup(_arg(q, "repo"), _arg(q, "group"))
    if view == "claude":
        from . import control as K
        return K.claude_view()
    if view == "plugins":
        from . import plugins as PL
        try:
            return PL.view(_arg(q, "q") or "", fresh=_arg(q, "fresh") == "1")
        except ValueError as e:
            return {"available": False, "why": str(e)}
    if view == "integrations":
        from . import control as K
        return K.integrations_view()
    if view == "todos":
        from . import todos as T
        return T.listing()
    if view == "inbox":  # Needs you: everything waiting on you, across every project
        from . import inbox as I
        return I.listing(fresh=_arg(q, "fresh") == "1", count_only=_arg(q, "count") == "1")
    if view == "notifications":
        from . import notify as N
        N.page_seen(_arg(q, "visible") == "1")
        from . import claudesess as CS
        live = [x for x in CS._LIVE.values() if x.state != "ended"]
        data = N.recent(_arg(q, "since"), needs_only=_arg(q, "needs") == "1")
        data["sessions"] = {"live": len(live), "needs_you": sum(x.state == "needs-you" for x in live)}
        return data
    if view == "linear_options":  # Linear's teams, projects and people for the Create Linear ticket sheet
        from . import todos as T
        try:
            return T.linear_options(fresh=_arg(q, "fresh") == "1")
        except T.Invalid as e:
            return {"available": False, "why": str(e)}
    if view == "releases":
        from . import control as K
        return {"version": C.VERSION, "releases": K.releases()}
    if view == "tours":
        from . import control as K
        return K.tours_view()
    if view == "allskills":
        from . import control as K
        return K.skills_inventory(_rid(q))
    if view == "skilltext":
        from . import control as K
        return K.skill_text(_arg(q, "id"), _rid(q))
    if view == "ticketprs":
        from . import review as R
        try:
            return {"ticket": _arg(q, "ticket").strip().upper(), "prs": R.ticket_prs(_arg(q, "ticket")),
                    "title": ticket_titles().get(_arg(q, "ticket").strip().upper(), "")}
        except R.ReviewError as e:
            return {"available": False, "why": str(e)}
    if view == "notices":
        from . import review as R
        try:
            return R.notices(int(_arg(q, "since") or 0))
        except ValueError:
            return {"last": 0, "items": []}
    if view in ("chatfile", "chatsession", "review_chat"):  # a review chat's attachment; a session's recent talk; where
        from . import review as R  # the chat on a PR's page is pointed
        try:
            if view == "chatfile":
                return R.attachment_preview(_arg(q, "path"))
            if view == "review_chat":
                from . import reviewchat as RC
                repo, number = R.parse_pr(_arg(q, "pr"))
                return RC.target(repo, number, _arg(q, "pass"), _arg(q, "session"))
            return R.session_history(_arg(q, "id"), limit=int(_arg(q, "limit") or 20))
        except (R.ReviewError, ValueError) as e:
            return {"available": False, "why": str(e)}
    if view == "prreplies":  # the author's replies to questions asked on GitHub (read from GitHub every 2 minutes)
        from . import review as R
        try:
            rec = R.question_replies(*R.parse_pr(_arg(q, "pr")))
        except R.ReviewError as e:
            return {"available": False, "why": str(e)}
        return {"questions": {"%d:%s" % (p["n"], x["id"]): x.get("replies") or [] for p, x in R.asked_questions(rec)}}
    if view in ("prreviews", "prreview", "prreviewlog", "prsnippet", "prscores"):
        from . import review as R
        from . import sessions as SS
        if view == "prscores":
            return R.score_stats(only=_only(q))
        if view == "prreviews":
            return dict(R.dashboard(fresh=_arg(q, "fresh") == "1", only=_only(q)), method=R.method(),
                        ticket_titles=ticket_titles(), models=R.models(), model=R.chosen_model(),
                        methods=R.method_choices(), method_saved=R.method_saved(), combos=R.combos(),
                        method_now=R.method_label((C.config().get("review") or {}).get("sources")))
        try:
            repo, number = R.parse_pr(_arg(q, "pr"))
            pr = R.ref(repo, number)
            if view == "prsnippet":
                return {"snippet": R.snippet(repo, number, _arg(q, "id"))}
            if view == "prreviewlog":
                rec = R.need(repo, number)
                p = next((x for x in rec["passes"] if x["n"] == int(_arg(q, "n") or 0)), None)
                return {"steps": R.activity((p or {}).get("run", {}).get("log") or "")}
            rec = R.refresh_used(R.backfill(repo, number))
            rec = R.rescore(rec) if rec else rec  # saved before the score rules last changed: show it as it stands now
            for p in (rec or {}).get("passes") or []:
                if p.get("run"):
                    p["run"]["resume"] = R.resume(p["run"])
                    p["together"] = R.together(p)
            fj = R.fix_job(repo, number)
            fresh = False
            if _arg(q, "wait") == "0":  # the page first: what is known now, GitHub and the session search behind it
                fresh = _arg(q, "fresh") == "1"  # Refresh: the last answer now, GitHub's new one when it lands
                gh, sess = R.gh_status(repo, number, 0 if fresh else 300, wait=False), R.sessions_soon(repo, number)
            else:  # GitHub and the session search don't wait on each other
                with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                    gh = pool.submit(R.gh_status, repo, number, 0 if _arg(q, "fresh") == "1" else 300)
                    sess = pool.submit(R.sessions_for, repo, number)
                    gh, sess = gh.result(), sess.result()
            return {"record": rec, "pending": [k for k, v in (("gh", fresh or (gh or {}).get("pending")),
                                                               ("sessions", sess is None)) if v],
                    "job": R.progress(repo, number), "repo": repo, "number": number,
                    "fix_job": R.progress(repo, number, j=fj) if fj else None,
                    "gh": gh, "sessions": pr_sessions(sess or [], R.linked_sessions(pr))[:12],
                    "linked": [linked_pr(x) for x in R.linked(pr)],
                    "groups": SS.groups_of(pr), "all_groups": SS.group_names(),
                    "models": R.models(), "model": R.chosen_model(), "methods": R.method_choices(),
                    "method_saved": R.method_saved(), "combos": R.combos(),
                    "method_now": R.method_label((C.config().get("review") or {}).get("sources"))}
        except R.ReviewError as e:
            return {"available": False, "why": str(e)}
    if view == "stack":  # stacked PRs and their epic; from a PR page there may be no repo picked
        from . import stacks as SK
        return SK.view(rid=_rid(q), gh=_arg(q, "gh"), pr=_arg(q, "pr"), run=_arg(q, "run"), ticket=_arg(q, "ticket"))
    if view == "open_request":  # `lfg .` from a terminal: which repo/file to show in the Editor
        from . import open_request as OR
        return OR.take()
    if view == "github":
        from . import ghstar
        return ghstar.view()
    if view in ("editor_tree", "editor_file", "editor_search", "editor_git", "editor_status",
                   "editor_symbol"):  # the Editor page's files, inside the repo only
        from . import editor as E
        rid = _rid(q)
        root = dash.repo_root(rid) if rid else None
        if not root or not os.path.isdir(root):
            return {"available": False, "why": "LFG doesn't know where this project is on disk"}
        try:
            if view == "editor_tree":
                return E.tree(root)
            if view == "editor_file":
                return E.read(root, _arg(q, "path"))
            if view == "editor_git":
                return E.git_file(root, _arg(q, "path"))
            if view == "editor_status":
                return E.status(root)
            if view == "editor_symbol":
                return E.symbol(root, _arg(q, "name"), _arg(q, "path"))
            return E.search(root, _arg(q, "q"), regex=_arg(q, "regex") == "1", case=_arg(q, "case") == "1",
                            word=_arg(q, "word") == "1", include=_arg(q, "include"), exclude=_arg(q, "exclude"))
        except E.Invalid as e:
            return {"available": False, "why": str(e)}
    if view in ("features", "onboarding"):  # about LFG itself, not a repo: work before any project exists
        from . import onboard as OB
        return OB.view()
    if view in ("continue", "continue_progress", "continue_entry"):  # Where you left off: across every repo
        from . import briefing as BR
        if view == "continue":
            return BR.listing()
        key = _arg(q, "key").strip().upper()
        if view == "continue_progress":
            return BR.progress_view(key)
        data = BR.briefing(key)
        if key:
            BR.maybe_summarize(key, data=data)  # in the background: the page never waits for it
        return data
    if view == "models":  # the models your Claude Code offers, and the one LFG uses for reviews by default
        from . import claudesess as CS
        from . import prreview as PR
        return {"models": CS.models(), "review_default": PR.review_model(), "check": CS.model_check_state()}
    rid = _rid(q)
    if view == "studio" and not rid:  # no repo picked: the list still has every session, or those outside a repo
        from . import studiolist as SL
        return SL.listing("", None, hidden=_arg(q, "hidden") in ("1", "true"),
                          scope="loose" if _arg(q, "scope") == "loose" else "all")
    if not rid:
        return {"available": False, "why": "No repo yet. Open Claude Code in a git repo; LFG builds its graphs "
                                           "on the first session."}
    if view == "overview":
        return dash.overview(rid, _arg(q, "branch"))
    if view in ("conflicts", "conflict", "conflict_prs"):  # Resolve conflicts: what's stopped, one of them, PRs
        from . import conflicts as CF
        try:
            if view == "conflict":
                return CF.detail(rid, _arg(q, "id"))
            if view == "conflict_prs":  # your PRs and their stacks, each against the branch it sits on
                return CF.pr_stacks(rid, fetch=_arg(q, "fresh") == "1")
            return dict(CF.branches(rid), checkouts=CF.checkouts(rid))
        except CF.Invalid as e:
            return {"available": False, "why": str(e)}
    if view == "issues":
        return dash.issues(rid, _arg(q, "branch"))
    if view == "sonar_cloud":
        from . import sonar as SQ
        root = dash.repo_root(rid)
        return (SQ.cloud(root) or {"found": False}) if root and os.path.isdir(root) else {"found": False}
    if view in ("studio", "studio_session"):  # Studio: Claude Code sessions run from the dashboard
        from . import claudesess as CS
        root = dash.repo_root(rid)
        if view == "studio":
            from . import studiolist as SL
            return SL.listing(rid, root, hidden=_arg(q, "hidden") in ("1", "true"), scope=_arg(q, "scope") or "repo")
        return CS.detail(rid, root, _arg(q, "id"), limit=int(_arg(q, "limit") or 0) or None,
                         row=_arg(q, "row") in ("1", "true"))
    if view == "session_find":  # a pasted session id (or `claude --resume <id>`, or a transcript path) to resume
        from . import claudesess as CS
        return CS.find(_arg(q, "q"), rid, dash.repo_root(rid))
    if view == "studio_changes":  # every file a session changed, as diffs, from its transcript
        from . import claudesess as CS
        return CS.changes(rid, dash.repo_root(rid), _arg(q, "id"), _arg(q, "into") or "")
    if view == "studio_where":
        from . import claudesess as CS
        return CS.where(rid, dash.repo_root(rid))
    if view in ("studio_image", "studio_context"):  # an image from a transcript; how full the context is
        from . import claudesess as CS
        try:
            if view == "studio_image":
                return CS.image(_arg(q, "id"), dash.repo_root(rid), _arg(q, "u"), _arg(q, "i") or "0")
            return CS.live(_arg(q, "id")).context()
        except (CS.Invalid, ValueError) as e:
            return {"available": False, "why": str(e)}
    if view in ("studio_suggest", "studio_files"):
        from . import claudesess as CS
        root = dash.repo_root(rid)
        return CS.suggestions(rid, root) if view == "studio_suggest" else CS.files(root, _arg(q, "q"))
    if view == "runs":
        return dash.runs(rid, _arg(q, "branch"))
    if view == "runs_search":  # vector search over what each run is about (local only)
        return dash.search_runs(rid, _arg(q, "q"))
    if view == "run":
        return dash.run_detail(rid, os.path.basename(_arg(q, "run")))
    if view == "file":
        return dash.run_file(rid, os.path.basename(_arg(q, "run")), _arg(q, "f"))
    if view == "code":
        return dash.code(rid)
    if view == "architecture":
        return dash.architecture(rid)
    if view == "docs":
        return dash.docs_index(rid)
    if view == "doc":
        return dash.doc(rid, _arg(q, "src"), _arg(q, "path"))
    if view == "knowledge_local":
        return {"items": dash.knowledge_list(rid), "dir": dash.knowledge_dir(rid)}
    if view == "view":
        return graph_view(rid, _arg(q, "kind"))
    if view == "reviews":
        return dash.reviews(rid, _arg(q, "branch"))
    if view == "security":
        return dash.security(rid, _arg(q, "branch"))
    if view == "branches":
        return dash.branches(rid)
    if view == "usage":
        return dash.usage(rid, int(_arg(q, "days")) if (_arg(q, "days") or "").isdigit() else 30)
    if view == "graphs":
        return dash.graph_state(rid)
    if view in ("insight_files", "insight_review", "insight_hotspots", "insight_explain", "insight_why",
                "insight_tests"):
        from . import insights as IN
        return IN.view(view, rid, q)
    return {"available": False, "why": "unknown view"}


MAX_BODY = 600_000
MAX_UPLOAD = 28_000_000  # a file dropped on a session's composer, base64 in JSON (files up to 20 MB)
NO_KEY = {"/api/save/graphs_build", "/api/save/tour_done"}  # neither changes your settings


def backup_action(what, body):
    """Settings → Backup and restore. Backups and restores run in the background (backup.start); the page polls
    `backup_job` / `restore_job`. A restore only writes after the page showed its preview."""
    from . import backup as BK

    def items():
        v = body.get("items")
        return [str(x) for x in v if str(x) in BK.KEYS] if isinstance(v, list) else None

    def repo_paths():
        v = body.get("repo_paths") or {}
        return {str(k): str(x) for k, x in v.items() if x} if isinstance(v, dict) else {}
    try:
        if what == "backup_folder":
            path = BK.pick("folder") if body.get("pick") else str(body.get("path") or "")
            return {"folder": BK.set_folder(path) if path else BK.default_folder(), "cancelled": not path}
        if what == "backup_start":
            sess = [str(x) for x in body.get("sessions") or [] if isinstance(x, str)]
            tabs = body.get("tabs") if isinstance(body.get("tabs"), dict) else None
            return {"job": BK.start("backup", BK.make, items=items() or [], sessions=sess,
                                    job_logs=bool(body.get("job_logs")), tabs=tabs)}
        if what == "restore_pick":
            return {"path": BK.pick("file", start_in=os.path.dirname(str(body.get("path") or "")) or None)}
        if what == "restore_preview":
            return BK.preview(str(body.get("path") or ""), items=items(), repo_paths=repo_paths())
        if what == "restore_start":
            ch = body.get("choices") if isinstance(body.get("choices"), dict) else {}
            return {"job": BK.start("restore", BK.restore, path=str(body.get("path") or ""), items=items(),
                                    choices={str(k): ("take" if v == "take" else "keep") for k, v in ch.items()},
                                    repo_paths=repo_paths())}
    except (BK.Invalid, BK.Damaged) as e:
        raise S.Invalid(str(e)) from None
    raise S.Invalid("unknown action")


def save(what, body):
    if what.startswith("desktop_"):  # local desktop actions; external writes still belong to their own confirmations
        from . import desktop as D
        try:
            if what == "desktop_preferences":
                return D.save_preferences(body.get("values"))
            if what == "desktop_keep_awake":
                return D.set_keep_awake(str(body.get("mode") or "off"))
            if what == "desktop_keep_awake_for":
                return D.keep_awake_for(body.get("minutes"))
            if what == "desktop_allow_sleep":
                return D.allow_sleep_now()
            if what == "desktop_active_work":
                return D.set_active_work(bool(body.get("active")))
            if what == "desktop_work_correct":
                from . import workgraph as WG
                return WG.save_correction(str(body.get("repo") or ""), str(body.get("action") or ""),
                                          body.get("payload") or {})
            if what == "desktop_brain_propose":
                from . import brain as B
                return B.propose(body.get("item") or body)
            if what == "desktop_brain_accept":
                from . import brain as B
                return B.accept(str(body.get("id") or ""), body.get("scope"))
            if what == "desktop_brain_share_all":
                from . import brain as B
                return B.share_all(body.get("repo") or None, bool(body.get("dry_run")))
            if what == "desktop_brain_status":
                from . import brain as B
                return B.set_status(str(body.get("id") or ""), str(body.get("status") or ""),
                                    str(body.get("superseded_by") or ""))
            if what == "desktop_brain_verify":
                from . import brain as B
                return B.verify(str(body.get("id") or ""), body.get("root"))
            if what == "desktop_brain_export":
                from . import share as SH
                return SH.export_bundle(body.get("dest"), body.get("repo"), body.get("ids"),
                                        bool(body.get("include_personal")), bool(body.get("zip")),
                                        body.get("author") or "")
            if what == "desktop_brain_receive":
                from . import share as SH
                return SH.receive(body.get("files"))
            if what == "desktop_brain_import_preview":
                from . import share as SH
                return SH.preview_import(body.get("path"))
            if what == "desktop_brain_import":
                from . import share as SH
                return SH.apply_import(body.get("path"), body.get("choices") or {})
            if what == "desktop_jira_config":
                from .integrations import issues as I
                return I.save_jira_config(body.get("base_url"), body.get("email"), body.get("token") or "")
            if what == "desktop_jira_issue":
                from .integrations import issues as I
                return I.jira_issue(body.get("key"))
            if what == "desktop_jira_comment":
                from .integrations import issues as I
                return I.jira_comment(body.get("key"), body.get("text"), bool(body.get("confirmed")))
            if what == "desktop_vercel_token":
                from .integrations import vercel as V
                return V.save_token(body.get("token"))
            if what == "desktop_vercel_deployments":
                from .integrations import vercel as V
                return V.deployments(body.get("project") or "", body.get("sha") or "")
            if what == "desktop_github_actions":
                from .integrations import github as GH
                return GH.actions(body.get("root") or "", body.get("branch") or "",
                                  sha=body.get("sha") or "")
            if what == "desktop_github_rerun":
                from .integrations import github as GH
                return GH.rerun_failed(body.get("root") or "", body.get("run_id"),
                                       bool(body.get("confirmed")))
            if what == "desktop_docker":
                from .integrations import docker as DK
                if body.get("action") == "containers":
                    return DK.containers(all=True)
                if body.get("action") == "stats":
                    return DK.stats()
                if body.get("action") == "logs":
                    return DK.logs(body.get("name"), body.get("tail") or 100)
                return DK.status()
            if what == "desktop_docker_action":
                from .integrations import docker as DK
                return DK.action(body.get("name"), body.get("action"), bool(body.get("confirmed")))
            if what == "desktop_share":
                from .integrations import manager as IM
                return IM.share_item(body.get("id"), body.get("channel") or "slack")
            if what == "desktop_open_docker":  # the Connections page's Open Docker button
                if sys.platform != "darwin":
                    raise S.Invalid("Start Docker yourself on this system")
                cp = subprocess.run(["/usr/bin/open", "-a", "Docker"], capture_output=True, timeout=15)
                if cp.returncode:
                    raise S.Invalid("Docker Desktop isn't installed: turn on the Ship check pack in Feature packs")
                return {"ok": True}
            if what in ("desktop_install", "desktop_install_open", "desktop_relaunch"):
                from . import desktop_install as DI
                try:
                    if what == "desktop_relaunch":
                        return DI.relaunch()
                    return DI.install(bool(body.get("confirmed"))) if what == "desktop_install" else DI.open_app()
                except DI.Invalid as e:
                    raise D.Invalid(str(e)) from None
            if what == "desktop_open_workspace":
                return D.open_workspace(body.get("repo"), body.get("branch") or "", body.get("path") or "")
            if what == "desktop_open_editor":
                return D.open_editor(body.get("root"), body.get("path") or "", body.get("line") or 1,
                                     body.get("editor") or "auto")
            if what == "desktop_reveal":
                return D.reveal(body.get("path"))
            if what == "desktop_open_iterm":
                return D.open_iterm(body.get("root"), body.get("profile") or "")
            if what == "desktop_memory_action":
                return D.memory_action(str(body.get("action") or ""), body.get("pid"),
                                       bool(body.get("confirmed")))
            raise D.Invalid("unknown desktop action")
        except (D.Invalid, ValueError) as e:
            raise S.Invalid(str(e)) from None
    if what == "config":
        return S.save_config(body.get("values"))
    if what == "skill":
        return S.save_skill(body.get("name"), body.get("text"))
    if what == "skill_reset":
        return S.reset_skill(body.get("name"))
    if what == "claudemd":
        return S.save_claude_md(body.get("text"))
    if what == "ollama_pull":
        return S.pull_model(body.get("name"))
    if what.startswith(("backup_", "restore_")):
        return backup_action(what, body)
    if what == "storage_cleanup":
        return S.cleanup(body.get("ids"))
    if what == "rule":
        return S.save_rule(body.get("name"), body.get("text"))
    if what == "rule_reset":
        return S.reset_rule(body.get("name"))
    if what == "session_meta":  # pin a session, or give it your own tags (kept by LFG, not in the transcript)
        return _sess_meta_set(body)
    if what.startswith("term_"):
        return term_action(what, body)
    if what.startswith("editor_"):
        return editor_action(what, body)
    if what.startswith("conflict_"):
        return conflict_action(what, body)
    if what.startswith("todo_"):
        return todo_action(what, body)
    if what.startswith("sess_"):
        return session_action(what, body)
    if what == "sonar_scan":
        return sonar_scan(str(body.get("repo") or ""))
    if what == "run_needed":
        rid = _rid({"repo": [str(body.get("repo") or "")]})
        try:
            return dash.set_needed(rid, body.get("run"), bool(body.get("needed")))
        except ValueError as e:
            raise S.Invalid(str(e)) from None
    if what in ("onboarding_save", "feature_toggle", "pages_show_all", "feature_suggestion"):
        from . import onboard as OB
        if what == "feature_suggestion":
            return OB.answer_suggestion(body.get("feature"), body.get("answer") == "yes")
        if what == "onboarding_save":
            return OB.choose(body.get("features"), everything=bool(body.get("skip")))
        if what == "feature_toggle":
            return OB.toggle(body.get("feature"), bool(body.get("enabled")))
        return OB.set_show_all(body.get("on"))
    if what in ("doc_save", "knowledge_add"):
        rid = _rid({"repo": [str(body.get("repo") or "")]})
        if not rid:
            raise S.Invalid("open a project first")
        return dash.doc_save(rid, body) if what == "doc_save" else dash.knowledge_add(rid, body)
    if what == "github_star":  # the user clicked Star: the only way the dashboard writes to GitHub
        from . import ghstar
        return ghstar.star()
    if what == "models_check":  # after you confirmed: one tiny request per model, to see which ones work
        from . import claudesess as CS
        try:
            return CS.check_models()
        except CS.Invalid as e:
            raise S.Invalid(str(e)) from None
    if what == "engine_restart":
        if Handler.desktop_token:
            raise S.Invalid("LFG Desktop restarts the whole app instead")
        restart_soon()
        return {"ok": True, "restarting": True}
    if what == "run_checks":
        return run_checks(_rid({"repo": [str(body.get("repo") or "")]}), body.get("run"))
    if what == "graphs_build":
        return build_graphs(body.get("repo"), body.get("what"))
    if what in ("corr_toggle", "corr_approve", "corr_merge", "corr_discard", "corr_brain", "corr_rule_edit"):
        from . import corrections as CR
        from . import prefs as P
        try:
            if what == "corr_toggle":
                return CR.set_enabled(bool(body.get("on")))
            if what == "corr_approve":
                return CR.approve(str(body.get("id") or ""), body.get("text"), title=body.get("title") or "",
                                  why=body.get("why") or "", example=body.get("example") or "",
                                  scope=body.get("scope") or "global")
            if what == "corr_merge":
                return CR.merge(str(body.get("id") or ""), str(body.get("rule") or ""), text=body.get("text") or "",
                                why=body.get("why") or "", example=body.get("example") or "")
            if what == "corr_brain":
                return CR.to_brain(str(body.get("id") or ""), body.get("title") or "", body.get("text") or "")
            if what == "corr_discard":
                return CR.discard([str(x) for x in (body.get("ids") or [])])
            return P.update_custom(str(body.get("id") or ""), text=body.get("text"), why=body.get("why"),
                                   example=body.get("example"), title=body.get("title"))
        except (ValueError, PermissionError) as e:
            raise S.Invalid(str(e)) from None
    if what in ("plugin_install", "plugin_enable", "plugin_uninstall"):
        from . import plugins as PL
        try:
            if what == "plugin_install":
                return PL.install(body.get("id"))
            if what == "plugin_enable":
                return PL.set_enabled(body.get("id"), bool(body.get("on")))
            return PL.uninstall(body.get("id"))
        except ValueError as e:
            raise S.Invalid(str(e)) from None
    if what in ("pref_set", "pref_clear", "prefs_install", "pref_add", "pref_remove", "pref_remind", "pref_text"):
        from . import prefs as P
        try:
            if what == "pref_set":
                return P.set_pref(body.get("id"), body.get("value"), session=body.get("session") or None)
            if what == "pref_clear":
                return P.clear_session(str(body.get("session") or ""))
            if what == "pref_add":
                return P.add_custom(body.get("id"), body.get("group"), body.get("title"), body.get("text") or "",
                                    body.get("off_text") or "", bool(body.get("default", True)))
            if what == "pref_text":
                return P.set_text(body.get("id"), body.get("text"))
            if what == "pref_remove":
                return P.remove_custom(body.get("id"))
            if what == "pref_remind":
                return P.remind(str(body.get("session") or ""))
            return P.install()
        except (ValueError, PermissionError) as e:
            raise S.Invalid(str(e)) from None
    if what in ("knowledge_tag", "knowledge_ask"):
        from . import knowledge as KN
        try:
            if what == "knowledge_tag":
                return KN.set_tags(body.get("slug"), repo=body.get("repo"), feature=body.get("feature"),
                                   topic=body.get("topic"))
            k, b = dash.knowledge(), dash.brain()
            items = []
            if k.get("available"):
                d, ls = KN.enrich(k["decisions"], k["learnings"])
                items += [dict(x, text=" ".join(filter(None, [x.get("decision"), x.get("context")]))) for x in d]
                items += [dict(x, text=x.get("body") or "") for x in ls]
                items += [dict(slug=p["slug"], kind="rule", title=p.get("statement"), text=p.get("rationale") or "")
                          for p in k.get("principles") or []]
            if b.get("available"):
                items += [dict(slug=n["slug"], kind="note", title=n.get("name"), text=str(n.get("content") or ""))
                          for n in b.get("notes") or []]
            return KN.ask(body.get("question"), items)
        except ValueError as e:
            raise S.Invalid(str(e)) from None
    if what == "my_file":
        return S.save_personal(body.get("path"), body.get("text"))
    if what == "skill_group":
        return S.set_skill_group(body.get("id"), body.get("group"))
    if what == "update_pick":
        from . import updates as U
        try:
            res = U.set_pick(body.get("sha"), body.get("verdict"))
        except ValueError as e:
            raise S.Invalid(str(e)) from None
        # a pick changes nothing on GitHub: re-check without fetching (well under a second) so the banner shows it now
        dash.remember("update", U.check(max_age=0, fetch=False))
        return res
    if what in ("update_apply", "update_fix"):
        from . import updates as U
        dash.forget("update")
        return U.start("fix" if what == "update_fix" else "apply")
    if what == "ui_restart":
        restart_soon(0.5)
        return {"restarting": True}
    if what in ("briefing_refresh", "briefing_attach", "briefing_done"):
        from . import briefing as BR
        if what == "briefing_done":
            try:
                return BR.set_done(body.get("key"), body.get("on", True) is not False)
            except ValueError as e:
                raise S.Invalid(str(e)) from None
        if what == "briefing_refresh":
            return BR.summarize(str(body.get("key") or "").strip().upper())
        try:
            return BR.attach(body.get("id"), body.get("ticket"))
        except ValueError as e:
            raise S.Invalid(str(e)) from None
    if what == "worktree_prune":
        from . import env as E
        try:
            res = E.prune(str(body.get("root") or ""))
        except ValueError as e:
            raise S.Invalid(str(e)) from None
        dash.forget("environment")
        return res
    if what in ("session_name", "session_folder", "session_hide", "session_trash", "worktree_remove", "session_star",
                "group_pr", "group_make", "group_rename", "group_move", "group_delete", "group_ticket",
                "session_labels", "label_edit", "label_delete"):
        from . import sessions as SS
        try:
            if what == "session_name":
                return SS.rename(body.get("id"), body.get("name"))
            if what == "session_hide":
                ids = body.get("ids") or []
                if not isinstance(ids, list):
                    raise ValueError("ids must be a list")
                return SS.hide(ids, on=body.get("on", True) is not False)
            if what == "session_trash":
                from . import claudesess as CS
                live = CS._LIVE.get(str(body.get("id") or ""))
                if live and live.state != "ended":
                    raise ValueError("That session is still running in LFG. End it first, then delete it.")
                return SS.trash(body.get("id"))
            if what == "session_star":
                return SS.star(body.get("id"), body.get("on", True) is not False)
            if what == "group_pr":
                return SS.follow_pr(body.get("group"), body.get("pr"), body.get("on", True) is not False)
            if what == "group_ticket":
                return SS.follow_ticket(body.get("group"), body.get("ticket"), body.get("on", True) is not False)
            if what == "group_make":
                return SS.make_group(body.get("name"), body.get("parent") or "")
            if what == "group_rename":
                return SS.rename_group(body.get("old"), body.get("new"))
            if what == "group_move":
                return SS.move_group(body.get("name"), body.get("parent") or "")
            if what == "group_delete":
                return SS.delete_group(body.get("name"))
            if what == "session_labels":
                names = body.get("labels")
                if not isinstance(names, list):
                    raise ValueError("labels must be a list")
                return SS.set_labels(body.get("id"), names)
            if what == "label_edit":
                return SS.edit_label(body.get("name"), body.get("new_name") or "", body.get("color") or "")
            if what == "label_delete":
                return SS.delete_label(body.get("name"))
            if what == "worktree_remove":
                res = SS.remove_worktree(str(body.get("path") or ""))
                dash.forget("environment")
                return res
            return SS.file_into(body.get("id"), body.get("folder"), body.get("from") or "")
        except ValueError as e:
            raise S.Invalid(str(e)) from None
    if what in ("session_notes", "checklist_set", "checklist_add", "checklist_done", "checklist_edit", "checklist_rm",
                "checklist_move", "checklist_clear_done"):  # the Studio sidebar: notes and the pinned checklist
        from . import checklist as CK
        sid = body.get("id")
        try:
            if what == "session_notes":
                return CK.set_notes(sid, body.get("text"))
            if what == "checklist_set":
                items = body.get("items")
                if not isinstance(items, list):
                    raise ValueError("items must be a list")
                return CK.set_items(sid, items, title=body.get("title") or "")
            if what == "checklist_add":
                return CK.add(sid, body.get("text"))
            if what == "checklist_done":
                return CK.mark(sid, body.get("item"), body.get("on", True) is not False)
            if what == "checklist_edit":
                return CK.edit(sid, body.get("item"), body.get("text"))
            if what == "checklist_rm":
                return CK.remove(sid, body.get("item"))
            if what == "checklist_move":
                return CK.move(sid, body.get("item"), body.get("to"))
            return CK.clear_done(sid)
        except (ValueError, TypeError) as e:
            raise S.Invalid(str(e)) from None
    if what == "session_lines":  # lines picked in a session's changes: ask about them, or have it change them
        from . import sesswork as SW
        from . import skillrun as SR
        kind = "change" if body.get("kind") == "change" else "ask"
        try:
            say = SW.about_lines(str(body.get("path") or ""), body.get("lines") or [], body.get("said") or "", kind)
            return SR.start(body.get("session"), say=say, mode="acceptEdits" if kind == "change" else "dontAsk",
                            fork=body.get("fork", True) is not False)
        except (SR.RunError, ValueError, TypeError) as e:
            raise S.Invalid(str(e)) from None
    if what in ("skill_run", "skill_stop"):
        from . import skillrun as SR
        try:
            if what == "skill_stop":
                return SR.stop(body.get("id"))
            return SR.start(body.get("session"), skill=body.get("skill") or "", say=body.get("say") or "",
                            times=body.get("times") or 1, until_clean=bool(body.get("until_clean")),
                            mode=str(body.get("mode") or "auto"), model=str(body.get("model") or ""),
                            fork=body.get("fork", True) is not False)
        except (SR.RunError, ValueError, TypeError) as e:
            raise S.Invalid(str(e)) from None
    if what.startswith("review_"):
        return review_action(what, body)
    from . import control as K
    actions = {
        "repo_on": lambda: K.repo_on(body.get("root")), "repo_off": lambda: K.repo_off(body.get("root")),
        "everywhere": lambda: K.everywhere(body.get("on")), "headroom": lambda: K.headroom_scope(body.get("scope")),
        "hardened": lambda: K.hardened(body.get("on")), "pack_add": lambda: K.pack_add(body.get("name")),
        "pack_remove": lambda: K.pack_remove(body.get("name")), "change_undo": lambda: K.change_undo(body.get("id")),
        "legacy_fix": lambda: K.legacy_fix(body.get("id")),
        "skill_auto": lambda: K.skill_auto(body.get("id"), bool(body.get("auto"))),
        "tour_done": lambda: K.tour_done(body.get("name"), body.get("how")),
        "omnigraph_restart": K.omnigraph_restart, "sonar_apply": K.sonar_apply,
    }
    if what in actions:
        res = actions[what]()
        return res if isinstance(res, dict) else {"result": res}
    raise S.Invalid("unknown setting")


def review_action(what, body):
    """The Reviews page's buttons. Posting is here because a person pressed it with the edit key; the guard keeps
    `lfg review post` away from agents."""
    from . import review as R
    try:
        if what == "review_sources":  # Save as my default: the methods ticked in the picker
            R.set_sources(R.method_sources(body.get("sources")))
            return {"saved": R.method_saved(), "methods": R.method_choices()}
        if what == "review_combo_save":  # Save as combo: the ticked methods under a name
            return R.save_combo(body.get("name"), body.get("sources"), old_name=body.get("old") or "")
        if what == "review_combo_delete":
            return R.delete_combo(body.get("name"))
        if what == "review_model":
            return S.save_config({"review.model": str(body.get("model") or "")})
        if what == "review_unpass":
            return R.pass_remove(str(body.get("id") or ""))
        repo, number = R.parse_pr(str(body.get("pr") or ""))
        if what == "review_mark":
            ids = body.get("ids") or []
            if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
                raise S.Invalid("ids must be a list of finding ids")
            R.mark(repo, number, ids, status=body.get("status"), body=body.get("body"))
            return {}
        if what == "review_post":
            return R.post(repo, number, str(body.get("event") or ""), body=str(body.get("body") or ""),
                          dry_run=bool(body.get("dry_run")))
        if what == "review_check":
            return R.check_fixed(repo, number, str(body.get("id") or ""))
        if what == "review_remember":
            return R.remember(repo, number, body.get("pass"), str(body.get("id") or ""), str(body.get("to") or ""))
        if what == "review_remember_finding":
            return R.remember_finding(repo, number, str(body.get("id") or ""), str(body.get("to") or ""),
                                      note=body.get("note"))
        if what == "review_pass":
            return R.pass_on(repo, number, str(body.get("id") or ""), str(body.get("scope") or ""),
                             note=body.get("note"))
        if what == "review_run":
            together = body.get("with") or []
            if not isinstance(together, list):
                raise S.Invalid("with must be a list of PRs")
            return R.start(repo, number, ticket=body.get("ticket") or None, fresh=bool(body.get("fresh")),
                           together=[R.parse_pr(str(x)) for x in together], method=body.get("method") or None,
                           sources=body.get("sources") if isinstance(body.get("sources"), list) else None,
                           fresh_eyes=bool(body.get("fresh_eyes")), notes=body.get("notes") or None)
        if what == "review_link":
            return R.link(R.ref(repo, number), str(body.get("other") or ""), on=body.get("on", True) is not False)
        if what == "review_link_session":
            return R.link_session(R.ref(repo, number), body.get("id"), on=body.get("on", True) is not False)
        if what == "review_cancel":
            return R.cancel(repo, number)
        if what == "review_discard":
            return R.discard(repo, number, int(body.get("pass") or 0))
        if what in ("review_answer", "review_chat_say"):  # the review page's chat is Studio's, bound to the review
            from . import reviewchat as RC
            rid = _rid({"repo": [str(body.get("repo") or "")]})
            root = R.local_checkout(repo) or (dash.repo_root(rid) if rid else None)
            if not root:
                raise S.Invalid("LFG doesn't know where %s is on disk" % repo)
            if what == "review_answer":
                return RC.answer(rid, root, repo, number, body.get("pass"), str(body.get("id") or ""),
                                 body.get("answer"))
            return RC.say(rid, root, repo, number, body.get("pass"), body.get("text"),
                          fid=str(body.get("finding") or ""), qid=str(body.get("question") or ""),
                          sid=str(body.get("session") or ""), attachments=body.get("attachments"))
        if what == "review_ask":  # a question, posted on the PR for its author
            return R.ask_author(repo, number, body.get("pass"), str(body.get("id") or ""), body.get("text"))
        if what == "review_reply":
            return R.post_reply(repo, number, str(body.get("id") or ""), body.get("body"))
        if what == "review_fix":
            return R.fix_start(repo, number)
        if what == "review_rewrite":
            return R.rewrite(repo, number, str(body.get("id") or ""), body.get("instruction"))
        if what == "review_sessions":
            return {"sessions": R.sessions_for(repo, number)}
        if what == "review_import":
            path = str(body.get("path") or "")
            if path == "log":
                path = (R.job(repo, number) or {}).get("log") or ""
            rec = R.import_session(repo, number, path, ticket=body.get("ticket") or None)
            return {"findings": len(rec["passes"][-1]["findings"])}
    except R.ReviewError as e:
        raise S.Invalid(str(e)) from None
    raise S.Invalid("unknown action")


def session_action(what, body):
    """The Sessions page: start, continue, message, answer a permission prompt, change mode, stop or end a session.
    Each runs Claude Code in the project's checkout, as you would in a terminal there."""
    from . import claudesess as CS
    rid = _rid({"repo": [str(body.get("repo") or "")]})
    root = dash.repo_root(rid) if rid else None
    sid = str(body.get("id") or "")
    try:
        if what == "sess_start":
            return CS.start(rid, root, body.get("text"), body.get("model"), body.get("mode") or "default",
                            where=body.get("where"), attachments=body.get("attachments"))
        if what == "sess_upload":
            return CS.upload(body.get("name"), str(body.get("type") or ""), body.get("data"))
        if what == "sess_fork":
            return CS.fork(rid, root, sid, str(body.get("at") or ""), body.get("text"), body.get("attachments"))
        if what in ("sess_rewind", "sess_rewind_preview"):  # a saved session is started again to rewind it
            CS.resume(rid, root, sid)
            live = CS.live(sid)
            for _ in range(50):  # it's ready once Claude Code has answered `initialize`
                if live.state != "starting":
                    break
                time.sleep(0.1)
            msg = str(body.get("message") or "")
            if not re.match(r"^[0-9a-f-]{36}$", msg):
                raise CS.Invalid("pick a message to rewind to")
            if what == "sess_rewind_preview":
                return live.rewind_preview(msg)
            return live.rewind(msg, str(body.get("what") or ""))
        if what == "sess_compact":  # (reloaded first, as for a message: see CS.fresh)
            live, reloaded = CS.fresh(rid, root, sid)
            return {"status": live.say("/compact " + CS._one_line(body.get("focus"))[:300]
                                       if body.get("focus") else "/compact"), "reloaded": reloaded}
        if what == "sess_reload":
            CS.reload(rid, root, sid)
            return {"saved": True}
        if what == "sess_resume":
            return CS.resume(rid, root, sid)
        if what == "sess_say":
            att = body.get("attachments")
            text = CS._check(body.get("text"), att)
            live, reloaded = CS.fresh(rid, root, sid)  # another window wrote to it: read that first, don't split it
            return {"status": live.say(text, att), "reloaded": reloaded}
        if what == "sess_decide":
            CS.live(sid).decide(str(body.get("request") or ""), str(body.get("decision") or ""),
                                answers=body.get("answers"), message=str(body.get("message") or ""))
            return {"saved": True}
        if what == "sess_mode":
            CS.live(sid).set_mode(str(body.get("mode") or ""))
            return {"saved": True}
        if what == "sess_model":
            return CS.set_model(sid, str(body.get("model") or ""))
        if what in ("sess_queue_hold", "sess_queue_edit", "sess_queue_cancel"):  # a message waiting for Claude
            live, qid = CS.live(sid), str(body.get("queued") or "")
            if what == "sess_queue_hold":
                live.queue_hold(qid, bool(body.get("on", True)))
            elif what == "sess_queue_edit":
                live.queue_edit(qid, body.get("text"))
            else:
                live.queue_cancel(qid)
            return {"saved": True}
        if what == "sess_interrupt":
            CS.live(sid).interrupt()
            return {"saved": True}
        if what == "sess_end":
            CS.live(sid).stop()
            return {"saved": True}
        if what in ("wt_merge", "wt_merge_all", "wt_remove"):  # the worktrees on the Sessions page
            from . import worktree as W
            try:
                if what == "wt_remove":
                    return W.remove(root, str(body.get("name") or ""))
                if what == "wt_merge_all":
                    into = str(body.get("into") or "")
                    return {"done": W.merge_all(root, into, True, bool(body.get("merge_commit")))}
                return W.merge(root, str(body.get("name") or ""), str(body.get("into_branch") or "") or None,
                               bool(body.get("remove")),
                               bool(body.get("merge_commit")))
            except W.NeedsMergeCommit as e:
                return {"needs_merge_commit": True, "why": str(e)}
            except (ValueError, RuntimeError) as e:
                raise CS.Invalid(str(e)) from None
        if what == "sess_delete":  # moved to ~/.lfg/trash/sessions, after you confirmed
            return CS.delete(rid, root, body.get("ids"))
        if what == "sess_rename":  # as Claude Code's /rename: the terminal and the desktop app see it too
            return CS.rename(sid, root, body.get("title"))
    except CS.Invalid as e:
        raise S.Invalid(str(e)) from None
    raise S.Invalid("unknown action")


def conflict_action(what, body):
    """Resolve conflicts: save a file as picked, abort, explain again, check branches or a PR, merge a check."""
    from . import conflicts as CF
    rid = _rid({"repo": [str(body.get("repo") or "")]})
    if not rid:
        raise S.Invalid("pick a project first")
    try:
        if what == "conflict_save":
            return CF.save(rid, str(body.get("id") or ""), str(body.get("file") or ""), str(body.get("digest") or ""),
                           body.get("choices"))
        if what == "conflict_abort":
            return CF.abort(rid, str(body.get("id") or ""))
        if what == "conflict_explain":
            return CF.again(rid, str(body.get("id") or ""))
        if what == "conflict_check":  # would these two branches conflict? (nothing checked out or changed)
            return CF.check(rid, str(body.get("base") or ""), str(body.get("other") or ""))
        if what == "conflict_merge":  # run a checked merge for real, to resolve it
            return CF.start_check(rid, str(body.get("id") or ""))
        if what == "conflict_pr_check":  # one PR's update: its base merged into its branch, checked first
            return CF.pr_check(rid, int(body.get("n") or 0))
        if what == "conflict_apply":  # merge a checked pair with the sides picked, commit it, move the base branch
            return CF.apply_check(rid, str(body.get("id") or ""), body.get("picks"))
    except (CF.Invalid, ValueError) as e:
        raise S.Invalid(str(e)) from None
    raise S.Invalid("unknown action")


def _sess_meta_path():
    return C.lfg_path("state", "session-meta.json")


def _sess_meta():
    m = C.read_json(_sess_meta_path(), {}) or {}
    return m if isinstance(m, dict) else {}


def _sess_meta_set(body):
    """{id, pinned?, labels?}: your pin and tags for a session, saved in ~/.lfg/state/session-meta.json."""
    sid = str(body.get("id") or "")
    if not re.match(r"^[0-9a-f-]{36}$", sid):
        raise S.Invalid("that isn't a session")
    meta = _sess_meta()
    cur = dict(meta.get(sid) or {})
    if "pinned" in body:
        cur["pinned"] = bool(body.get("pinned"))
    if "labels" in body:
        labels = []
        for x in body.get("labels") or []:
            x = re.sub(r"[^\w .:/#+-]", "", str(x)).strip()[:24]
            if x and x.lower() not in [y.lower() for y in labels]:
                labels.append(x)
        cur["labels"] = labels[:8]
    cur = {k: v for k, v in cur.items() if v}
    if cur:
        meta[sid] = cur
    else:
        meta.pop(sid, None)
    C.ensure_dir(os.path.dirname(_sess_meta_path()))
    C.write_json(_sess_meta_path(), meta)
    return dict(cur, id=sid, saved=True)


def term_action(what, body):
    """The terminal panel: open a shell in the project's folder, type into it, resize it, close it."""
    from . import term as TM
    try:
        if what == "term_open":
            rid = _rid({"repo": [str(body.get("repo") or "")]})
            t = TM.open_term(dash.repo_root(rid) if rid else None, body.get("cols"), body.get("rows"), rid or "")
            C.audit("terminal-open", {"cwd": t["cwd"]})
            return t
        if what == "term_input":
            return TM.send(body.get("id"), body.get("data"))
        if what == "term_resize":
            TM.get(body.get("id")).resize(body.get("cols"), body.get("rows"))
            return {"saved": True}
        if what == "term_close":
            return TM.close(body.get("id"))
    except TM.Invalid as e:
        raise S.Invalid(str(e)) from None
    raise S.Invalid("unknown action")


def editor_action(what, body):
    """The Editor page: save a file the user is editing, or replace matches in files they picked."""
    from . import editor as E
    rid = _rid({"repo": [str(body.get("repo") or "")]})
    root = dash.repo_root(rid) if rid else None
    if not root or not os.path.isdir(root):
        raise S.Invalid("LFG doesn't know where this project is on disk")
    if what == "editor_save":
        text = body.get("text")
        note = ""
        if body.get("format"):
            try:
                fmt = E.format(root, str(body.get("path") or ""), text)
                if fmt.get("formatted"):
                    text = fmt.get("text", text)
                elif fmt.get("missing"):
                    note = "missing:" + fmt["missing"]
                elif fmt.get("error"):
                    note = fmt["error"]
            except E.Invalid:
                raise
            except Exception:
                note = ""
        res = E.write(root, str(body.get("path") or ""), text,
                      mtime=body.get("mtime"), force=bool(body.get("force")), create=bool(body.get("create")),
                      eol=body.get("eol"), encoding=body.get("encoding") or "utf-8")
        if body.get("format"):
            res["text"] = text
        if note:
            res["formatNote"] = note
        return res
    if what == "editor_check":
        return E.check(root, str(body.get("path") or ""), body.get("text"))
    if what == "editor_mkdir":
        return E.mkdir(root, str(body.get("path") or ""))
    if what == "editor_rename":
        return E.rename(root, str(body.get("path") or ""), str(body.get("newPath") or body.get("new_path") or ""))
    if what == "editor_delete":
        return E.delete(root, str(body.get("path") or ""))
    if what == "editor_revert":
        return E.revert(root, str(body.get("path") or ""), body.get("hunk") if body.get("hunk") else None)
    if what in ("editor_ask", "editor_fix_start"):
        from . import claudesess as CS
        try:
            if what == "editor_ask":
                return E.ask(rid, root, body.get("question"), body.get("diff") or "", body.get("files") or [],
                             body.get("anchor") or "", body.get("shown") or "")
            return E.fix_start(rid, root, body.get("problem"), body.get("files") or [])
        except (CS.Invalid, ValueError) as e:
            raise S.Invalid(str(e)) from None
    if what == "editor_fix_diff":
        return E.fix_diff(root, str(body.get("worktree") or ""))
    if what == "editor_fix_apply":
        return E.apply_fix(root, str(body.get("worktree") or ""))
    if what == "editor_fix_discard":
        return E.discard_fix(root, str(body.get("worktree") or ""))
    if what == "editor_fix_cleanup":
        return E.cleanup_fix(rid, root, str(body.get("worktree") or ""), body.get("id"))
    if what == "editor_replace":
        return E.replace_all(root, str(body.get("q") or ""), str(body.get("replacement") or ""),
                             regex=bool(body.get("regex")), case=bool(body.get("case")), word=bool(body.get("word")),
                             include=str(body.get("include") or ""), exclude=str(body.get("exclude") or ""),
                             paths=body.get("paths") or [])
    raise S.Invalid("unknown action")


def todo_action(what, body):
    """The Todos page. `todo_linear` files one Linear issue, only from its Create Linear ticket button."""
    from . import todos as T
    tid = str(body.get("id") or "")
    try:
        if what == "todo_add":
            return T.add(body.get("text"), repo=body.get("repo"), notes=body.get("notes") or "")
        if what == "todo_update":
            return T.update(tid, text=body.get("text"), notes=body.get("notes"), status=body.get("status"))
        if what == "todo_delete":
            return T.delete(tid)
        if what == "todo_draft":  # the sheet's title and description, from the user's /linear-ticket skill
            return T.draft_linear(tid)
        if what == "todo_linear":  # the Create Linear ticket button, after the user confirmed the exact text
            return T.create_linear(tid, body.get("title"), body.get("description") or "", body.get("team") or "",
                                   body.get("project") or "", body.get("assignee") or "")
        if what in ("todo_linear_refresh", "todo_linear_set"):  # the todo's ticket: read it again, or one change
            from . import lintick as LT
            t = T._find(T._load(), tid)
            key = (t.get("linear") or {}).get("key")
            if not key:
                raise T.Invalid("this todo has no Linear ticket")
            try:
                if what == "todo_linear_refresh":
                    return {"reading": LT.refresh([key], fresh_team=bool(body.get("team")))}
                r = LT.act(key, str(body.get("kind") or ""), body.get("value"), body.get("parent") or None)
                if body.get("kind") == "state":  # the todo moves with it now, not at the next read
                    kind = next((x.get("type") for x in LT.team_meta(key.split("-")[0]).get("statuses") or []
                                 if x.get("name") == body.get("value")), None)
                    if LT.FROM_LINEAR.get(kind):
                        T.update(tid, status=LT.FROM_LINEAR[kind], push=False)
                return r
            except LT.Invalid as e:
                raise T.Invalid(str(e)) from None
    except T.Invalid as e:
        raise S.Invalid(str(e)) from None
    raise S.Invalid("unknown action")


def build_graphs(rid, what):
    """Start building/refreshing a repo's code map (or its docs) in the background, like the hooks do."""
    from . import docs as D
    from . import graphs as G
    root = dash.repo_root(rid) if rid in dash.repo_ids() else None
    if not root or not os.path.isdir(root):
        raise S.Invalid("LFG doesn't know where this project is on disk; run `lfg init` in it once")
    if what == "docs":
        D.spawn_background(root)
    elif what in ("update", "rebuild"):
        G.spawn_background(root, rebuild=what == "rebuild")
    else:
        raise S.Invalid("unknown action")
    return {"started": what}


def sonar_scan(rid):
    """Start `lfg sonar scan` for the repo's checkout in the background (the Checks page's Scan now button)."""
    import subprocess
    import sys
    root = dash.repo_root(rid) if rid in dash.repo_ids() else None
    if not root or not os.path.isdir(root):
        raise S.Invalid("LFG doesn't know where this project is on disk")
    if (dash.sonar_view(rid) or {}).get("scanning"):
        return {"started": False, "running": True}
    lfg = C.lfg_bin() if os.path.exists(C.lfg_bin()) else os.path.abspath(sys.argv[0])
    log = os.path.join(C.ensure_dir(C.lfg_path("repos", rid)), "sonar-scan.log")
    fd = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as out:
        p = subprocess.Popen([sys.executable, lfg, "sonar", "scan"], cwd=root, stdout=out, stderr=out,
                             stdin=subprocess.DEVNULL, start_new_session=True, close_fds=True)
    C.write_json(C.lfg_path("repos", rid, "sonar-running.json"), {"pid": p.pid, "started": C.now_iso()})
    return {"started": True}


def run_checks(rid, run):
    """Re-run `lfg gate` (lint, types, tests, build) for the repo's current run, in the background, where the run's
    code is: its worktree when it has one, else the repo. Only the current run, since that is where the gate
    writes ready.json."""
    import subprocess
    import sys
    root = dash.repo_root(rid) if rid in dash.repo_ids() else None
    cur = C.current_run(root) if root else None
    if not cur or os.path.basename(cur) != os.path.basename(str(run or "")):
        raise S.Invalid("Checks can only be re-run here for the project's current run; for another run, run "
                        "/lfg:check in it")
    if dash.checks_running(cur):
        return {"started": False, "running": True}
    meta = C.read_json(os.path.join(cur, "run.json"), {}) or {}
    where = next((w["path"] for w in meta.get("worktrees") or [] if os.path.isdir(w.get("path") or "")), root)
    lfg = C.lfg_bin() if os.path.exists(C.lfg_bin()) else os.path.abspath(sys.argv[0])
    logs = C.ensure_dir(os.path.join(cur, "gate-logs"))
    with open(os.path.join(logs, "gate.out"), "wb") as out:
        p = subprocess.Popen([sys.executable, lfg, "gate", "--json"], cwd=where, stdout=out, stderr=out,
                             stdin=subprocess.DEVNULL, start_new_session=True, close_fds=True)
    C.write_json(os.path.join(cur, "gate-running.json"), {"pid": p.pid, "started": C.now_iso(), "where": where})
    return {"started": True}


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "lfg-ui"
    sys_version = ""
    port = 0
    desktop_token = ""  # non-empty only for the Tauri-launched local engine; never logged

    def log_message(self, *a):
        pass

    def _desktop_request(self):
        """The Tauri shell's per-launch token. Browser mode keeps the Origin/header checks."""
        want = (self.desktop_token or "").encode("utf-8")
        got = (self.headers.get("X-LFG-Desktop") or "").encode("utf-8")
        return bool(want) and hmac.compare_digest(got, want)

    def _send(self, code, body, ctype, csp=PAGE_CSP, extra=None):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", (extra or {}).pop("Cache-Control", "no-store"))
        if csp:
            self.send_header("Content-Security-Policy", csp)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):  # the page went away first (a reload, a cancelled poll)
            self.close_connection = True

    def do_GET(self):
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
        if host not in ("127.0.0.1", "localhost"):  # DNS-rebinding guard
            return self._send(403, "forbidden", "text/plain")
        u = urllib.parse.urlsplit(self.path)
        if u.path in ("/", "/index.html"):
            # the page brings this dashboard's edit key, so any tab of it (any port, localhost, any browser) can
            # make changes without `lfg ui --unlock`. Only this dashboard's own address gets the page (the Host check
            # above), and another site can't read it: browsers keep a page's content from other origins.
            page = C.read_text(os.path.join(ASSETS, "index.html")).replace(
                "<head>", '<head>\n<meta name="lfg-key" content="%s">\n<meta name="lfg-build" content="%s">'
                % (html.escape(S.edit_key()), build_id()), 1)
            return self._send(200, page, "text/html; charset=utf-8")
        if u.path.startswith("/assets/"):
            return self._asset(u.path[len("/assets/"):])
        if u.path.startswith("/api/"):
            # Browser: the dashboard's own X-LFG header. Desktop: the Tauri shell's per-launch token.
            if not self._desktop_request() and self.headers.get("X-LFG") != "1":
                return self._send(403, json.dumps({"why": "forbidden"}), "application/json")
            if u.path == "/api/unlocked":
                return self._send(200, json.dumps({"ok": S.key_ok(self.headers.get("X-LFG-Key"))}),
                                  "application/json")
            try:
                body = json.dumps(api(u.path[5:], urllib.parse.parse_qs(u.query)), default=str)
            except Exception as e:  # keep the dashboard up
                body = json.dumps({"available": False, "why": "error: %s" % type(e).__name__})
            return self._send(200, body, "application/json")
        if u.path.startswith("/static/"):
            return self._static(urllib.parse.unquote(u.path[len("/static/"):]))
        if u.path.startswith("/guide/"):
            return self._guide(urllib.parse.unquote(u.path[len("/guide/"):]))
        if u.path.startswith("/graphdata/"):
            return self._graphdata(urllib.parse.unquote(u.path[len("/graphdata/"):]))
        return self._send(404, "not found: %s" % html.escape(u.path), "text/plain")

    def do_POST(self):
        """Changes from the dashboard's own page only: same host and origin, the dashboard's header, and JSON."""
        def no(code, why):
            return self._send(code, json.dumps({"ok": False, "why": why}), "application/json")
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
        origins = {"http://%s:%d" % (h, self.port) for h in ("127.0.0.1", "localhost")}
        desktop = self._desktop_request()
        if host not in ("127.0.0.1", "localhost"):
            return no(403, "forbidden")
        if not desktop and (self.headers.get("Origin") not in origins or self.headers.get("X-LFG") != "1"):
            return no(403, "forbidden")
        u = urllib.parse.urlsplit(self.path)
        if not u.path.startswith("/api/save/"):
            return no(404, "not found")
        if u.path not in NO_KEY and not S.key_ok(self.headers.get("X-LFG-Key")):
            return no(403, "editing is locked: run `lfg ui --unlock` in your terminal")
        size = int(self.headers.get("Content-Length") or 0)
        limit = MAX_UPLOAD if u.path in ("/api/save/sess_upload", "/api/save/editor_save",
                                        "/api/save/editor_check", "/api/save/desktop_brain_receive") else MAX_BODY
        if not (self.headers.get("Content-Type") or "").startswith("application/json") or not 0 < size <= limit:
            return no(400, "expected a JSON body")
        try:
            body = json.loads(self.rfile.read(size))
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            return no(400, "invalid JSON")
        try:
            res = save(u.path[len("/api/save/"):], body)
        except S.Invalid as e:
            return no(400, str(e))
        except Exception as e:  # keep the dashboard up, never echo internals
            return no(500, "could not save (%s)" % type(e).__name__)
        C.audit("ui-save", {"what": u.path[len("/api/save/"):], "name": body.get("name") or ""})
        res["ok"] = True
        return self._send(200, json.dumps(res), "application/json")

    def _asset(self, name):
        p = os.path.realpath(os.path.join(ASSETS, name))
        ext = p.rsplit(".", 1)[-1]
        if p.startswith(os.path.realpath(ASSETS) + os.sep) and ext in ASSET_TYPES and os.path.isfile(p):
            with open(p, "rb") as fh:
                return self._send(200, fh.read(), ASSET_TYPES[ext] + "; charset=utf-8")
        vendored = os.path.realpath(os.path.join(ASSETS, "vendor")) + os.sep
        if p.startswith(vendored) and ext in ("js", "css") and os.path.isfile(p + ".gz"):
            return self._vendored(p + ".gz", ASSET_TYPES[ext])
        return self._send(404, "not found", "text/plain")

    def _vendored(self, gz, ctype="text/javascript"):
        """A vendored library (ui_assets/vendor), kept gzipped: sent as it is to browsers that take gzip. Its name
        carries its version, so the browser may keep it."""
        with open(gz, "rb") as fh:
            data = fh.read()
        extra = {"Cache-Control": "public, max-age=31536000, immutable", "Vary": "Accept-Encoding"}
        if "gzip" in (self.headers.get("Accept-Encoding") or ""):
            extra["Content-Encoding"] = "gzip"
        else:
            data = gzip.decompress(data)
        return self._send(200, data, ctype + "; charset=utf-8", extra=extra)

    def _static(self, rel):
        """Tool-generated views under ~/.lfg/{graphs,ui,omnigraph}. Never JSON/DB files, never the repo."""
        p = os.path.realpath(os.path.join(C.LFG_HOME, rel))
        allowed = [os.path.realpath(C.lfg_path(d)) + os.sep for d in ("graphs", "ui", "omnigraph")]
        ext = p.rsplit(".", 1)[-1]
        if any(p.startswith(a) for a in allowed) and ext in ASSET_TYPES and os.path.isfile(p):
            with open(p, "rb") as fh:
                return self._send(200, fh.read(), ASSET_TYPES[ext] + "; charset=utf-8", csp=STATIC_CSP)
        return self._send(404, "not found", "text/plain")

    def _graphdata(self, rel):
        """Generated graph views (html/js/css/svg) in a known repo's graph data dir: `<rid>/<crg|graphify>/<file>`.
        Never graph.db/graph.json, never anything else in the repo."""
        from . import graphs as G
        parts = rel.split("/", 2)
        if len(parts) != 3 or parts[0] not in dash.repo_ids() or parts[1] not in G.DATA:
            return self._send(404, "not found", "text/plain")
        base = G.data_dir(parts[0], parts[1])
        if not base:
            return self._send(404, "not found", "text/plain")
        base = os.path.realpath(base)
        p = os.path.realpath(os.path.join(base, parts[2]))
        ext = p.rsplit(".", 1)[-1]
        if p.startswith(base + os.sep) and ext in ASSET_TYPES and os.path.isfile(p):
            with open(p, "rb") as fh:
                return self._send(200, fh.read(), ASSET_TYPES[ext] + "; charset=utf-8", csp=STATIC_CSP)
        return self._send(404, "not found", "text/plain")

    def _guide(self, name):
        """LFG's own user guide (docs/guide.html in the installed folder)."""
        base = os.path.realpath(os.path.join(dash.LFG_ROOT, "docs"))
        p = os.path.realpath(os.path.join(base, name))
        ext = p.rsplit(".", 1)[-1]
        if p.startswith(base + os.sep) and ext in ("html", "css", "svg") and os.path.isfile(p):
            with open(p, "rb") as fh:
                return self._send(200, fh.read(), ASSET_TYPES[ext] + "; charset=utf-8", csp=STATIC_CSP)
        return self._send(404, "not found", "text/plain")


def open_editor(port, browser=None):
    """Open the dashboard with the edit key in the URL fragment (never sent to a server, never printed). browser: a
    macOS app name ("Google Chrome", "Microsoft Edge") to unlock that one instead of the default browser. Otherwise,
    on a Mac, the URL goes to osascript on its stdin (not in its arguments, where `ps` would show the key), and a
    browser slow to answer ("AppleEvent timed out") still opens the tab when it catches up."""
    url = "http://127.0.0.1:%d/#unlock=%s" % (port, S.edit_key())
    if browser:
        return subprocess.run(["open", "-a", browser, url], capture_output=True, timeout=20).returncode == 0
    if sys.platform != "darwin" or not C.which("osascript"):
        return webbrowser.open(url)
    try:
        cp = subprocess.run([C.which("osascript")], input='open location "%s"' % url, text=True, timeout=150,
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    except (OSError, subprocess.TimeoutExpired):
        cp = None
    if cp is None or (cp.returncode and "-1712" not in (cp.stderr or "")):  # couldn't ask the browser at all
        print("Open http://127.0.0.1:%d in your browser." % port)
        return False
    return True


def _state_path():
    return C.lfg_path("state", "ui.json")


def _alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, TypeError, ValueError):
        return False


def _command(pid):
    return C.run(["ps", "-o", "command=", "-p", str(pid)], timeout=5).stdout.strip()


def _stop_old(port):
    """Stop the LFG dashboard an earlier `lfg ui` left on this port (e.g. from a terminal that has since closed).
    Returns what holds the port when it is something else, else ""."""
    import signal
    import time
    old = C.read_json(_state_path(), {}) or {}
    pid = old.get("pid")
    if old.get("port") == port and pid and pid != os.getpid() and _alive(pid) and " ui" in _command(pid) \
            and "lfg" in _command(pid):
        os.kill(pid, signal.SIGTERM)
        for _ in range(50):
            if not _alive(pid):
                break
            time.sleep(0.1)
        print("Stopped the LFG dashboard that was already running on port %d (pid %d)." % (port, pid), flush=True)
        return ""
    holder = C.run(["lsof", "-t", "-nP", "-iTCP:%d" % port, "-sTCP:LISTEN"], timeout=5).stdout.split()
    return "%s (pid %s)" % (_command(holder[0])[:120], holder[0]) if holder else "another program"


def _exit_with_terminal():
    """A dashboard started from a terminal stops when that terminal is gone, even if it never sent a hangup: its
    parent shell dies and it is handed to launchd (pid 1)."""
    import time

    def watch():
        while os.getppid() != 1:
            time.sleep(5)
        os._exit(0)
    if sys.stdin and sys.stdin.isatty() and os.getppid() != 1:
        threading.Thread(target=watch, daemon=True).start()


def _code_stamp():
    """When this dashboard's own code last changed on disk (an update installs new files under it)."""
    here = os.path.dirname(os.path.abspath(__file__))
    try:
        return max(os.path.getmtime(os.path.join(d, f)) for d, _, fs in os.walk(here) for f in fs
                   if f.endswith((".py", ".js", ".css", ".html")))
    except ValueError:
        return 0


def _restart_on_update(srv, every=3):
    """An update replaces the code under a running dashboard, which would keep serving pages from the old code. Once
    the new files have stopped changing, start again from them in the same process: same port, same terminal."""
    started, last = _code_stamp(), None
    while True:
        time.sleep(every)
        now = _code_stamp()
        if now <= started:
            continue
        if now != last:  # still being written: wait until it settles
            last = now
            continue
        print("LFG updated: restarting the dashboard on the new code")
        _RESTART["asked"] = True  # serve() shuts down as on Ctrl-C, then starts again
        srv.shutdown()  # this watcher's own thread, never the one serving
        return


def watch_jobs(quiet=False):
    """One pass over every project's background jobs: anything that finished is read in and announced (notify.py),
    even when nobody has its page open. Reviews, answers and comment reading, fix runs, Diff-tab threads, Linear
    tickets, the SonarQube scans and checks started from here, and reviews whose PR was merged or closed. `quiet`
    (the first pass after start) marks scans and checks that ended before the dashboard started as seen instead of
    announcing old news."""
    import glob
    from . import notify as N
    from . import prdiff as PD
    from . import prreview as PR
    for rid in dash.repo_ids():
        for d in glob.glob(os.path.join(PR.folder(rid), "pr-*")):
            n = int(os.path.basename(d)[3:]) if os.path.basename(d)[3:].isdigit() else None
            if n is None:
                continue
            if os.path.exists(os.path.join(d, "job.json")):
                PR.settle(rid, n)
            if '"job"' in C.read_text(os.path.join(d, "diffchat.json")):
                PD.settle(rid, n)
        if any(m.get("status") != "closed" for _n, m in PR._metas(rid)):  # merged or closed on GitHub since?
            root = dash.repo_root(rid)
            if root and os.path.isdir(root):
                PR.sync_states(rid, root, PR.open_prs(rid, root))
        if glob.glob(C.lfg_path("runs", rid, "*", "run.json")):  # PR states for the runs' tags, every 10 minutes
            dash.refresh_pr_states(rid)
        for d in glob.glob(C.lfg_path("runs", rid, "*", "fix-job.json")):
            PR.settle_fix(os.path.dirname(d))
        for p in glob.glob(C.lfg_path("runs", rid, "*", "gate-running.json")):
            job = C.read_json(p, None)
            if isinstance(job, dict) and not job.get("announced") and not N.alive(job.get("pid")):
                ready = C.read_json(os.path.join(os.path.dirname(p), "ready.json"), None) or {}
                run = os.path.basename(os.path.dirname(p))
                if not quiet:
                    N.add("checks", "Checks passed" if ready.get("green") else "Checks failed", run,
                          "#runs/%s" % run, rid, ok=bool(ready.get("green")))
                C.write_json(p, dict(job, announced=True))
        p = C.lfg_path("repos", rid, "sonar-running.json")
        job = C.read_json(p, None)
        if isinstance(job, dict) and not job.get("announced") and not N.alive(job.get("pid")):
            from . import sonar as SQ
            res = SQ.last(rid) or {}
            fresh = res.get("ts") and res["ts"] >= (job.get("started") or "")
            if not quiet:
                gate = "passed" if res.get("gate") == "OK" else "failed" if res.get("gate") else "unknown"
                N.add("sonar", "SonarQube scan done: quality gate %s" % gate if fresh
                      else "The SonarQube scan didn't finish",
                      "%s issues on this branch" % res.get("mine", 0) if fresh
                      else "See the scan log on the Checks page",
                      "#checks", rid, ok=bool(fresh and res.get("gate") == "OK"))
            C.write_json(p, dict(job, announced=True))
    from . import lintick as LT
    if os.path.exists(C.lfg_path("todos.json")) and ('"linear_job"' in C.read_text(C.lfg_path("todos.json"))
                                                    or LT.busy()):
        from . import todos as T
        T.listing()


def _watcher(every=4):
    import time
    first = True
    while True:
        try:
            watch_jobs(quiet=first)
            first = False
        except Exception:  # a bad file must never stop the dashboard; the page shows the job's state anyway
            pass
        time.sleep(every)


MALLOC_NOISE = re.compile(rb"^\S+\(\d+\) MallocStackLogging: ")


def _quiet_stderr():
    """On a Mac whose environment sets MallocStackLogging, every process `lfg ui` starts (git, gh, claude) prints
    "Python(pid) MallocStackLogging: …" lines, some in the instant after fork, before its own stderr is set up, so
    they land in the terminal. The variable is dropped for what this process starts, and its stderr goes through a
    filter that drops those lines and passes everything else through. Returns a function that puts stderr back."""
    if sys.platform != "darwin":
        return lambda: None
    for k in [k for k in os.environ if k.startswith("MallocStackLogging")]:
        os.environ.pop(k)  # what this process starts doesn't log (or complain) either
    try:
        real, (r, w) = os.dup(2), os.pipe()
        os.dup2(w, 2)
        os.close(w)
    except OSError:
        return lambda: None

    def pump():
        buf = b""
        while True:
            try:
                chunk = os.read(r, 65536)
            except OSError:
                break
            if not chunk:
                break
            buf += chunk
            *lines, buf = buf.split(b"\n")
            out = b"".join(ln + b"\n" for ln in lines if not MALLOC_NOISE.match(ln))
            if out:
                try:
                    os.write(real, out)
                except OSError:
                    pass
        if buf and not MALLOC_NOISE.match(buf):
            os.write(real, buf)
    threading.Thread(target=pump, daemon=True).start()

    def restore():
        try:
            sys.stderr.flush()
            os.dup2(real, 2)
        except (OSError, ValueError):
            pass
    return restore


class Server(http.server.ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        """A page that hangs up before its answer is sent is normal, not an error worth a traceback."""
        if isinstance(sys.exc_info()[1], (BrokenPipeError, ConnectionResetError)):
            return
        super().handle_error(request, client_address)


def _desktop_parent_watch(parent, every=2.0):
    """LFG Desktop's engine belongs to the app that started it. If that app goes away without stopping it
    (a crash, a force quit, a dev rebuild), stop cleanly instead of running on, invisible, as an orphan."""
    import signal
    while True:
        time.sleep(every)
        if os.getppid() != parent:
            os.kill(os.getpid(), signal.SIGINT)  # the same clean shutdown as Ctrl-C: sessions, terminals, power
            return


def serve(port, open_browser=True, desktop_token=""):
    """Serve the dashboard. `desktop_token` is the Tauri shell's per-launch secret (never logged)."""
    Handler.port = port
    Handler.desktop_token = str(desktop_token or "")
    try:
        srv = Server(("127.0.0.1", port), Handler)
    except OSError as e:
        if e.errno != __import__("errno").EADDRINUSE:
            raise
        other = _stop_old(port)
        if other:
            sys.exit("Port %d is in use by %s. Stop it, or start the dashboard on another port: lfg ui --port N"
                     % (port, other))
        srv = Server(("127.0.0.1", port), Handler)
    srv.daemon_threads = True
    C.write_json(_state_path(), {"pid": os.getpid(), "port": port, "started": C.now_iso()})
    _exit_with_terminal()
    _RESTART["srv"] = srv
    # tool/MCP checks take a few seconds; warm them so the first overview shows every integration
    threading.Thread(target=dash.tools, daemon=True).start()
    from . import review as R
    threading.Thread(target=R.session_index, daemon=True).start()  # the first PR page then reads only its sessions
    threading.Thread(target=_restart_on_update, args=(srv,), daemon=True).start()
    from . import notify as N
    N.DESK["port"] = port  # macOS notifications when no dashboard tab is in front
    threading.Thread(target=_watcher, daemon=True).start()  # announces finished AI jobs, scans and checks
    if Handler.desktop_token:
        threading.Thread(target=_desktop_parent_watch, args=(os.getppid(),), daemon=True).start()
    print("LFG dashboard: http://127.0.0.1:%d  (Ctrl-C to stop)" % port)
    if open_browser:
        threading.Timer(0.5, open_editor, (port,)).start()
    restore = _quiet_stderr()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        from . import claudesess as CS
        from . import term as TM
        try:
            print("\nStopping: live sessions get a few seconds to finish (Ctrl-C again to end them now)…")
            CS.stop_all()  # live sessions end with the dashboard; each can be continued later
        except KeyboardInterrupt:
            CS.stop_all(now=True)
        TM.stop_all()  # and its terminals
        try:
            from . import desktop as D
            D.stop_all()  # release any keep-awake assertion
        except Exception:
            pass
        restore()
    if _RESTART["asked"]:
        srv.server_close()
        _reexec()


_RESTART = {"asked": False, "srv": None}


def _reexec():
    """Start this same `lfg ui` again, on the code now installed in ~/.lfg. Same port and arguments (python's own
    flags too, 3.10+); no new browser tab, since the page that asked reloads itself."""
    argv = list(getattr(sys, "orig_argv", None) or [sys.executable] + sys.argv)
    if "--no-open" not in argv:
        argv.append("--no-open")
    os.execv(sys.executable, argv)


def restart_soon(delay=0.4):
    """Restart the dashboard server: the normal Ctrl-C shutdown (sessions, terminals, keep-awake), then start
    again. Asked for by the page after an update, or when an update has replaced the code under it."""
    _RESTART["asked"] = True
    srv = _RESTART["srv"]
    if srv is not None:  # serve_forever returns and the normal shutdown in serve() runs; no signals involved
        threading.Timer(delay, srv.shutdown).start()
