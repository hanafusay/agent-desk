(function (root) {
  "use strict";

  const WEEKDAYS = "日月火水木金土";
  const DAY_MS = 86400000;
  const CHIP_CLASS = {
    doing: "timeline-state-doing",
    scheduled: "timeline-state-scheduled",
    stopped: "timeline-state-stopped",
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

  function formatDaysLeft(next) {
    const days = next.days_left;
    if (next.is_late || days < 0) return days < 0 ? `${-days}日遅れ` : "遅れ";
    return days === 0 ? "今日" : `あと${days}日`;
  }

  function localToday(now = new Date()) {
    const pad = (n) => String(n).padStart(2, "0");
    return `${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())}`;
  }

  function daysUntil(day, today = localToday()) {
    return Math.round((utcDay(day) - utcDay(today)) / DAY_MS);
  }

  function create({ escapeHtml, linkify, formatItemId }) {
    // track: [{state, needs_user}]。工程1つを1区切りで示す
    function renderTrack(track) {
      if (!track.length) return "";
      const done = track.filter((step) => step.state === "done").length;
      const cells = track.map(({ state, needs_user: needsUser }) =>
        `<i class="track-${state}${needsUser && state !== "done" ? " track-user" : ""}"></i>`).join("");
      return `<span class="track" role="img" aria-label="工程${track.length}件のうち${done}件が完了">${cells}</span>
        <span class="track-count">${done}/${track.length}</span>`;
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

    function renderChips(row) {
      const chips = [];
      if (row.needs_user && row.state !== "done") chips.push(`<span class="timeline-state timeline-state-user${row.state === "doing" ? " is-now" : ""}">あなたの番</span>`);
      if (CHIP_CLASS[row.state]) {
        chips.push(`<span class="timeline-state ${CHIP_CLASS[row.state]}">${escapeHtml(row.state_label)}</span>`);
      }
      return chips.join("");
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
        <div class="timeline-body">
          <p class="timeline-title">${renderChips(row)}${linkify(row.title)}</p>
          ${alert ? `<p class="timeline-problem">要確認: ${escapeHtml(alert.text)}</p>` : ""}
          ${notes.map((note) => `<p class="timeline-note">${linkify(note)}</p>`).join("")}
          ${renderLinks(row)}
        </div>
      </li>`;
    }

    function renderRows(rows, tail = "") {
      return `<ol class="timeline">${rows.map((row, i) => renderRow(row, rows[i - 1])).join("")}${tail}</ol>`;
    }

    // end: {deadline, doneWhen, isTentative}。最後の行に、期限と完了の条件を置く
    function renderTimeline(timeline, { end = null, fold = (_name, summary, body) => `${summary}${body}` } = {}) {
      if (!timeline) return "";
      const { upcoming, past } = timeline;
      const isAfterEnd = (row) => Boolean(end?.deadline && row.at && row.at.slice(0, 10) > end.deadline);
      const beforeEnd = upcoming.filter((row) => !isAfterEnd(row));
      const afterEnd = upcoming.filter(isAfterEnd);
      const goalRow = end
        ? `<li class="timeline-row timeline-row-goal">
            <div class="timeline-when"><span class="timeline-day">${end.deadline ? escapeHtml(formatDay(end.deadline)) : "期限は未定"}</span>${end.isTentative ? `<span class="tentative-mark">仮</span>` : ""}</div>
            <div class="timeline-body"><p class="timeline-title">完了の条件</p>
              <p class="timeline-goal-text">${end.doneWhen ? linkify(end.doneWhen) : "未登録"}</p></div>
          </li>`
        : "";
      return `<section class="surface-section">
        <h3 class="section-label">工程</h3>
        ${past.length ? fold("past", `終わった工程 ${past.length}件`, renderRows([...past].reverse())) : ""}
        ${upcoming.length || goalRow ? renderRows(beforeEnd, goalRow + afterEnd.map((row, i) => renderRow(row, afterEnd[i - 1])).join("")) : `<p class="section-body goal-empty">残りの工程はありません。</p>`}
      </section>`;
    }

    return { renderTrack, stepsOf, renderTimeline };
  }

  const exported = { create, formatDay, formatWhen, formatDaysLeft, localToday, daysUntil };
  root.DecisionInboxTimeline = exported;
  if (typeof module !== "undefined" && module.exports) {
    module.exports = exported;
  }
})(typeof window !== "undefined" ? window : globalThis);
