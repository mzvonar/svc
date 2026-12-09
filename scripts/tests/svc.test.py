#!/usr/bin/env python3
"""Falsification for the svc internals whose defects are documented only in comments.

    python3 scripts/tests/svc.test.py

Two of these functions carry long docstrings about bugs that cost real debugging sessions, and
neither had ever been executed by a test:

  - `is_claude_proc` was `"claude" in proc_cmdline(pid)`, which matched an agent's tool-call shell
    because its cmdline contains "claude" inside a PATH. Every service an agent started was then
    owned by an ephemeral shell and `svc gc` was entitled to reap it.
  - `ensure_user_bus` fills in XDG_RUNTIME_DIR, which non-interactive shells never export because
    the usual line in ~/.bashrc sits below the `[ -z "$PS1" ] && return` guard.

`/proc` is read through `proc_stat` / `proc_cmdline`, so the process tree here is SYNTHETIC: the
tests monkeypatch those two readers and assert on the walk, rather than spawning anything.

The stack tests run `git init` in a temp directory and let `resolve_env` run `/bin/bash`; systemd and
Docker are always stubbed, so nothing is started and nothing beyond git and bash is needed.
"""
import contextlib
import importlib.machinery
import importlib.util
import os
import pathlib
import re
import signal
import subprocess
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_loader("svcmod", importlib.machinery.SourceFileLoader("svcmod", str(HERE / "bin" / "svc")))
svc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(svc)

PASS = FAIL = 0


def ok(what):
    global PASS
    PASS += 1
    print(f"  ok   {what}")


def bad(what, detail):
    global FAIL
    FAIL += 1
    print(f"  FAIL {what}\n     {detail}")


def check(what, got, want):
    ok(what) if got == want else bad(what, f"got {got!r}, want {want!r}")


@contextlib.contextmanager
def stub(**attrs):
    """Replace svc functions for the block, and put the real ones back whatever happens."""
    saved = {k: getattr(svc, k) for k in attrs}
    for k, v in attrs.items():
        setattr(svc, k, v)
    try:
        yield
    finally:
        for k, v in saved.items():
            setattr(svc, k, v)


def dies(fn, *args, **kw):
    """The exit code fn exits with, or None when it returns."""
    try:
        fn(*args, **kw)
    except SystemExit as e:
        return e.code
    return None


def fake_tree(procs):
    """procs: {pid: (ppid, cmdline, starttime)} — install it as /proc for the module."""
    svc.proc_cmdline = lambda pid: procs.get(pid, (0, "", "0"))[1]
    svc.proc_stat = lambda pid: (
        {"ppid": procs[pid][0], "starttime": procs[pid][2]} if pid in procs else None
    )


print("[ svc self-test ]")

# ---- is_claude_proc ---------------------------------------------------------
# The real cmdline of an agent's tool-call shell, which is what the substring test matched.
SHELL = "/bin/bash -c source /root/.claude/shell-snapshots/snapshot-bash-1.sh && eval 'svc status'"
CASES = [
    ("a real claude process", "/usr/bin/claude --model opus", True),
    ("an agent tool-call shell mentioning claude in a PATH", SHELL, False),
    ("argv0 with a trailing colon (kernel comm form)", "claude: --resume", True),
    ("a bare relative invocation", "claude", True),
    ("a different binary whose name merely contains it", "/usr/bin/claude-code serve", False),
    ("an editor holding a claude file open", "/usr/bin/vim /root/.claude/settings.json", False),
    ("an unreadable or dead pid", "", False),
]
for label, cmdline, want in CASES:
    fake_tree({7: (1, cmdline, "100")})
    check(f"is_claude_proc: {label}", svc.is_claude_proc(7), want)

# ---- find_owner: the walk ---------------------------------------------------
# svc -> tool-call shell -> claude. The owner must be the claude process, whose lifetime is the
# session's; stopping at the shell is the bug that made every agent-started service reapable.
fake_tree({
    500: (400, "python3 /root/.local/bin/svc up dev-server", "500"),
    400: (300, SHELL, "400"),
    300: (200, "/usr/bin/claude --model opus", "300"),
    200: (1, "/lib/systemd/systemd --user", "200"),
})
svc.os.getppid = lambda: 400
check("find_owner: walks PAST the tool-call shell to claude", svc.find_owner(), (300, "300"))

