"""Backrest (restic): every backup plan with its last run, size and next run; failed or overdue backups as alerts.

Config (services.yaml), as a card or as the widget of a service tile:
    widget:
      type: backrest
      url: http://192.168.8.20:9898        # the Backrest web UI address
      username: homepage                   # a Backrest user (Backrest has no read-only users: give it its own one)
      password_env: BACKREST_PASS          # the password itself goes into this environment variable
      grace_hours: 12                      # optional: how late a scheduled backup may be before a warning
      ignore_plans: []                     # optional: plan ids that never raise alerts
      alerts: false                        # optional: no alerts from this one (e.g. a tile next to a card of the same Backrest)
      storage: http://192.168.8.20:9100    # optional: node_exporter of the Backrest host with backrest-storage-textfile:
                                           #   space each repository takes and free space on its storage
      names:                               # optional: readable names; plans with the same name form one row of the
        repos:                             #   "what goes where" table, one column per repository name
          local: Seagate disk
          gdrive: Google Drive
        plans:
          apps-local: {name: App data, what: "/DATA/AppData, /etc"}
          apps-gdrive: {name: App data}    # `what` defaults to the plan's paths

Space used and free: Backrest does not know them, so backrest-storage-textfile (next to this file, with its
.service / .timer) measures each repository with rclone every 15 minutes on the Backrest host and hands the numbers
to node_exporter's textfile collector; `storage:` is that node_exporter. Install on the Backrest host:
    install -m 755 backrest-storage-textfile /usr/local/bin/
    install -m 644 backrest-storage-textfile.service backrest-storage-textfile.timer /etc/systemd/system/
    systemctl daemon-reload && systemctl enable --now backrest-storage-textfile.timer

Read-only: POST /v1.Authentication/Login, then /v1.Backrest/GetConfig (plans, schedules, repos),
GetSummaryDashboard (last backups per plan and repo) and GetOperations (the last checks, prunes and hooks).

Alerts: the newest finished backup of a plan failed (critical) or ended with warnings; a plan has had no successful
backup for longer than its schedule allows plus grace_hours (warning; critical after twice that); the newest repository
check failed (critical) or prune failed (warning); a hook (e.g. a script that collects configs) failed in the last day
and no backup of its plan has succeeded since.
"""
import re
import time

TYPE = "backrest"
TITLE = "Backups"
INTERVAL = 60

DAY = 86400
FINISHED = ("STATUS_SUCCESS", "STATUS_WARNING", "STATUS_ERROR", "STATUS_SYSTEM_CANCELLED", "STATUS_USER_CANCELLED")


def check(options):
    url = str(options.get("url") or "")
    if not url.startswith(("http://", "https://")):
        raise ValueError("url must be the Backrest address, e.g. http://192.168.8.20:9898")
    if not options.get("username") or not options.get("password_env"):
        raise ValueError("username and password_env are required (Backrest's API needs a login)")
    options["grace_hours"] = float(options.get("grace_hours", 12))
    ignore = options.get("ignore_plans") or []
    if not isinstance(ignore, list):
        raise ValueError("ignore_plans must be a list of plan ids")
    options["ignore_plans"] = [str(p) for p in ignore]
    options["alerts"] = options.get("alerts", True) is not False
    storage = str(options.get("storage") or "")
    if storage and not storage.startswith(("http://", "https://")):
        raise ValueError("storage must be the node_exporter address, e.g. http://192.168.8.20:9100")
    options["storage"] = storage.rstrip("/")
    names = options.get("names") or {}
    if not isinstance(names, dict):
        raise ValueError("names must have repos: and plans: maps")
    repos, plans = names.get("repos") or {}, names.get("plans") or {}
    if not isinstance(repos, dict) or not isinstance(plans, dict):
        raise ValueError("names.repos and names.plans must be maps of id: name")
    options["repo_names"] = {str(k): str(v) for k, v in repos.items()}
    options["plan_names"] = {}
    for k, v in plans.items():
        v = v if isinstance(v, dict) else {"name": v}
        options["plan_names"][str(k)] = {"name": str(v.get("name") or k), "what": str(v.get("what") or "")}
    return options


