/* Titan live board. Reads /api/activity (password header) and shows the day hour by hour. Refreshes every minute. No framework. */
(() => {
  const $ = (s, el = document) => el.querySelector(s);
  const h = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const ago = (iso) => { if (!iso) return "—"; const s = (Date.now() - new Date(iso)) / 1000; if (s < 90) return "just now"; if (s < 3600) return Math.round(s / 60) + " min ago"; if (s < 86400) return Math.round(s / 3600) + " h ago"; return Math.round(s / 86400) + " d ago"; };
  const hourLabel = (n) => (n === 0 ? "12 am" : n < 12 ? n + " am" : n === 12 ? "12 pm" : n - 12 + " pm");
  const dayLabel = (d, long) => new Date(d + "T12:00:00").toLocaleDateString("en-US", long ? { weekday: "long", month: "long", day: "numeric" } : { weekday: "short", month: "short", day: "numeric" });
  const timeET = (iso) => new Date(iso).toLocaleTimeString("en-US", { timeZone: "America/New_York", hour: "numeric", minute: "2-digit" });
  const dateET = (iso) => new Date(iso).toLocaleDateString("en-CA", { timeZone: "America/New_York" });
  const money = (n) => "$" + Math.round(n).toLocaleString("en-US");
  const MEASURES = [["worked", "Leads worked on"], ["emails", "Emails sent"], ["approved", "Approved"], ["skipped", "Skipped"], ["offers", "Offers sent"]];

  let data = null, picked = null, local = null, measure = "all";
  try { measure = localStorage.getItem("titan_live_measure") || "all"; } catch {}
  const key = () => { try { return localStorage.getItem("titan_key") || ""; } catch { return ""; } };

  async function load() {
    if (local === null) { try { local = !!(await (await fetch("/api/health", { cache: "no-store" })).json()).local; } catch { local = false; } }
    const k = local ? "local" : key();
    if (!k) return gate();
    try {
      const r = await fetch("/api/activity", { headers: { "x-dashboard-key": k }, cache: "no-store" });
      if (r.status === 401) { try { localStorage.removeItem("titan_key"); } catch {} return gate("Wrong password."); }
      const body = await r.json();
      if (!r.ok) return fail(body.error || `error ${r.status}`);
      data = body; render();
    } catch (e) { if (!data) fail("Could not reach the live board: " + e.message); }
  }
  function gate(msg) { $("#gate").hidden = false; $("#board").hidden = true; $("#sub").textContent = "sign in"; const e = $("#loginerr"); e.hidden = !msg; e.textContent = msg || ""; }
  function fail(msg) {
    $("#gate").hidden = true; const el = $("#board"); el.hidden = false; $("#sub").textContent = "no data";
    el.innerHTML = `<div class="empty"><h2>Nothing to show yet</h2><p>${h(msg)}</p><p class="muted">The engine uploads the numbers every few minutes while the Mac is on. On the Mac: <code>make live-board</code>.</p></div>`;
  }

  function hourRange(day, isToday) {
    let lo = 8, hi = 18;
    day.hours.forEach((x) => { if (MEASURES.some(([k]) => x[k]) || x.replies) { lo = Math.min(lo, x.h); hi = Math.max(hi, x.h); } });
    if (isToday) hi = Math.max(hi, Math.min(data.hour_now, 23));
    return [lo, hi];
  }

  function chart(day, k, title, lo, hi, isToday) {
    const hrs = day.hours.filter((x) => x.h >= lo && x.h <= hi); const max = Math.max(1, ...hrs.map((x) => x[k]));
    return `<div class="card chart"><div class="charthead"><h3>${h(title)}</h3><span class="big">${day.totals[k]}</span></div>
      <div class="bars" role="img" aria-label="${h(title)} per hour, ${h(dayLabel(day.date, true))}">${hrs.map((x) => {
        const later = isToday && x.h > data.hour_now; const tip = `${hourLabel(x.h)}: ${later ? "not yet" : x[k]}`;
        return `<i tabindex="0" class="${isToday && x.h === data.hour_now ? "now" : ""} ${x[k] ? "" : "nil"}" style="height:${x[k] ? Math.max(6, Math.round(100 * x[k] / max)) : 2}%" data-tip="${h(tip)}" aria-label="${h(tip)}"></i>`; }).join("")}</div>
      <div class="axis"><span>${hourLabel(lo)}</span><span>${hourLabel(hi)}</span></div></div>`;
  }

  function bigChart(day, k, title, lo, hi, isToday) {
    const hrs = day.hours.filter((x) => x.h >= lo && x.h <= hi); const max = Math.max(1, ...hrs.map((x) => x[k]));
    return `<div class="card chart bigchart"><div class="charthead"><h3>${h(title)}</h3><span class="big">${day.totals[k]}</span></div>
      <div class="bigbars" role="img" aria-label="${h(title)} per hour, ${h(dayLabel(day.date, true))}">${hrs.map((x) => {
        const later = isToday && x.h > data.hour_now; const tip = `${hourLabel(x.h)}: ${later ? "not yet" : x[k]}`;
        return `<div class="bcol" tabindex="0" data-tip="${h(tip)}" aria-label="${h(tip)}"><b>${later ? "" : x[k] || ""}</b><i class="${isToday && x.h === data.hour_now ? "now" : ""} ${x[k] ? "" : "nil"}" style="height:${x[k] ? Math.max(4, Math.round(100 * x[k] / max)) : 1}%"></i><span>${hourLabel(x.h)}</span></div>`; }).join("")}</div></div>`;
  }

  function cell(v, max, later) {
    if (later) return `<td class="num">·</td>`;
    return `<td><div class="cellbar ${v ? "" : "zero"}"><span>${v ? `<i style="width:${Math.max(6, Math.round(100 * v / max))}%"></i>` : ""}</span><b>${v}</b></div></td>`;
  }

  function render() {
    $("#gate").hidden = true; const el = $("#board"); el.hidden = false;
    const days = data.days || []; if (!days.length) return fail("The engine sent no days yet.");
    if (!picked || !days.some((d) => d.date === picked)) picked = data.today;
    const day = days.find((d) => d.date === picked) || days[days.length - 1]; const isToday = day.date === data.today; const t = day.totals;
    const stale = (Date.now() - new Date(data.generated_at)) / 60000;
    $("#sub").textContent = `updated ${ago(data.generated_at)} · Eastern time`;
    const lp = $("#livepill"); lp.hidden = false; lp.textContent = stale < 20 ? "live" : "engine quiet"; lp.className = "pill " + (stale < 20 ? "ok" : "risk");
    const [lo, hi] = hourRange(day, isToday);
    const hrs = day.hours.filter((x) => x.h >= lo && x.h <= hi);
    const maxes = Object.fromEntries(MEASURES.map(([k]) => [k, Math.max(1, ...hrs.map((x) => x[k]))]));
    const feed = (data.feed || []).filter((e) => dateET(e.at) === day.date);
    const since = data.tracking_since && dateET(data.tracking_since);
    el.innerHTML = `
      <div class="dayhead"><div><h2>${isToday ? "Today so far" : h(dayLabel(day.date, true))}</h2>
        <p class="muted">${isToday ? h(dayLabel(day.date, true)) + " · " : ""}MLS house leads only · a lead counts as worked on when you move its card.</p></div>
        <select id="daypick" aria-label="Day">${days.slice().reverse().map((d) => `<option value="${d.date}" ${d.date === day.date ? "selected" : ""}>${d.date === data.today ? "Today" : h(dayLabel(d.date))}</option>`).join("")}</select></div>
      <div class="hero">
        <div class="herocard"><div class="l">Leads worked on</div><div class="n">${t.worked}</div>
          <div class="d">${t.moves} card moves by you${t.deleted ? ` · ${t.deleted} deleted` : ""}</div></div>
        <div class="stats">
          <div class="stat"><div class="n">${t.emails}</div><div class="l">Emails sent</div><div class="d">${t.first_emails} first · ${t.follow_ups} follow-ups and answers<br>${t.agents_emailed} agents</div></div>
          <div class="stat"><div class="n">${t.approved}</div><div class="l">Approved</div><div class="d">${t.approved_by_you} by your drag<br>${t.approved_by_engine} by the engine (your "send it", follow-ups)</div></div>
          <div class="stat"><div class="n">${t.skipped}</div><div class="l">Skipped</div><div class="d">${t.skipped_by_you} by you<br>${t.skipped_by_engine} by the engine's clean-ups</div></div>
          <div class="stat"><div class="n">${t.offers}</div><div class="l">Offers sent</div><div class="d">${t.offer_dollars ? money(t.offer_dollars) + " offered" : "emails with an offer price"}</div></div>
          <div class="stat"><div class="n">${t.replies}</div><div class="l">Replies in</div><div class="d">agents who wrote back</div></div>
        </div>
      </div>
      <div class="dayhead"><div><h2>Hour by hour</h2><p class="muted">One bar per hour, Eastern time${isToday ? ", the gold bar is the hour we are in" : ""}. Hover or tap a bar for the number.</p></div>
        <select id="measurepick" aria-label="What the chart shows"><option value="all" ${measure === "all" ? "selected" : ""}>Show: everything</option>${[...MEASURES, ["replies", "Replies in"]].map(([k, title]) => `<option value="${k}" ${measure === k ? "selected" : ""}>Show: ${h(title)}</option>`).join("")}</select></div>
      ${measure === "all" ? `<div class="charts5 charts">${MEASURES.map(([k, title]) => chart(day, k, title, lo, hi, isToday)).join("")}</div>`
        : bigChart(day, measure, measure === "replies" ? "Replies in" : MEASURES.find(([k]) => k === measure)[1], lo, hi, isToday)}
      <div class="tablewrap"><table class="hours"><thead><tr><th>Hour</th>${MEASURES.map(([, title]) => `<th>${h(title)}</th>`).join("")}<th class="num">Replies in</th></tr></thead><tbody>
        ${hrs.map((x) => { const later = isToday && x.h > data.hour_now; return `<tr class="${isToday && x.h === data.hour_now ? "now" : ""} ${later ? "later" : ""}"><td class="hr">${hourLabel(x.h)}</td>${MEASURES.map(([k]) => cell(x[k], maxes[k], later)).join("")}<td class="num">${later ? "·" : x.replies}</td></tr>`; }).join("")}
        <tr class="sum"><td class="hr">Day</td>${MEASURES.map(([k]) => `<td class="num">${t[k]}</td>`).join("")}<td class="num">${t.replies}</td></tr></tbody></table></div>
      <p class="note">Leads worked on for the day counts each lead once, even when you moved it in two different hours, so the day can be lower than the hours added up.
        ${since && since >= days[0].date ? `Card moves are tracked since ${h(dayLabel(since))}; before that day only emails, offers and replies are complete.` : ""}</p>
      <div><h2>What happened${isToday ? " today" : ""}</h2><p class="muted">Newest first. Moves marked "engine" were made by the engine, not by you.</p></div>
      <div class="feed">${feed.map((e) => `<div class="ev ${h(e.type)}"><span class="ts">${h(timeET(e.at))}</span><span>${tagFor(e)}</span><span>${h(e.text)}</span></div>`).join("") || '<div class="ev"><span></span><span></span><span class="muted">Nothing yet.</span></div>'}</div>
      <div><h2>Last ${days.length} days</h2><p class="muted">Click a day to see its hours.</p></div>
      <div class="tablewrap"><table><thead><tr><th>Day</th>${MEASURES.map(([, title]) => `<th class="num" style="text-align:right">${h(title)}</th>`).join("")}<th style="text-align:right">Replies in</th></tr></thead><tbody>
        ${days.slice().reverse().map((d) => `<tr class="pick ${d.date === day.date ? "sel" : ""}" data-day="${d.date}" tabindex="0"><td>${d.date === data.today ? "Today" : h(dayLabel(d.date))}</td>${MEASURES.map(([k]) => `<td class="num">${d.totals[k]}</td>`).join("")}<td class="num">${d.totals.replies}</td></tr>`).join("")}</tbody></table></div>
      ${(data.columns || []).length ? `<div><h2>The board right now</h2><p class="muted">Cards per column on the Email Approvals board.</p></div>
      <div class="tiles">${data.columns.map((c) => `<div class="tile"><div class="n">${c.cards}</div><div class="l" title="${h(c.name)}">${h(c.name)}</div></div>`).join("")}</div>` : ""}`;
    $("#measurepick").onchange = (e) => { measure = e.target.value; try { localStorage.setItem("titan_live_measure", measure); } catch {} render(); };
    $("#daypick").onchange = (e) => { picked = e.target.value; render(); };
    el.querySelectorAll("tr.pick").forEach((r) => { const go = () => { picked = r.dataset.day; render(); window.scrollTo({ top: 0 }); }; r.onclick = go; r.onkeydown = (e) => { if (e.key === "Enter") go(); }; });
    el.querySelectorAll(".bars i, .bcol").forEach((b) => { b.onmouseenter = () => tip(b); b.onmouseleave = untip; b.onfocus = () => tip(b); b.onblur = untip; });
  }
  const NAMES = { email: "email", offer: "offer", approved: "approved", skipped: "skipped", moved: "moved", reply: "reply" };
  function tagFor(e) { return `<span class="tag ${e.type === "approved" || e.type === "reply" ? "ok" : e.type === "offer" ? "HOT" : ""}">${h(NAMES[e.type] || e.type)}${e.by === "engine" ? " · engine" : ""}</span>`; }
  function tip(b) { let t = $("#tip"); if (!t) { t = document.createElement("div"); t.id = "tip"; t.className = "tip"; document.body.appendChild(t); } t.textContent = b.dataset.tip; const r = b.getBoundingClientRect(); t.style.left = Math.round(r.left + r.width / 2) + "px"; t.style.top = Math.round(r.top - 6) + "px"; t.hidden = false; }
  function untip() { const t = $("#tip"); if (t) t.hidden = true; }

  $("#refresh").onclick = load;
  $("#logout").onclick = () => { try { localStorage.removeItem("titan_key"); } catch {} data = null; gate(); };
  $("#loginform").onsubmit = (e) => { e.preventDefault(); try { localStorage.setItem("titan_key", $("#pw").value); } catch {} load(); };
  setInterval(load, 60000);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) load(); });
  load();
})();