# No claude anywhere: the parent shell is the documented fallback, not pid 1 and not a crash.
fake_tree({
    400: (200, "/bin/bash -i", "400"),
    200: (1, "/lib/systemd/systemd --user", "200"),
})
svc.os.getppid = lambda: 400
check("find_owner: no claude in the ancestry → the parent shell", svc.find_owner(), (400, "400"))

# A truncated ancestry (the parent already gone) must not raise.
fake_tree({})
svc.os.getppid = lambda: 999
check("find_owner: vanished ancestry → parent pid with unknown starttime", svc.find_owner(), (999, "?"))

# A cycle would spin forever in an unbounded walk; the loop is bounded at 64. The guard has to be
# a WALL CLOCK, not an exception handler: replacing `for _ in range(64)` with `while True` raises
# nothing at all, so a try/except leaves the whole suite hanging — which reads as a stuck CI job
# rather than as a failure, and is the one outcome worse than having no row here.
fake_tree({10: (11, "sh", "10"), 11: (10, "sh", "11")})
svc.os.getppid = lambda: 10


def _cycle_timeout(_sig, _frm):
    raise TimeoutError("find_owner did not return within 5s — the walk is unbounded")


signal.signal(signal.SIGALRM, _cycle_timeout)
signal.alarm(5)
try:
    svc.find_owner()
    ok("find_owner: a ppid cycle terminates instead of spinning")
except (RecursionError, TimeoutError) as exc:
    bad("find_owner: a ppid cycle terminates instead of spinning", repr(exc))
finally:
    signal.alarm(0)

# ---- owner_alive: PID REUSE ------------------------------------------------
# The starttime is what distinguishes "my owner is alive" from "something else now holds that pid".
# Without it `svc gc` keeps a unit alive forever behind an unrelated process.
fake_tree({77: (1, "/usr/bin/claude", "12345")})
check("owner_alive: same pid, same starttime → alive", svc.owner_alive(77, "12345"), True)
check("owner_alive: same pid, DIFFERENT starttime → dead (pid reuse)", svc.owner_alive(77, "999"), False)
check("owner_alive: unknown starttime accepts any live pid", svc.owner_alive(77, "?"), True)
fake_tree({})
check("owner_alive: pid gone → dead", svc.owner_alive(77, "12345"), False)

# ---- ensure_user_bus -------------------------------------------------------
# Three cases, and the middle one is why the function exists at all.
saved = os.environ.get("XDG_RUNTIME_DIR")
try:
    os.environ["XDG_RUNTIME_DIR"] = "/run/user/already-set"
    svc.ensure_user_bus()
    check("ensure_user_bus: never second-guesses an env that set it",
          os.environ["XDG_RUNTIME_DIR"], "/run/user/already-set")

    with tempfile.TemporaryDirectory() as td:
        os.environ.pop("XDG_RUNTIME_DIR", None)
        sock = pathlib.Path(td) / "1000"
        sock.mkdir()
        real_getuid, real_isdir = svc.os.getuid, svc.os.path.isdir
        svc.os.getuid = lambda: 1000
        svc.os.path.isdir = lambda p: p == f"/run/user/1000" or real_isdir(p)
        svc.ensure_user_bus()
        check("ensure_user_bus: unset + socket present → filled in",
              os.environ.get("XDG_RUNTIME_DIR"), "/run/user/1000")

        os.environ.pop("XDG_RUNTIME_DIR", None)
        svc.os.path.isdir = lambda p: False
        svc.ensure_user_bus()
        check("ensure_user_bus: unset + NO socket → left unset, a real absence still reports",
              os.environ.get("XDG_RUNTIME_DIR"), None)
        svc.os.getuid, svc.os.path.isdir = real_getuid, real_isdir
finally:
    if saved is None:
        os.environ.pop("XDG_RUNTIME_DIR", None)
    else:
        os.environ["XDG_RUNTIME_DIR"] = saved