def _login(ctx):
    resp = ctx.request("POST", ctx.url("/v1.Authentication/Login"),
                       json_body={"username": ctx.options["username"], "password": ctx.secret("password") or ""})
    body = resp.json() if resp.status == 200 else {}
    if resp.status in (400, 401, 403) or (resp.status == 200 and not body.get("token")):
        ctx.pause("login refused: check username and password_env")
        raise RuntimeError("login refused: check username and password_env")
    if not body.get("token"):
        raise RuntimeError(f"login failed: HTTP {resp.status}")
    ctx.memory["token"] = body["token"]


def _call(ctx, method, body=None):
    if "token" not in ctx.memory:
        _login(ctx)
    for attempt in range(2):
        resp = ctx.request("POST", ctx.url(f"/v1.Backrest/{method}"), json_body=body or {}, timeout=15,
                           headers={"Authorization": f"Bearer {ctx.memory['token']}"})
        if resp.status in (401, 403) and attempt == 0:  # token expired or Backrest restarted with a new key
            _login(ctx)
            continue
        if resp.status != 200:
            raise RuntimeError(f"HTTP {resp.status} for {method}")
        return resp.json()


def _period(cron):
    """Seconds between two runs of a 5-field cron schedule (rough: daily, weekly or monthly); None = no schedule."""
    parts = str(cron or "").split()
    if len(parts) != 5:
        return None
    minute, hour, dom, month, dow = parts
    if month != "*" or dom != "*":
        return 31 * DAY
    if dow != "*":
        return 7 * DAY / max(1, len(dow.split(",")))
    if hour == "*" or "/" in hour or "," in hour:
        return DAY / 4
    return DAY


def _schedule(plan):
    s = plan.get("schedule") or {}
    if s.get("disabled"):
        return None, "manual"
    if s.get("cron"):
        return _period(s["cron"]), s["cron"]
    if s.get("maxFrequencyDays"):
        return int(s["maxFrequencyDays"]) * DAY, f"every {s['maxFrequencyDays']} d"
    if s.get("maxFrequencyHours"):
        return int(s["maxFrequencyHours"]) * 3600, f"every {s['maxFrequencyHours']} h"
    return None, "manual"


def _recent(summary):
    """The recentBackups columns as rows, newest first."""
    rb = summary.get("recentBackups") or {}
    rows = [{"flow": int(f), "time": int(t) / 1000, "duration": int(d) / 1000, "status": s, "added": int(b)}
            for f, t, d, s, b in zip(rb.get("flowId", []), rb.get("timestampMs", []), rb.get("durationMs", []),
                                     rb.get("status", []), rb.get("bytesAdded", []))]
    return sorted(rows, key=lambda r: r["time"], reverse=True)


def _kind(op):
    for k in op:
        if k.startswith("operation") and k != "operationId":
            return k[len("operation"):].lower()
    return "?"


