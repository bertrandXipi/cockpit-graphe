# cockpit-graphe

A local control panel to run 12 to 18 Claude Code sessions in parallel **from what they deliver**,
not from their terminals. Each session ends by filing a JSON report; the server validates it against a
schema, checks the deliverable on disk, updates a task graph and keeps a per-project memory.

![Graph view: task boxes per session, dependency arrows, states (screenshot with fictitious projects)](docs/preview.png)

*Screenshots use fictitious projects (`boutique-a`, `chocolatier-b`, `atelier-c`) in a throwaway database.
The UI is in French.*

## Why

With a dozen agent sessions open, the bottleneck is the human: switching terminals to find out who is done,
who is stuck and who claims success without proof. Here a session is only "done" when a check grid passes.

## How it works

| Part | What it does | Where |
|---|---|---|
| **Report contract** | End-of-session report (`state`, `summary`, `deliverable` path, `verified` + proof, `next step`, `blocker`, `learnings`, `scratchpad`). A JSON Schema interpreter plus disk checks; a refused report returns French error messages that are typed back into the session. | `schema/rapport.schema.json`, `noyau.valider_rapport` |
| **Task graph** | One box per session; arrow A -> B means B waits for A. Cycles refused. | `noyau.creer_noeud`, `lier` |
| **State machine** | `en_attente -> pret -> actif -> a_valider -> termine`, plus `bloque`. Downstream boxes become ready when inputs are done; "done" is reachable **only** through the DoD engine. | `noyau.TRANSITIONS`, `propager` |
| **Strict WIP** | At most 3 active boxes; the 4th is refused. | `noyau.WIP_MAX` |
| **DoD engine** | Check types: `fichier` (min size), `contient`, `json` (keys), `image` (resolution), `video` (duration, height via ffprobe), `http` (local only), `commande` (tests, run only on click). | `noyau.verifier_noeud` |
| **External memory** | Durable learnings extracted from reports, de-duplicated and weighted when another session repeats them, plus a key/value scratchpad per project. Injected into the next brief. | `graphe.py memoire`, `noyau.brief` |
| **Alerts** | Two sessions on one project, session waiting for the human > 30 min, blocked > 2 h, delivered but unverified, WIP exceeded, blocked dependency. | `noyau.alertes` |
| **Chaining** | A box set to "launch on its own" is started by the server within 15 s of its input passing, with the input deliverable and the project memory in its brief. | `serveur.py` |

### Self-improvement, proposals only

- **Failures -> rules** (`ameliorer.py`): refused reports, red grids and blockers are grouped by family over 7 days;
  a family seen twice yields a proposed brief rule. The human accepts, edits or refuses.
- **AutoResearch on the brief** (`autoresearch.py`, `mesure.py`, in the spirit of Karpathy's autoresearch):
  `modele-brief.md` is the only text the loop may rewrite; `mesure.py` scores it (share of first-try valid reports
  and first-try green grids) and is never touched by the loop. A variant goes to every other session; after 8 scored
  sessions each, it replaces the brief only if it wins by at least 5 points.
- **Work templates** (`modeles.py`): a finished multi-box chain can be saved and recreated on another project.

Model calls (`claude -p --model claude-haiku-...`) strip any API key from the environment so they run on the
subscription, never on a pay-per-use key.

![Overview: delivered and verified, blocked, unverified, alerts (fictitious data)](docs/overview.png)

## Run

Python 3 standard library and SQLite only, no dependency.

```bash
python3 serveur.py                         # http://127.0.0.1:8785  (GRAPHE_PORT, GRAPHE_DB to override)
python3 graphe.py deposer rapport.json     # file a report (exit code 1 + errors if refused)
python3 graphe.py memoire <project>        # memory for a new session
python3 -m unittest -v tests/test_noyau.py # tests on a throwaway database
sh deploy/installer.sh                     # optional: macOS launchd service
```

It is designed to sit next to a separate local "cockpit" (port 8780) that lists live terminal sessions and can type
into them; without it the graph, reports, memory and DoD engine still work, and the UI shows "cockpit unreachable".
Projects are folders under `~/Sites`.

## Stack

Python 3 (http.server, sqlite3), a single-file HTML/JS front end, launchd for the service.

## Human x AI

Bertrand defined the problem (supervising many agent sessions by their output), the rules (no "done" without a
passing check grid, WIP limit of 3, the system only proposes and never edits its own instructions) and validated
or rejected each proposal. Claude Code sessions wrote the server, the schema validator, the UI and the tests,
and filed their own reports through it while it was being built.

Licence: MIT.