# ---- install.sh fills the bus in BEFORE probing ---------------------------
# The probe and the fill-in are one ordered pair: reversed, the installer answers "svc is
# Linux-only" on exactly the non-interactive shell ensure_user_bus was written for.
text = (HERE / "install.sh").read_text(encoding="utf-8")
i_fill = text.find("XDG_RUNTIME_DIR=")
i_probe = text.find("systemctl --user show-environment")
if i_fill == -1:
    bad("install.sh/order", "install.sh sets no XDG_RUNTIME_DIR fallback at all")
else:
    check("install.sh: fills XDG_RUNTIME_DIR BEFORE probing the bus", i_fill < i_probe, True)

# ---- UNIT_RE: adhoc vs plain, and a slug containing a dash ----------------
for unit, want in [
    ("svc-dev-server@uctoinak2-main.service", ("dev-server", "uctoinak2-main", None)),
    ("svc-adhoc-pnpm-test@uctoinak2-main.service", ("pnpm-test", "uctoinak2-main", "adhoc-")),
    ("svc-web.service", None),
    ("sshd.service", None),
]:
    m = svc.UNIT_RE.match(unit)
    got = (m.group("service"), m.group("slug"), m.group("adhoc")) if m else None
    check(f"UNIT_RE: {unit}", got, want)

# ---- the freshness-check WIRING --------------------------------------------
# svc's SKILL.md is the one copy of that block living outside the canonical repo, so the suite that
# pins the other nine (`scripts/tests/plugin-freshness.test.sh` in mzvonar/claude-skills-public)
# cannot see it. The original incident was not a bad path but a block that ran and was ignored, so
# these mirror that suite's invariant rather than merely grepping for the filename: the path
# resolves from a CACHE-shaped root, every invocation line is the canonical one, the exit-code
# contract is still stated, and the block precedes the skill's first real instruction.
CANON = 'bash "${CLAUDE_PLUGIN_ROOT}/scripts/plugin-freshness.sh" "${CLAUDE_PLUGIN_ROOT}"'
for skill_md in sorted(HERE.glob("skills/*/SKILL.md")):
    label = f"wiring: {skill_md.parent.name}"
    body = skill_md.read_text(encoding="utf-8")
    lines = body.splitlines()
    calls = [(n, l) for n, l in enumerate(lines, 1) if "plugin-freshness.sh" in l]
    if not calls:
        bad(label, "no freshness invocation found")
        continue
    problems = []
    for _, line in calls:
        if CANON not in line:
            problems.append(f"non-canonical invocation: {line.strip()}")
            continue
        # `${CLAUDE_PLUGIN_ROOT}` is the plugin root, and in a cache that root IS this checkout's
        # layout — scripts/ directly under it. A `../..` escape resolves in a repo and never in a
        # cache, which is exactly how the reverted rollout passed review.
        rel = line.split('"')[1].replace("${CLAUDE_PLUGIN_ROOT}", str(HERE))
        if not pathlib.Path(rel).is_file():
            problems.append(f"path does not resolve from the plugin root: {rel}")
    for needle, why in [("**3**", "no exit-3 instruction"),
                        ("**4**", "no exit-4 instruction"),
                        ("not a pass", "exit 2 is not described as 'not a pass'"),
                        ("session reading the CURRENT skill text", "heading does not introduce the check")]:
        if needle not in body:
            problems.append(why)
    first_instruction = next((n for n, l in enumerate(lines, 1)
                              if re.match(r"^\s*(#{2,3} )?\*{0,2}1\.", l) or l.startswith("## First")), None)
    if first_instruction and calls[0][0] > first_instruction:
        problems.append(f"block at line {calls[0][0]} comes AFTER the first instruction at {first_instruction}")
    if problems:
        bad(label, "; ".join(problems))
    else:
        ok(f"{label} resolves from the plugin root, is canonical, keeps its exit-code contract, "
           f"and precedes the first instruction")