def poll(ctx):
    config = _call(ctx, "GetConfig")
    summary = _call(ctx, "GetSummaryDashboard")
    # The whole log once (monthly checks must be found), then only the newest operations, merged into memory.
    first = "log" not in ctx.memory
    ops = _call(ctx, "GetOperations", {"selector": {}, "lastN": "3000" if first else "300"}).get("operations", [])
    now = time.time()

    log = ctx.memory.setdefault("log", {"messages": {}, "tasks": {}, "hooks": {}})
    messages = log["messages"]  # flow id -> error text of a backup
    last_task = log["tasks"]  # (repo, kind) -> newest finished check / prune
    hooks = log["hooks"]  # hook name -> newest finished run
    for stale in [f for f in messages if f < max(messages, default=0) - 5000]:
        del messages[stale]
    for op in sorted(ops, key=lambda o: int(o.get("unixTimeStartMs") or 0)):
        kind, status = _kind(op), op.get("status", "")
        if status not in FINISHED:
            continue
        end = int(op.get("unixTimeEndMs") or op.get("unixTimeStartMs") or 0) / 1000
        text = (op.get("displayMessage") or "").strip().splitlines()
        text = text[0][:200] if text else ""
        if kind == "backup" and status != "STATUS_SUCCESS":
            messages[int(op.get("flowId") or 0)] = text
        elif kind in ("check", "prune"):
            last_task[(op.get("repoId", ""), kind)] = {"status": status, "time": end, "message": text}
        elif kind == "runhook":
            name = (op.get("operationRunHook") or {}).get("name") or "hook"
            hooks[f"{op.get('planId') or op.get('repoId', '')}: {name}"] = {"status": status, "time": end, "message": text,
                                                                             "plan": op.get("planId", "")}

    repo_info = {r["id"]: r for r in config.get("repos", [])}
    repo_names, plan_names = ctx.options.get("repo_names", {}), ctx.options.get("plan_names", {})

    def repo_label(rid):
        if rid in repo_names:
            return repo_names[rid]
        uri = (repo_info.get(rid) or {}).get("uri", "")
        if uri.startswith("/"):
            return f"disk {uri}"
        return " ".join(uri.split(":")[:2]) if uri.startswith("rclone:") else uri.split(":")[0] or rid
    plan_sum = {p["id"]: p for p in summary.get("planSummaries", [])}
    plans = []
    seen = ctx.memory.setdefault("seen", {})  # plan id -> when this card first saw it (a new plan is not overdue yet)
    for p in config.get("plans", []):
        seen.setdefault(p["id"], now)
        period, sched = _schedule(p)
        s = plan_sum.get(p["id"], {})
        recent = _recent(s)
        done = [r for r in recent if r["status"] in FINISHED]
        last = done[0] if done else None
        ok = next((r for r in done if r["status"] in ("STATUS_SUCCESS", "STATUS_WARNING")), None)
        label = plan_names.get(p["id"], {})
        paths = [x.rstrip("/").rsplit("/", 1)[-1] or x for x in p.get("paths", [])]
        plans.append({
            "id": p["id"], "repo": p.get("repo", ""), "schedule": sched, "period": period,
            "name": label.get("name") or p["id"], "what": label.get("what") or ", ".join(paths),
            "dest": repo_label(p.get("repo", "")),
            "running": any(r["status"] == "STATUS_INPROGRESS" for r in recent),
            "queued": any(r["status"] == "STATUS_PENDING" for r in recent),
            "last": last and {"time": last["time"], "status": last["status"], "added": last["added"],
                              "duration": last["duration"], "message": messages.get(last["flow"], "")},
            "last_ok": ok["time"] if ok else None,
            "seen": seen[p["id"]],
            "next": int(s.get("nextBackupTimeMs") or 0) / 1000 or None,
            "size": int(s.get("protectedBytes") or 0),
            "snapshots": int(s.get("totalSnapshots") or 0),
            "ok30": int(s.get("backupsSuccessLast30days") or 0),
            "failed30": int(s.get("backupsFailed30days") or 0),
            "added30": int(s.get("bytesAddedLast30days") or 0),
        })
    for p in plans:  # the card's status dot of each plan, by the same rules as its alerts
        levels = {a["level"] for a in _plan_alerts(p, now, ctx.options["grace_hours"] * 3600)}
        p["level"] = "critical" if "critical" in levels else "warning" if levels else "good" if p["last_ok"] else ""
    order = {pid: n for n, pid in enumerate(plan_names)}  # rows as listed under names.plans, the rest after them
    plans.sort(key=lambda p: (order.get(p["id"], len(order)), p["id"]))
    repos = []
    for r in summary.get("repoSummaries", []):
        uri = (repo_info.get(r["id"]) or {}).get("uri", "")
        where = "local disk" if uri.startswith("/") else uri.split(":")[0] if ":" in uri else uri
        if where == "rclone":  # rclone:<remote>:<path>: name the remote
            where = f"rclone {uri.split(':')[1]}" if uri.count(":") >= 2 else "rclone"
        repos.append({"id": r["id"], "where": where, "label": repo_label(r["id"]), "size": int(r.get("protectedBytes") or 0),
                      "ok30": int(r.get("backupsSuccessLast30days") or 0), "failed30": int(r.get("backupsFailed30days") or 0),
                      "added30": int(r.get("bytesAddedLast30days") or 0),
                      "check": last_task.get((r["id"], "check")), "prune": last_task.get((r["id"], "prune"))})
    storage = {"error": None, "time": None}
    if ctx.options["storage"]:
        try:
            sizes, storage["time"] = _storage(ctx)
            for r in repos:
                r.update(sizes.get(r["id"], {}))
            if not sizes:
                storage["error"] = "no backrest_* metrics: is backrest-storage-textfile running?"
        except Exception as exc:  # a missing number must not take the whole card down
            storage["error"] = f"storage: {exc}"
    # hooks of the last week, only of plans that still exist (a renamed or removed plan keeps its old runs in the log)
    current = {p["id"] for p in plans}
    return {"now": now, "plans": plans, "repos": repos, "storage": storage,
            "hooks": [dict(v, name=k) for k, v in sorted(hooks.items())
                      if now - v["time"] < 7 * DAY and (not v["plan"] or v["plan"] in current)]}


