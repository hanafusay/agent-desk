(function (root) {
  "use strict";

  const WEEKDAYS = "日月火水木金土";
  const DAY_MS = 86400000;
  const PAST_SHOWN = 3;
  const NODES = {
    done: ["done", "完了"],
    doing: ["doing", "進行中"],
    scheduled: ["scheduled", "予約済み"],
    stopped: ["alert", "止まっている"],
    planned: ["planned", "予定"],
    report: ["report", "報告"],
  };

  function utcDay(at) {
    const [year, month, day] = at.slice(0, 10).split("-").map(Number);
    return Date.UTC(year, month - 1, day);
  }

  function formatDay(at) {
    const [, month, day] = at.slice(0, 10).split("-").map(Number);
    return `${month}/${day}（${WEEKDAYS[new Date(utcDay(at)).getUTCDay()]}）`;
  }

  function formatWhen(at) {
    return at.length > 10 ? `${formatDay(at)} ${at.slice(11, 16)}` : formatDay(at);
  }

  function localToday(now = new Date()) {
    const pad = (n) => String(n).padStart(2, "0");
    return `${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())}`;
  }

  function daysUntil(day, today = localToday()) {
    return Math.round((utcDay(day) - utcDay(today)) / DAY_MS);
  }

  function create({ escapeHtml, linkify, formatItemId }) {
    const { icon } = root.DecisionInboxIcons;

    // track: [{state, needs_user}]。工程1つを1区切りで示す。狭い所（isCompact）では、続く同じ状態を1つにまとめる
    function renderTrack(track, { isCompact = false } = {}) {
      if (!track.length) return "";
      const done = track.filter((step) => step.state === "done").length;
      const runs = [];
      for (const { state, needs_user: needsUser } of track) {
        const className = `track-${state}${needsUser && state !== "done" ? " track-user" : ""}`;
        const last = runs[runs.length - 1];
        if (isCompact && last?.className === className) last.size += 1;
        else runs.push({ className, size: 1 });
      }
      const cells = runs.map(({ className, size }) => `<i class="${className}" style="flex-grow:${size}"></i>`).join("");
      return `<span class="track" role="img" aria-label="工程${track.length}件のうち${done}件が完了">${cells}</span>
        ${isCompact ? `<span class="track-count">${done}/${track.length}</span>` : ""}`;
    }

    function stepsOf(timeline) {
      return [...timeline.past].reverse().concat(timeline.upcoming).filter((row) => row.step_id);
    }

    function renderLinks(row) {
      const card = row.card && formatItemId(row.card.number);
      const cardLink = card
        ? `<button type="button" class="timeline-link" data-timeline-card="${escapeHtml(row.card.key)}" data-number="${row.card.number}">カード ${escapeHtml(card)}</button>`
        : "";
      const links = row.links.map(({ label, url }) =>
        `<a class="timeline-link" href="${escapeHtml(url)}" target="_blank" rel="noopener noreferrer">${escapeHtml(label)}</a>`);
      return cardLink || links.length ? `<div class="timeline-links">${cardLink}${links.join("")}</div>` : "";
    }

    function renderNode(row) {
      if (row.problem?.is_alert) return icon("alert", "要確認");
      if (row.needs_user && row.state !== "done") return icon("user", "あなたの番");
      return icon(...NODES[row.state]);
    }

    function renderRow(row, previous) {
      const alert = row.problem?.is_alert ? row.problem : null;
      const notes = [...row.notes];
      if (row.problem && !alert) notes.unshift(row.problem.text);
      if (row.schedule_at && row.schedule_at !== row.at) notes.push(`予約は ${formatWhen(row.schedule_at)}`);
      const checksOnTheDay = row.at && row.next_check === row.at.slice(0, 10);
      if (row.next_check && row.problem?.kind !== "check_due" && !checksOnTheDay) {
        notes.push(`次に確かめる日は ${formatWhen(row.next_check)}`);
      }
      const day = row.at ? formatDay(row.at) : "日時は未定";
      const isSameDay = previous && (previous.at ? formatDay(previous.at) : "日時は未定") === day;
      const time = row.at && row.at.length > 10 ? row.at.slice(11, 16) : "";
      return `<li class="timeline-row timeline-row-${row.state}${alert ? " has-problem" : ""}">
        <div class="timeline-when">
          <span class="${isSameDay ? "visually-hidden" : "timeline-day"}">${escapeHtml(day)}</span>
          ${time ? `<span class="timeline-time">${escapeHtml(time)}</span>` : ""}
        </div>
        <span class="timeline-node">${renderNode(row)}</span>
        <div class="timeline-body">
          <p class="timeline-title">${linkify(row.title)}</p>
          ${alert ? `<p class="timeline-problem">${escapeHtml(alert.text)}</p>` : ""}
          ${notes.map((note) => `<p class="timeline-note">${linkify(note)}</p>`).join("")}
          ${renderLinks(row)}
        </div>
      </li>`;
    }

    function renderRows(rows, tail = "") {
      return `<ol class="timeline">${rows.map((row, i) => renderRow(row, rows[i - 1])).join("")}${tail}</ol>`;
    }

    // 終わった工程と報告を、新しい順の1本にする。reports: [{at, text}]
    function historyOf(past, reports) {
      const rows = reports.map(({ at, text }) => ({ state: "report", at: at.slice(0, 16), title: text, notes: [], links: [], card: null, problem: null }));
      return [...past, ...rows].sort((a, b) => (a.at < b.at ? 1 : a.at > b.at ? -1 : 0));
    }

    // end: {deadline, doneWhen, isTentative}。これからの最後の行に、期限と達成条件を置く
    function renderTimeline(timeline, { end = null, reports = [], fold = (_name, summary, body) => `${summary}${body}` } = {}) {
      const { upcoming, past } = timeline || { upcoming: [], past: [] };
      const isAfterEnd = (row) => Boolean(end?.deadline && row.at && row.at.slice(0, 10) > end.deadline);
      const beforeEnd = upcoming.filter((row) => !isAfterEnd(row));
      const afterEnd = upcoming.filter(isAfterEnd);
      const goalRow = end
        ? `<li class="timeline-row timeline-row-goal">
            <div class="timeline-when"><span class="timeline-day${end.isTentative ? " is-tentative" : ""}">${end.deadline ? escapeHtml(formatDay(end.deadline)) : "期限は未定"}</span></div>
            <span class="timeline-node">${icon("goal", "達成条件")}</span>
            <div class="timeline-body"><p class="timeline-title">${end.doneWhen ? linkify(end.doneWhen) : "達成条件は未登録"}</p></div>
          </li>`
        : "";
      const history = historyOf(past, reports);
      const older = history.slice(PAST_SHOWN);
      const next = upcoming.length || goalRow
        ? `<h3 class="timeline-heading">これから</h3>
          ${renderRows(beforeEnd, goalRow + afterEnd.map((row, i) => renderRow(row, afterEnd[i - 1])).join(""))}`
        : "";
      const before = history.length
        ? `<h3 class="timeline-heading">これまで</h3>
          ${renderRows(history.slice(0, PAST_SHOWN))}
          ${older.length ? fold("past", `以前の${older.length}件`, renderRows(older)) : ""}`
        : "";
      return next || before ? `<section class="surface-section timeline-section">${next}${before}</section>` : "";
    }

    return { renderTrack, stepsOf, renderTimeline };
  }

  const exported = { create, formatDay, formatWhen, localToday, daysUntil };
  root.DecisionInboxTimeline = exported;
  if (typeof module !== "undefined" && module.exports) {
    module.exports = exported;
  }
})(typeof window !== "undefined" ? window : globalThis);