# The script itself is a COPY of the canonical one. Nothing can enforce that from inside this repo,
# so when a checkout happens to sit beside this one, compare; when it does not, say SKIPPED. An
# absent check and a passing one must not read the same.
sibling = HERE.parent / "claude-skills-public" / "scripts" / "plugin-freshness.sh"
mine = HERE / "scripts" / "plugin-freshness.sh"


def code_only(p):
    """Every line that is not a whole-line comment — i.e. everything that can behave."""
    return [l for l in p.read_text(encoding="utf-8").splitlines() if l.strip() and not l.strip().startswith("#")]


if not sibling.exists():
    ok("copy parity: canonical checkout not beside this one — SKIPPED, not verified")
else:
    # CODE identity, not byte identity. A copy is allowed to add a provenance comment saying where
    # the canonical lives — refdiff's does — and disallowing that would make the honest copy fail
    # while teaching nothing. Every line that can BEHAVE still has to match exactly, so any logic
    # drift between the copies is caught; the rule is just stated where it can be read.
    import difflib
    d = [l for l in difflib.unified_diff(code_only(sibling), code_only(mine),
                                         "canonical", "svc", lineterm="", n=0)
         if l.startswith(("+", "-")) and not l.startswith(("+++", "---"))]
    if d:
        bad("copy parity", f"plugin-freshness.sh differs from the canonical one in {len(d)} "
                           f"executable line(s):\n     " + "\n     ".join(d[:12]))
    else:
        ok("copy parity: plugin-freshness.sh matches the canonical one line for line, comments aside")

# ---- the fallback TOML parser -----------------------------------------------------
# What it reads is fixed here, so it is checked on the Pythons it exists for (before 3.11, no tomllib), where the
# parity check further down is skipped.
PARSER_OK = r"""
[a]   # a header with a comment
x = 1
neg = -3
flag = true            # a comment after a value
s = "a # not a comment"
esc = "say \"hi\" \\ there"
lit = 'C:\path'
[b]
stack = [
  "x",   # first
  'y',
]
one = ["p", "q"]  # trailing
env = { A = "v", B = 2, C = 'lit' }
"""
def parsed(text):
    """parse_toml_min's result, or the refusal as a value, so a wrong refusal fails a row instead of the suite."""
    try:
        return svc.parse_toml_min(text)
    except SystemExit:
        return "refused"


check("parser: headers with comments, scalars, multi-line arrays, inline tables", parsed(PARSER_OK), {
    "a": {"x": 1, "neg": -3, "flag": True, "s": "a # not a comment", "esc": 'say "hi" \\ there', "lit": "C:\\path"},
    "b": {"stack": ["x", "y"], "one": ["p", "q"], "env": {"A": "v", "B": 2, "C": "lit"}},
})
try:
    import tomllib
    check("parser: reads the fixture exactly as tomllib does", parsed(PARSER_OK), tomllib.loads(PARSER_OK))
except ModuleNotFoundError:
    ok("parser: no tomllib here to compare with (the fixed expectations above still ran)")
for label, text in [
    ("an unterminated string", '[a]\nx = "abc\n'),
    ("a bare word", "[a]\nx = foo\n"),
    ("an inline table over several lines", '[a]\nenv = {\n A = "x"\n}\n'),
    ("an array of tables", "[[a]]\nx = 1\n"),
    ("a multi-line string", '[a]\nx = """\nabc\n"""\n'),
    ("an array never closed", '[a]\nx = [\n "a",\n'),
    ("a key before any table", 'x = 1\n'),
]:
    check(f"parser: refuses {label}, never guesses", dies(svc.parse_toml_min, text), 1)

# ---- reads that cannot hang ---------------------------------------------------------
check("sh: a timeout comes back as exit 124", svc.sh(["sleep", "5"], timeout=0.2).returncode, 124)
check("sh: a missing binary comes back as exit 127", svc.sh(["svc-no-such-binary"]).returncode, 127)
BLOCKS = "MainPID=10\nId=svc-a@global.service\nEnvironment=SVC_STACK=s \"X=a b\"\n\nMainPID=0\nId=svc-b@x.service\n"
with stub(systemctl=lambda *a, **k: subprocess.CompletedProcess(a, 0, BLOCKS, "")):
    props = svc.units_props(["svc-a@global.service", "svc-b@x.service"], "MainPID", "Environment")