def _ago(seconds):
    seconds = max(0, seconds)
    if seconds < 5400:
        return f"{seconds / 60:.0f} min"
    if seconds < 2 * DAY:
        return f"{seconds / 3600:.0f} h"
    return f"{seconds / DAY:.0f} days"


STORAGE_METRICS = {"backrest_repo_bytes": "used", "backrest_storage_free_bytes": "free", "backrest_storage_total_bytes": "total"}


def _storage(ctx):
    """{repo id: {used, free, total}} and the age of the numbers, from node_exporter (backrest-storage-textfile)."""
    resp = ctx.request("GET", ctx.options["storage"] + "/metrics", timeout=10)
    if resp.status != 200:
        raise ValueError(f"node_exporter answered HTTP {resp.status}")
    out, mtime = {}, None
    for line in resp.text().splitlines():
        if line.startswith("backrest_"):
            m = re.match(r'(\w+)\{repo="((?:[^"\\]|\\.)*)"\}\s+(\S+)', line)
            if m and m[1] in STORAGE_METRICS:
                out.setdefault(m[2].replace('\\"', '"').replace("\\\\", "\\"), {})[STORAGE_METRICS[m[1]]] = float(m[3])
        elif line.startswith("node_textfile_mtime_seconds") and "backrest_storage.prom" in line:
            mtime = float(line.rsplit(None, 1)[1])
    return out, mtime


def _plan_alerts(p, now, grace):
    """The alerts of one plan: failed or warnings on its newest run, overdue for its schedule."""
    out, last = [], p["last"]
    if last and last["status"] == "STATUS_ERROR":
        out.append({"id": f"failed:{p['id']}", "level": "critical",
                    "text": f"backup {p['name']} → {p['dest']} failed{': ' + last['message'] if last['message'] else ''}"})
    elif last and last["status"] == "STATUS_WARNING":
        out.append({"id": f"warning:{p['id']}", "level": "warning", "text": f"backup {p['name']} → {p['dest']} finished with warnings"})
    if p["period"] and not p["running"]:
        if p["last_ok"] is None:
            # never succeeded: overdue only once a whole period (plus grace) has passed since the plan appeared
            if not p["queued"] and now - p["seen"] > p["period"] + grace:
                out.append({"id": f"stale:{p['id']}", "level": "warning", "text": f"backup {p['name']} → {p['dest']}: no successful run yet"})
        else:
            age = now - p["last_ok"]
            if age > 2 * p["period"] + grace:
                out.append({"id": f"stale:{p['id']}", "level": "critical", "text": f"backup {p['name']} → {p['dest']}: last success {_ago(age)} ago"})
            elif age > p["period"] + grace:
                out.append({"id": f"stale:{p['id']}", "level": "warning", "text": f"backup {p['name']} → {p['dest']}: last success {_ago(age)} ago"})
    return out


def alerts(data, options):
    if not options["alerts"]:
        return []
    out, now, grace = [], data["now"], options["grace_hours"] * 3600
    for p in data["plans"]:
        if p["id"] not in options["ignore_plans"]:
            out += _plan_alerts(p, now, grace)
    for r in data["repos"]:
        c, pr = r["check"], r["prune"]
        if c and c["status"] == "STATUS_ERROR":
            out.append({"id": f"check:{r['id']}", "level": "critical",
                        "text": f"repository {r['label']} ({r['id']}): integrity check failed{': ' + c['message'] if c['message'] else ''}"})
        if pr and pr["status"] == "STATUS_ERROR":
            out.append({"id": f"prune:{r['id']}", "level": "warning", "text": f"repository {r['label']} ({r['id']}): prune failed"})
    last_ok = {p["id"]: p["last_ok"] or 0 for p in data["plans"]}
    for hk in data["hooks"]:
        # a failed hook counts until a later backup of its plan succeeds, for a day at most
        if hk["status"] == "STATUS_ERROR" and now - hk["time"] < DAY and hk["time"] > last_ok.get(hk["plan"], 0):
            out.append({"id": f"hook:{hk['name']}", "level": "warning",
                        "text": f"backup hook {hk['name']} failed{': ' + hk['message'] if hk['message'] else ''}"})
    return out
