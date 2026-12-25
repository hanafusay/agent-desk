(function (root) {
  "use strict";

  const RECENT_PAST = 5;
  const WEEKDAYS = "日月火水木金土";
  const STATE_CLASS = {
    done: "timeline-state-done",
    doing: "timeline-state-doing",
    scheduled: "timeline-state-scheduled",
    stopped: "timeline-state-stopped",
    planned: "timeline-state-planned",
  };

  function formatDay(at) {
    const [year, month, day] = at.slice(0, 10).split("-").map(Number);
    return `${month}/${day}（${WEEKDAYS[new Date(Date.UTC(year, month - 1, day)).getUTCDay()]}）`;
  }

  function formatWhen(at) {
    return at.length > 10 ? `${formatDay(at)} ${at.slice(11, 16)}` : formatDay(at);
  }

  function formatDaysLeft(next) {
    const days = next.days_left;
    if (next.is_late || days < 0) return days < 0 ? `${-days}日遅れ` : "遅れ";
    return days === 0 ? "今日" : `あと${days}日`;
  }

  function create({ escapeHtml, linkify, formatItemId }) {
    function renderNext(timeline) {
      if (!timeline) return "";
      const { next, problem_count: problemCount, check_today_count: checkTodayCount } = timeline;
      const badge = (problemCount ? `<span class="badge badge-danger">要確認 ${problemCount}</span>` : "")
        + (checkTodayCount ? `<span class="badge badge-neutral">今日確かめる ${checkTodayCount}</span>` : "");
      if (!next) return badge ? `<div class="card-item-next">${badge}</div>` : "";
      const label = next.is_check ? "次に確かめる" : "次";
      return `<div class="card-item-next${next.is_late ? " is-late" : ""}">
        <span class="card-item-next-when">${label} ${escapeHtml(formatWhen(next.at))}<b>${escapeHtml(formatDaysLeft(next))}</b></span>
        ${badge}
        <span class="card-item-next-title">${escapeHtml(next.title)}</span>
      </div>`;
    }

    function renderWhen(row) {
      const time = row.at && row.at.length > 10 ? `<span class="timeline-time">${escapeHtml(row.at.slice(11, 16))}</span>` : "";
      return `<div class="timeline-when">
        <span class="timeline-day">${row.at ? escapeHtml(formatDay(row.at)) : "日時は未定"}</span>${time}
        <span class="timeline-state ${STATE_CLASS[row.state] || ""}">${escapeHtml(row.state_label)}</span>
      </div>`;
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

    function renderRow(row) {
      const alert = row.problem?.is_alert ? row.problem : null;
      const notes = [...row.notes];
      if (row.problem && !alert) notes.unshift(row.problem.text);
      if (row.schedule_at && row.schedule_at !== row.at) notes.push(`予約は ${formatWhen(row.schedule_at)}`);
      if (row.next_check && row.problem?.kind !== "check_due") notes.push(`次に確かめる日は ${formatWhen(row.next_check)}`);
      return `<li class="timeline-row${alert ? " has-problem" : ""}">
        ${renderWhen(row)}
        <div class="timeline-body">
          <p class="timeline-title">${linkify(row.title)}</p>
          ${alert ? `<p class="timeline-problem">要確認: ${escapeHtml(alert.text)}</p>` : ""}
          ${notes.map((note) => `<p class="timeline-note">${linkify(note)}</p>`).join("")}
          ${renderLinks(row)}
        </div>
      </li>`;
    }

    function renderRows(rows) {
      return `<ol class="timeline">${rows.map(renderRow).join("")}</ol>`;
    }

    function renderTimeline(timeline) {
      if (!timeline) return "";
      const { upcoming, past } = timeline;
      const older = past.slice(RECENT_PAST);
      return `<section class="surface-section">
        <h3 class="section-label">これから</h3>
        ${upcoming.length ? renderRows(upcoming) : `<p class="section-body goal-empty">残りの工程はありません。</p>`}
      </section>
      ${past.length ? `<section class="surface-section">
        <h3 class="section-label">これまで（新しい順）</h3>
        ${renderRows(past.slice(0, RECENT_PAST))}
        ${older.length ? `<details class="timeline-older"><summary>以前の${older.length}件を表示</summary>${renderRows(older)}</details>` : ""}
      </section>` : ""}`;
    }

    return { renderNext, renderTimeline };
  }

  const exported = { create, formatWhen, formatDaysLeft };
  root.DecisionInboxTimeline = exported;
  if (typeof module !== "undefined" && module.exports) {
    module.exports = exported;
  }
})(typeof window !== "undefined" ? window : globalThis);