check("units_props: one systemctl show, a block per unit, keyed by Id",
      (props["svc-a@global.service"]["MainPID"], props["svc-b@x.service"]["MainPID"],
       svc.parse_env(props["svc-a@global.service"]["Environment"])), ("10", "0", {"SVC_STACK": "s", "X": "a b"}))


def run_stack_behaviour(ctx, repo):
    """What a stack DOES: start, refuse, take over, stop, down, and what status says. systemd and Docker are stubs."""
    top = str(ctx.top)  # git's own path: on macOS a temp dir's /var is /private/var
    other = "/elsewhere/other-wt"

    # env resolution failures stop the start instead of leaving an empty value
    check("env: a failing command substitution dies", dies(svc.resolve_env, ctx, {"X": "$(false)"}), 1)
    check("env: a failing command inside a pipe dies", dies(svc.resolve_env, ctx, {"X": "$(false | tr a b)"}), 1)
    check("env: a value that is not a table dies", dies(svc.resolve_env, ctx, "X=1"), 1)
    check("env: a key that is not a variable name dies", dies(svc.resolve_env, ctx, {"1BAD": "x"}), 1)
    check("env: a value sees the base env", svc.resolve_env(ctx, {"Y": "$B/y"}, {"B": "b"}), {"Y": "b/y"})

    # compose_state: worktrees from Docker's labels, most containers first
    rel = "dev/compose.yaml"
    labels = [("app-dev", f"/w/one/{rel},/w/one/dev/compose.lan.yaml"), ("app-dev", f"/w/one/{rel}"),
              ("app-dev", f"/w/two/{rel}"), ("other-proj", f"/w/three/{rel}")]
    check("compose_state: counts its project's containers by worktree, most first",
          svc.compose_state(ctx, ctx.defs["infra"], labels), {"running": 3, "worktrees": ["/w/one", "/w/two"]})
    with stub(compose_labels=lambda: None):
        check("compose_state: Docker not answering is running None, not 0",
              svc.compose_state(ctx, ctx.defs["infra"]), {"running": None, "worktrees": []})

    # stack_owners: the load-bearing parts' worktrees; a shared part never counts
    with stub(is_active=lambda u: True, unit_env=lambda u: {"SVC_WORKTREE": top},
              compose_state=lambda c, d, labels=None: {"running": 9, "worktrees": [other]}):
        check("stack_owners: the load-bearing units' worktree, the shared compose part ignored",
              svc.stack_owners(ctx, "dev-stack"), [top])

    # start_stack: refuse, proceed, take over, fail early
    calls = []

    def record(tag, ret=None):
        return lambda *a, **k: (calls.append((tag, a[1] if len(a) > 1 else a[0], k, a)), ret)[1]

    def started(owners, take=False, compose_rc=0):
        calls.clear()
        with stub(stack_owners=lambda c, s: owners, stop_part=record("stop"),
                  start_service=lambda c, n, env=None: calls.append(("start", n, env)),
                  compose_action=lambda c, d, action, env=None: (calls.append(("compose", action, env)), compose_rc)[1],
                  branch_of=lambda wt: "main"):
            return svc.start_stack(ctx, "dev-stack", take=take)

    check("start_stack: another worktree's stack is refused, nothing started", (started([other]), calls), (False, []))
    check("start_stack: its own stack (or nobody's) is started",
          (started([top, ""]), [c[1] for c in calls]), (True, ["up", "backend", "frontend"]))
    started([other], take=True)
    check("start_stack take: load-bearing parts stopped in reverse, the shared one never, then all started in order",
          [(c[0], c[1]) for c in calls],
          [("stop", "frontend"), ("stop", "backend"), ("compose", "up"), ("start", "backend"), ("start", "frontend")])
    check("start_stack: each part gets the stack's env and its own",
          (calls[2][2]["ORIGIN"], calls[3][2]["ISSUER"], calls[4][2]["SVC_STACK"]),
          ("https://host.test:4330", "https://host.test:4330/realms/app", "dev-stack"))
    ctx.defs["dev-stack"]["prepare"] = 'echo "$ORIGIN" > prepared; exit 3'
    try:
        check("start_stack: a failing prepare dies before anything is stopped or started",
              (dies(started, [other], take=True), calls), (1, []))
        check("start_stack: prepare runs in the worktree with the stack's env",
              (repo / "prepared").read_text().strip(), "https://host.test:4330")
    finally:
        del ctx.defs["dev-stack"]["prepare"]
    check("start_stack: a failing compose up dies before the parts after it",
          (dies(started, [], compose_rc=1), [c[0] for c in calls]), (1, ["compose"]))

    # the commands route stacks
    routed = []
    with stub(Ctx=lambda: ctx, start_stack=lambda c, n, take=False: (routed.append((n, take)), False)[1],
              start_service=lambda c, n, env=None: routed.append((n, "service"))):
        code = dies(svc.cmd_up, [])
        check("up: no names starts each stack and the services outside one, never a part on its own",
              routed, [("dev-stack", False), ("storybook", "service")])
        check("up: a refused stack exits 3, so `svc up x && handover` stops", code, 3)
        routed.clear()
        svc.cmd_restart(["dev-stack"])
        check("restart: a stack is taken over", routed, [("dev-stack", True)])
    stopped = []
    with stub(Ctx=lambda: ctx, stop_part=lambda c, p: stopped.append(p)):
        svc.cmd_stop(["dev-stack"])
    check("stop: a stack stops its load-bearing parts in reverse, never the shared one", stopped, ["frontend", "backend"])

    # a part started on its own still gets its stack's env into the unit
    runs = []
    with stub(is_active=lambda u: False, systemctl=lambda *a, **k: subprocess.CompletedProcess(a, 0, "", ""),
              sh=lambda args, **k: (runs.append(args), subprocess.CompletedProcess(args, 0, "", ""))[1]):
        svc.start_service(ctx, "backend")
    setenv = [runs[0][i + 1] for i, a in enumerate(runs[0]) if a == "--setenv"]
    check("start_service: a part named alone gets its stack's env",
          ("ISSUER=https://host.test:4330/realms/app" in setenv, "SVC_STACK=dev-stack" in setenv, runs[0][3]),
          (True, True, "svc-backend@global.service"))

    # down: what serves this worktree, and nothing another worktree serves
    units = [{"unit": u, "active": "active", "sub": "running"} for u in
             ["svc-backend@global.service", "svc-frontend@global.service", f"svc-storybook@{ctx.slug}.service",
              "svc-tunnel@global.service"]]
    envs = {"svc-backend@global.service": f"SVC_STACK=dev-stack SVC_WORKTREE={top}",
            "svc-frontend@global.service": f"SVC_STACK=dev-stack SVC_WORKTREE={other}",
            f"svc-storybook@{ctx.slug}.service": f"SVC_WORKTREE={top}",
            "svc-tunnel@global.service": f"SVC_WORKTREE={top}"}
    ctx.defs["db"] = {"compose": "dev/compose.yaml"}
    try:
        for owner, want in [(other, False), (top, True)]:
            stops, composed = [], []
            with stub(Ctx=lambda: ctx, list_units=lambda: units,
                      units_props=lambda us, *p: {u: {"Environment": envs[u]} for u in us},
                      systemctl=lambda *a, **k: (stops.append(a[1]) if a[0] == "stop" else None,
                                                 subprocess.CompletedProcess(a, 0, "", ""))[1],
                      compose_labels=lambda: [("app-dev", f"{owner}/{rel}")],
                      compose_action=lambda c, d, action, env=None: composed.append(action)):
                svc.cmd_down([])
            if want:
                check("down: this worktree's units and the stack parts serving it; not the other worktree's part, "
                      "not a singleton", stops, ["svc-backend@global.service", f"svc-storybook@{ctx.slug}.service"])
            check(f"down: a compose service running for {'this' if want else 'another'} worktree is "
                  f"{'stopped' if want else 'left alone'}, a shared one never", composed, ["stop"] if want else [])
    finally:
        del ctx.defs["db"]

    # status: the stack line
    row = {"stack": "dev-stack", "stack_title": "Dev stack", "state": "active/running", "shared": False,
           "url": "https://host.test:4330"}
    with stub(branch_of=lambda wt: "story/x"):
        check("status: one worktree is named with its branch and url", svc.stack_lines([{**row, "wt": top}]),
              [f"\nDev stack [dev-stack]: serving {repo.name} (story/x) at https://host.test:4330"])
        check("status: two worktrees say MIXED; shared and stopped rows do not count", svc.stack_lines([
            {**row, "wt": top}, {**row, "wt": other}, {**row, "wt": "/w/shared", "shared": True},
            {**row, "wt": "/w/stopped", "state": "inactive/dead"}]),
            [f"\nDev stack [dev-stack]: MIXED: other-wt, {repo.name}"])

    # one per machine unless the stack says otherwise
    ctx.defs["dev-stack"]["singleton"] = False
    try:
        check("slug: a stack with singleton = false runs its parts per worktree", svc.unit_for(ctx, "backend"),
              f"svc-backend@{ctx.slug}.service")
    finally:
        del ctx.defs["dev-stack"]["singleton"]

    # compose file handling
    (repo / "My.Dir").mkdir()
    (repo / "My.Dir" / "c.yaml").write_text("services: {}\n")
    check("compose_project: no name: falls back to the folder, as compose does",
          svc.compose_project(ctx, {"compose": "My.Dir/c.yaml"}), "mydir")
    check("compose: a missing overlay file dies",
          dies(svc.compose_files, ctx, {"compose": ["dev/compose.yaml", "dev/missing.yaml"]}), 1)

    # config --json: one shape for every row
    rows = svc.config_json(ctx)["services"]
    check("config --json: every row has the same keys", len({tuple(sorted(r)) for r in rows}), 1)
    by = {r["name"]: r for r in rows}
    check("config --json: a stack row", (by["dev-stack"]["parts"], by["dev-stack"]["load_bearing"], by["dev-stack"]["url"]),
          (["infra", "backend", "frontend"], ["backend", "frontend"], "$ORIGIN"))
    check("config --json: outside a stack, stack is \"\"; a port_base is kept",
          (by["storybook"]["stack"], by["storybook"]["port_base"], by["infra"]["project"]), ("", 6006, "app-dev"))


