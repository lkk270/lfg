"""The Usage page renders: PAGES.usage from app.js, run in Node with realistic data.

Every name the page uses must be defined somewhere: a top-level name in app.js (stubbed here) or a local in the page
itself. A name defined in neither (like `since` after the upstream merge moved it out of reach) throws, as it does in
the browser, where the page shows "Couldn't load this page: since is not defined".
"""
import json
import os
import re
import shutil
import subprocess
import unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(HERE, "plugin", "lib", "lfgcore", "ui_assets", "app.js")
BROWSER = ["location", "document", "window", "localStorage", "sessionStorage", "navigator", "history"]


class UsagePageTest(unittest.TestCase):
    def render(self, usage):
        node = shutil.which("node")
        if not node:
            self.skipTest("node isn't installed")
        with open(APP) as f:
            js = f.read()
        start = js.index("PAGES.usage = async")
        page = js[start:js.index("\n};\n", start) + 4]
        top = set(re.findall(r"^(?:async\s+)?function\s*\*?\s*(\w+)", js, re.M))
        top |= set(re.findall(r"^(?:const|let|var)\s+(\w+)", js, re.M))
        harness = """
const TOP = new Set(%s.concat(%s));
const USAGE = %s;
// Any top-level helper not overridden below: callable, readable, and "" in a template.
const anything = new Proxy(function () {}, {
  get: (t, k) => k === Symbol.toPrimitive ? (() => "") : k === "then" ? undefined : anything,
  apply: () => anything,
});
const real = {
  PAGES: {}, UR: { days: 30, by: "day", measure: "usd" }, state: {}, location: { hash: "#usage" },
  api: async (name) => name === "usage" ? USAGE : { pending: false, when: { days: [] } },
  section: (title, body) => `[${title}]` + body,
  table: (rows, cols) => rows.map(r => r.pr).join(","),
  head: t => `<h1>${t}</h1>`,
};
const scope = new Proxy({}, {
  has: (t, k) => typeof k === "string" && TOP.has(k) && !(k in globalThis),
  get: (t, k) => k === Symbol.unscopables ? undefined : (k in real ? real[k] : anything),
});
with (scope) {
%s
  PAGES.usage().then(html => console.log(JSON.stringify({ ok: true, html })),
                     e => console.log(JSON.stringify({ ok: false, error: String(e) })));
}
""" % (json.dumps(sorted(top)), json.dumps(BROWSER), json.dumps(usage), page)
        out = subprocess.run([node, "-e", harness], capture_output=True, text=True, check=True).stdout
        return json.loads(out)

    def day(self, ago):
        out = subprocess.run(["node", "-e", "const x = new Date(Date.now() - %d * 864e5); console.log("
                              "`${x.getFullYear()}-${String(x.getMonth() + 1).padStart(2, '0')}-"
                              "${String(x.getDate()).padStart(2, '0')}`)" % ago],
                             capture_output=True, text=True, check=True).stdout.strip()
        return out

    def test_usage_page_renders_with_reviews(self):
        if not shutil.which("node"):
            self.skipTest("node isn't installed")
        recent, old = self.day(2), self.day(60)
        r = self.render({
            "days": [{"day": recent, "usd": 3.5, "review_usd": 1.25, "input": 10, "output": 5, "models": {}}],
            "reviews": [{"pr": "lkk270/lfg#12", "last": recent, "usd": 1.25, "tokens": 900},
                        {"pr": "lkk270/lfg#3", "last": old, "usd": 9.0, "tokens": 50}],
            "models": [], "runs": [], "unpriced": [], "spend": {"today": 1},
        })
        self.assertTrue(r["ok"], r.get("error"))
        self.assertIn("[PR reviews]", r["html"])
        self.assertIn("lkk270/lfg#12", r["html"])
        self.assertNotIn("lkk270/lfg#3", r["html"], "a review last used before the range shown is left out")

    def test_usage_page_renders_with_no_data(self):
        if not shutil.which("node"):
            self.skipTest("node isn't installed")
        r = self.render({"days": [], "reviews": [], "models": [], "runs": [], "unpriced": []})
        self.assertTrue(r["ok"], r.get("error"))
        self.assertNotIn("[PR reviews]", r["html"])


if __name__ == "__main__":
    unittest.main()
