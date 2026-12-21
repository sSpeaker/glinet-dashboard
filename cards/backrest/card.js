// Backrest (restic): the tile and card show how many plans are healthy and when the last backup ran;
// the details list every plan (last run, result, size, next run), the repositories and recent hooks.
(() => {
  const STATUS = {
    STATUS_SUCCESS: "ok", STATUS_WARNING: "warnings", STATUS_ERROR: "failed",
    STATUS_SYSTEM_CANCELLED: "cancelled", STATUS_USER_CANCELLED: "cancelled",
  };
  const ago = (now, t) => (t ? durationAgo(now - t) : "never");
  const durationAgo = s => (s < 90 ? "just now" : s < 5400 ? `${Math.round(s / 60)} min ago` : s < 172800 ? `${Math.round(s / 3600)} h ago` : `${Math.round(s / 86400)} days ago`);
  const when = t => (t ? new Date(t * 1000).toLocaleString("en-GB", { weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" }) : "–");
  // "85 min ago" -> number and a small unit, like the other big numbers (as one string it runs into the next column)
  const split = s => { const m = /^(\d+) (.+)$/.exec(s); return m ? [m[1], m[2]] : s; };
  const DAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
  // "30 4 * * *" -> "daily 04:30", "0 6 * * 0" -> "Sun 06:00"; anything else stays a cron expression
  const human = cron => {
    const f = String(cron || "").split(" ");
    if (f.length === 5 && /^\d+$/.test(f[0]) && /^\d+(,\d+)+$/.test(f[1]) && f.slice(2).join("") === "***") {
      const hours = f[1].split(",");   // "5 4,10,16,22 * * *" -> "every 6 h"
      return 24 % hours.length === 0 ? `every ${24 / hours.length} h` : `${hours.length}× daily`;
    }
    if (f.length !== 5 || !/^\d+$/.test(f[0]) || !/^\d+$/.test(f[1]) || f[2] !== "*" || f[3] !== "*") return cron;
    const t = `${f[1].padStart(2, "0")}:${f[0].padStart(2, "0")}`;
    if (f[4] === "*") return `daily ${t}`;
    const d = f[4].split(",").map(x => DAYS[+x % 7]);
    return d.includes(undefined) ? cron : `${d.join(", ")} ${t}`;
  };
  const dests = d => [...new Set(d.plans.map(p => p.dest))];
  const sets = d => {
    const out = new Map();
    for (const p of d.plans) {
      if (!out.has(p.name)) out.set(p.name, { name: p.name, what: p.what, plans: {} });
      out.get(p.name).plans[p.dest] = p;
    }
    return [...out.values()];
  };
  const cell = (d, p, h) => {
    if (!p) return "–";
    const box = h.el("div");
    const top = p.running ? "⟳ running" : !p.last ? (p.queued ? "queued" : "not yet") :
      p.last.status === "STATUS_SUCCESS" ? `✓ ${durationAgo(d.now - p.last.time)}` : null;
    box.append(top ? h.el("div", "", top) : h.warn(`✗ ${STATUS[p.last.status] || p.last.status} ${durationAgo(d.now - p.last.time)}`, p.last.message || ""));
    box.append(h.el("div", "muted", [human(p.schedule), p.size && h.bytes(p.size).join(" ")].filter(Boolean).join(" · ")));
    return box;
  };
  const healthy = p => p.last && (p.last.status === "STATUS_SUCCESS" || p.last.status === "STATUS_WARNING");
  const newest = d => Math.max(0, ...d.plans.map(p => p.last_ok || 0));
  const state = (p, h) => {
    if (p.running) return "running";
    if (!p.last) return p.queued ? "queued" : "–";
    const s = STATUS[p.last.status] || p.last.status;
    return p.last.status === "STATUS_SUCCESS" ? s : h.warn(s, p.last.message || "");
  };

  Cards.register("backrest", {
    tile(d) {
      const ok = d.plans.filter(healthy).length, running = d.plans.filter(p => p.running).length;
      return [`${ok}/${d.plans.length} ok`, running && `${running} running`, newest(d) && durationAgo(d.now - newest(d))].filter(Boolean).join(" · ");
    },
    render(body, d, h) {
      const ok = d.plans.filter(healthy).length;
      body.append(h.stats([
        ["Plans OK", `${ok}/${d.plans.length}`],
        ["Last backup", newest(d) ? split(durationAgo(d.now - newest(d))) : "never"],
        ["Failed 30 d", String(d.plans.reduce((a, p) => a + p.failed30, 0))],
      ]));
      const lines = h.el("div", "backrest-dests");  // one block: the card body spreads its parts over a tall card
      for (const dest of dests(d)) {
        const ps = d.plans.filter(p => p.dest === dest), good = ps.filter(healthy).length;
        const bad = ps.filter(p => p.last && p.last.status === "STATUS_ERROR").map(p => p.name);
        lines.append(h.line([`${dest}: ${good}/${ps.length} ok`, bad.length && h.warn(`failed: ${bad.join(", ")}`),
                            ps.some(p => p.running) && `running: ${ps.filter(p => p.running).map(p => p.name).join(", ")}`]));
      }
      // What is backed up: one dot per data set, the worst of its destinations (the same rules as the alerts)
      const grid = h.el("div", "backrest-sets"), rank = { critical: 3, warning: 2, good: 1 };
      for (const set of sets(d)) {
        const ps = Object.values(set.plans), worst = ps.reduce((a, p) => ((rank[p.level] || 0) > (rank[a] || 0) ? p.level : a), "");
        const row = h.el("div", "backrest-set");
        row.append(h.el("i", `sdot ${worst}`), h.el("span", null, set.name));
        row.dataset.hint = ps.map(p => `${p.dest}: ${p.running ? "running" : p.last_ok ? `last success ${durationAgo(d.now - p.last_ok)}` : "no successful run yet"}` +
          (p.last && p.last.status !== "STATUS_SUCCESS" ? ` · newest run ${STATUS[p.last.status] || p.last.status}` : "")).join("\n");
        grid.append(row);
      }
      body.append(grid, lines);
    },
    details(body, d, h) {
      const where = dests(d);
      body.append(h.heading("What is backed up where"), h.table(["Data", "What", ...where],
        sets(d).map(s => [s.name, h.cut(s.what, 70), ...where.map(w => cell(d, s.plans[w], h))])));
      body.append(h.note("✓ last successful run · schedule · size of the latest snapshot. Hover a failure for the error."));
      body.append(h.heading(`Backrest plans · ${d.plans.length}`), h.table(["Plan", "Data → where", "Schedule", "Last run", "Result", "Added", "Snapshot size", "Next"],
        d.plans.map(p => [
          p.id, `${p.name} → ${p.dest}`, human(p.schedule),
          p.last ? ago(d.now, p.last.time) : "never",
          state(p, h),
          p.last ? h.bytes(p.last.added).join(" ") : "–",
          p.size ? h.bytes(p.size).join(" ") : "–",
          when(p.next),
        ])));
      body.append(h.heading(`Repositories · ${d.repos.length}`), h.table(["Repository", "Where", "Latest snapshot", "Backups 30 d", "Added 30 d", "Last check", "Last prune"],
        d.repos.map(r => [
          r.id, r.label, h.bytes(r.size).join(" "),
          r.failed30 ? h.warn(`${r.ok30} ok, ${r.failed30} failed`) : `${r.ok30} ok`,
          h.bytes(r.added30).join(" "),
          r.check ? (r.check.status === "STATUS_ERROR" ? h.warn(`failed ${ago(d.now, r.check.time)}`, r.check.message) : ago(d.now, r.check.time)) : "not yet",
          r.prune ? (r.prune.status === "STATUS_ERROR" ? h.warn(`failed ${ago(d.now, r.prune.time)}`, r.prune.message) : ago(d.now, r.prune.time)) : "not yet",
        ])));
      if (d.hooks.length) {
        body.append(h.heading(`Hooks · last 7 days`), h.table(["Hook", "Ran", "Result"], d.hooks.map(k => [
          k.name, ago(d.now, k.time), k.status === "STATUS_SUCCESS" ? "ok" : h.warn(STATUS[k.status] || k.status, k.message),
        ])));
      }
    },
  });
})();
