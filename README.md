# svc

Worktree-aware manager for long-running dev processes (dev servers, DBs,
tunnels), built as a thin layer over the **systemd user instance** — the
daemon that already runs on every Linux box. Made for machines where several
Claude Code / agent sessions and a human share the same repos and worktrees.

- **One global registry.** `svc status` shows every managed process on the
  machine, whichever session or worktree started it. Sessions reuse instead
  of re-spawning; nothing dies with a session.
- **Definitions in the repo.** `services.toml` at the repo root declares
  `dev-server`, `db`, `tunnel`, … Committed, shared, per-repo.
- **Worktrees are first-class.** Each worktree of a repo gets its own unit
  (`svc-dev-server@repo-branch-ab12`) and a stable, distinct `$PORT`
  (`port_base` + allocation). `singleton = true` opts a service out.
- **Ad-hoc with an owner.** `svc run -- cmd` tags the unit with the starting
  (Claude) process's PID + start-time; a 1-minute gc timer reaps units whose
  owner is gone, and anything whose worktree was deleted.
- **Humans included.** Same CLI, plus a tiny web UI on `127.0.0.1:9099` —
  socket-activated, so it costs zero resources until opened and exits when
  idle. Remote: `ssh -L 9099:127.0.0.1:9099 <host>`.
- **Nothing dangles.** systemd cgroups: stopping a unit kills the whole
  process tree, double-forked daemons included. Idle footprint of svc
  itself: zero (no daemon of its own).

## Install (Linux)

```bash
git clone <this repo> ~/Development/svc
~/Development/svc/install.sh      # symlinks CLI, enables gc timer + web socket, enables linger
```

Requires: systemd ≥ 246 (user instance), python3, git. macOS is not
supported (no systemd) — use docker compose / pm2 there.

## Use

```bash
svc status                # what's running, machine-wide
svc up                    # start everything in ./services.toml
svc up dev-server         # or one service; idempotent; prints PORT
svc logs dev-server -f
svc restart dev-server
svc down                  # stop what serves this worktree (shared stack parts stay up)
svc run --name tun -- npx localtunnel --port 3000   # ad-hoc, auto-reaped
```

`services.toml`:

```toml
[dev-server]
cmd = "npm run dev"        # receives PORT / SVC_PORT
port_base = 3000

[db]
compose = "docker/docker-compose.yml"   # passthrough to docker compose

[tunnel]
cmd = "cloudflared tunnel run dev"
singleton = true           # one per machine
```

A **stack** starts everything one thing needs from one worktree, with one
environment, and says which worktree and branch it serves:

```toml
[dev-stack]
title = "Dev stack"
stack = ["infra", "backend", "frontend"]          # start order
env = { ORIGIN = "https://$(hostname -f):4330" }   # shell-expanded once, given to every part
url = "$ORIGIN"
prepare = "./dev/setup.sh"                        # optional, runs in the worktree first

[infra]
compose = ["dev/compose.yaml", "dev/compose.lan.yaml"]
shared = true            # serves any worktree's code: not load-bearing

[backend]
cmd = "./gradlew bootRun"
env = { ISSUER = "$ORIGIN/realms/app" }

[frontend]
cmd = "pnpm dev"
```

- `svc up dev-stack` runs `prepare`, then starts the parts in order. A stack's
  parts are one per machine unless the stack says `singleton = false`. When
  the stack already serves another worktree, `up` starts nothing and exits 3.
- `svc restart dev-stack` from another worktree takes it over: the parts not
  marked `shared` (the load-bearing ones) restart from there. Compose brings
  the shared ones up from there too, which recreates only the containers whose
  definition differs in that worktree (a bind mount of its files, say); the
  rest keep running.
- `svc stop dev-stack` stops the load-bearing parts and leaves the shared ones
  running. `svc down` stops them too when they serve this worktree.
- `svc status` prints, under its table, `Dev stack [dev-stack]: serving
  <worktree> (<branch>) at <url>`, or `MIXED:` when the load-bearing parts run
  from different worktrees.
- `svc config --json` gives the definitions to tools: one row per definition,
  every row with the same keys; a stack's `url` there is its unexpanded
  template.
- `env` values, `prepare` and `cmd` run through bash in the worktree, on `stop`
  too (compose renders its files with the stack's env on every command): a
  `services.toml` is code, as a `package.json` script is.
- Write an inline table (`env = { … }`) on one line. On a Python before 3.11 (no
  `tomllib`) svc reads the common subset itself and refuses, with the line
  number, anything outside it.

## Claude Code integration

`skills/dev-services/` contains a `dev-services` skill teaching sessions to check
`svc status` first and never start long-running processes directly.
Symlink it into your profile:

```bash
# as a plugin (recommended): /plugin marketplace add mzvonar/claude-skills-public → /plugin install svc@claude-skills-public
# or from a checkout:        claude --plugin-dir <checkout>
# legacy symlink:            ln -s <checkout>/skills/dev-services ~/.claude/skills/dev-services
```

## Layout

```
bin/svc            CLI (python3, stdlib only)
web/svc-web.py     web UI (stdlib only, socket-activated)
units/             svc-gc.{service,timer}, svc-web.{socket,service}
skills/dev-services/SKILL.md   Claude Code skill (plugin: .claude-plugin/plugin.json)
scripts/plugin-freshness.sh    the skill's opening staleness check — a COPY of the canonical
                               one in mzvonar/claude-skills-public (`scripts/`). Change it
                               THERE first; the self-test compares the two line for line
                               whenever that checkout sits beside this one.
scripts/tests/svc.test.py      self-test: the /proc ownership walk, pid reuse, the user-bus
                               fallback, install.sh's probe order, the skill's wiring, the
                               TOML fallback parser, and what a stack does (start, refuse,
                               take over, stop, down, status)
install.sh
```

Run the self-test after touching `bin/svc`, `install.sh` or the skill. It needs git and
bash, and starts nothing: the process tree it walks is synthetic, systemd and Docker are
stubbed, and the stack tests run in a temporary git repository:

```bash
python3 scripts/tests/svc.test.py
```

State lives in `~/.local/state/svc/ports.json` (port allocations);
everything else is queried live from systemd. Logs via
`journalctl --user -u 'svc-*'`.