# ---- stacks ------------------------------------------------------------------
# A stack starts its parts with one environment, from one worktree; its load-bearing parts (every part not
# `shared`) decide whose stack it is. Built on a temp repo: Ctx reads git, and resolve_env runs bash in the worktree.
with tempfile.TemporaryDirectory() as td:
    repo = pathlib.Path(td) / "app"
    (repo / "dev").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    (repo / "dev" / "compose.yaml").write_text("name: app-dev\nservices: {}\n")
    (repo / "dev" / "compose.lan.yaml").write_text("services: {}\n")
    (repo / "services.toml").write_text("""
[dev-stack]
title = "Dev stack"
stack = ["infra", "backend", "frontend"]
env = { ORIGIN = "https://$(echo host.test):4330" }
url = "$ORIGIN"

[infra]
compose = ["dev/compose.yaml", "dev/compose.lan.yaml"]
shared = true

[backend]
cmd = "./run-backend"
env = { ISSUER = "$ORIGIN/realms/app" }

[frontend]
cmd = "./run-frontend"

[storybook]
cmd = "pnpm storybook"
port_base = 6006
""")
    # The fallback parser (a Python before 3.11, as `/usr/bin/env python3` finds on a box with an old system Python)
    # must read a stack exactly as tomllib does, or the stack's list and env tables arrive as plain strings.
    try:
        import tomllib
        text = (repo / "services.toml").read_text()
        check("fallback parser: reads a stack exactly as tomllib does", svc.parse_toml_min(text), tomllib.loads(text))
    except ModuleNotFoundError:
        ok("fallback parser: no tomllib here to compare with — SKIPPED, not verified")
    cwd = os.getcwd()
    os.chdir(repo)
    try:
        ctx = svc.Ctx()
        check("stack: parts in their listed order", svc.stack_parts(ctx, "dev-stack"), ["infra", "backend", "frontend"])
        check("stack: load-bearing = every part not shared", svc.load_bearing(ctx, "dev-stack"), ["backend", "frontend"])
        check("stack: a part is one per machine by default (its stack's slug)", svc.unit_for(ctx, "backend"),
              "svc-backend@global.service")
        check("stack: a service outside any stack keeps its worktree slug", svc.unit_for(ctx, "storybook"),
              f"svc-storybook@{ctx.slug}.service")
        check("stack: compose takes a list of files, base first",
              [pathlib.Path(a).name for a in svc.compose_cmd(ctx, ctx.defs["infra"]) if a.endswith(".yaml")],
              ["compose.yaml", "compose.lan.yaml"])
        check("stack: the compose project is the first file's name:", svc.compose_project(ctx, ctx.defs["infra"]), "app-dev")
        senv = svc.stack_env(ctx, "dev-stack")
        check("stack env: a value is shell-expanded", senv["ORIGIN"], "https://host.test:4330")
        check("stack env: url sees the env before it", senv["SVC_URL"], "https://host.test:4330")
        check("stack env: names the stack and its title", (senv["SVC_STACK"], senv["SVC_STACK_TITLE"]), ("dev-stack", "Dev stack"))
        penv = svc.part_env(ctx, "dev-stack", "backend", senv)
        check("part env: a part's own env sees the stack's", penv["ISSUER"], "https://host.test:4330/realms/app")
        check("part env: only a shared part is marked shared", ("SVC_SHARED" in penv, "SVC_SHARED" in svc.part_env(ctx, "dev-stack", "infra", senv)),
              (False, True))
        # Compose renders the files on every command, so a stop of a stack part needs the stack's env too: without
        # it a file requiring `${ORIGIN:?}` refuses the stop from any shell that has not exported it.
        seen = []
        real_run = svc.subprocess.run
        svc.subprocess.run = lambda args, env=None, **kw: ((seen.append((args, env)), subprocess.CompletedProcess(args, 0))[1]
                                                          if args[0] == "docker" else real_run(args, env=env, **kw))
        try:
            svc.stop_part(ctx, "infra")
        finally:
            svc.subprocess.run = real_run
        check("compose stop: one docker call, both files, the stack's env",
              (len(seen), [a for a in seen[0][0] if a.endswith(".yaml")].__len__(), seen[0][0][-1],
               seen[0][1].get("ORIGIN")), (1, 2, "stop", "https://host.test:4330"))
        cfg = svc.config_json(ctx)
        kinds = {r["name"]: r["kind"] for r in cfg["services"]}
        check("config --json: kinds", kinds, {"dev-stack": "stack", "infra": "compose", "backend": "cmd", "frontend": "cmd", "storybook": "cmd"})
        check("config --json: a part names its stack", next(r["stack"] for r in cfg["services"] if r["name"] == "frontend"), "dev-stack")
        # A value holding a double quote would break out of the quoting it is expanded in: refused, not run.
        try:
            svc.resolve_env(ctx, {"X": 'a"; touch pwned; "'})
            bad("env: a double quote is refused", "resolved instead of dying")
        except SystemExit:
            check("env: a double quote is refused, nothing runs", (repo / "pwned").exists(), False)
        # Stacks do not nest, and a part must be defined.
        ctx.defs["outer"] = {"stack": ["dev-stack"]}
        try:
            svc.stack_parts(ctx, "outer")
            bad("stack: a stack inside a stack is refused", "accepted")
        except SystemExit:
            ok("stack: a stack inside a stack is refused")
        ctx.defs["broken"] = {"stack": ["nope"]}
        try:
            svc.stack_parts(ctx, "broken")
            bad("stack: an undefined part is refused", "accepted")
        except SystemExit:
            ok("stack: an undefined part is refused")
        del ctx.defs["outer"], ctx.defs["broken"]
        run_stack_behaviour(ctx, repo)
    finally:
        os.chdir(cwd)

print(f"\n  {PASS} passed, {FAIL} failed")
sys.exit(0 if FAIL == 0 else 1)
