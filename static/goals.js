(function (root) {
  "use strict";

  const REPORTS_SHOWN = 1;

  // ゴールに要る3つ。足りないものは一覧の下にまとめる
  function missingParts(goal) {
    const hasNextStep = Boolean(goal.timeline && (goal.timeline.next || (goal.timeline.upcoming || []).some((row) => row.step_id && (row.at || row.next_check))));
    return [
      [goal.done_when, "完了の条件"],
      [goal.deadline, "期限"],
      [hasNextStep, "次の工程"],
    ].filter(([has]) => !has).map(([, name]) => name);
  }

  // 進捗の本文は「12/26 1:08 …」で始まることが多い。記録した日と同じ日付だけを省く
  function reportText(report) {
    const at = new Date(report.at);
    const day = `${at.getMonth() + 1}/${at.getDate()}`;
    const match = report.text.match(/^(\d{1,2}\/\d{1,2})(?:\s+\d{1,2}:\d{2})?[\s:：]+(?=\S)/);
    return match && match[1] === day ? report.text.slice(match[0].length) : report.text;
  }

  function reportedAgo(iso, now = Date.now()) {
    const minutes = Math.max(0, Math.floor((now - Date.parse(iso)) / 60000));
    if (minutes < 60) return `${minutes}分前`;
    if (minutes < 60 * 24) return `${Math.floor(minutes / 60)}時間前`;
    return `${Math.floor(minutes / (60 * 24))}日前`;
  }

  function create({ escapeHtml, linkify, formatItemId, timeline: view, idBadgeHtml, fold, renderCardItem, statusBadge }) {
    const { formatDay, formatWhen, daysUntil } = root.DecisionInboxTimeline;

    const isAgreed = (goal) => ["fixed", "agreed"].includes(goal.deadline_kind);

    // 仮の目標時期は合意した期限と同じ強さで出さない。過ぎても遅れとは数えず、決め直す合図にする
    function daysLabel(goal) {
      const days = daysUntil(goal.deadline);
      if (!isAgreed(goal)) {
        return { text: days < 0 ? `仮の目標を${-days}日過ぎた` : days === 0 ? "今日ごろ" : `${days}日後ごろ`, className: "is-tentative" };
      }
      if (days < 0) return { text: `${-days}日遅れ`, className: "is-late" };
      return { text: days === 0 ? "今日まで" : `あと${days}日`, className: days <= 3 ? "is-soon" : "" };
    }

    function deadlineHtml(goal) {
      if (goal.status !== "active") return statusBadge(goal);
      if (!goal.deadline) return `<span class="goal-days is-missing">期限が未定</span>`;
      const { text, className } = daysLabel(goal);
      const day = escapeHtml(formatDay(goal.deadline));
      const note = isAgreed(goal)
        ? `${day}まで・${goal.deadline_kind === "fixed" ? "動かせない" : "合意済み"}`
        : `${day}<span class="tentative-mark">仮の目標</span>`;
      return `<span class="goal-days ${className}">${text}</span><span class="goal-deadline">${note}</span>`;
    }

    // 一覧の1行に出す「今」。あなたの番、要確認、作業中、次の工程の順に、1つだけ選ぶ
    function nowOf(goal, userCards) {
      const line = goal.timeline;
      if (userCards.length) {
        const more = userCards.length > 1 ? `（ほか${userCards.length - 1}件）` : "";
        return { className: "is-user", label: "あなたの番", text: `${userCards[0].title}${more}` };
      }
      if (line?.problem_count) return { className: "is-late", label: `要確認 ${line.problem_count}`, text: line.next?.title || "" };
      if (line?.doing?.needs_user) return { className: "is-user", label: "あなたの番", text: line.doing.title };
      if (line?.doing) return { className: "", label: "作業中", text: line.doing.title };
      if (line?.next) return { className: "", label: `次 ${formatDay(line.next.at)}`, text: line.next.title };
      return null;
    }

    function renderListItem(goal, { isSelected, userCards }) {
      const now = goal.status === "active" ? nowOf(goal, userCards) : null;
      const missing = goal.status === "active" ? missingParts(goal) : [];
      const report = goal.latest_progress;
      return `
        <button type="button" class="card-item goal-item${isSelected ? " is-selected" : ""}" role="option"
          aria-selected="${isSelected ? "true" : "false"}" data-key="${escapeHtml(goal.key)}" data-number="${goal.number || ""}">
          <span class="goal-item-top">${deadlineHtml(goal)}${idBadgeHtml(goal.number)}</span>
          <span class="card-item-title">${escapeHtml(goal.title)}</span>
          ${goal.timeline ? `<span class="track-row">${view.renderTrack(goal.timeline.track)}</span>` : ""}
          ${now ? `<span class="goal-now ${now.className}"><b>${escapeHtml(now.label)}</b><span>${escapeHtml(now.text)}</span></span>` : ""}
          ${missing.length ? `<span class="goal-missing">足りないもの: ${missing.join("、")}</span>` : ""}
          ${report ? `<span class="goal-report"><b>${reportedAgo(report.at)}</b><span>${escapeHtml(reportText(report))}</span></span>` : ""}
        </button>`;
    }

    function renderNow(goal, userCards) {
      const upcoming = goal.timeline?.upcoming || [];
      const alerts = upcoming.filter((row) => row.problem?.is_alert);
      const doing = upcoming.filter((row) => row.state === "doing" && !row.needs_user);
      const userRows = upcoming.filter((row) => row.needs_user && !userCards.some((card) => card.key === row.card?.key));
      const userNow = userRows.filter((row) => row.state === "doing");
      const nextUser = userRows.find((row) => row.state !== "doing");
      const cards = userCards.map((card) => `
        <button type="button" class="now-card" data-timeline-card="${escapeHtml(card.key)}" data-number="${card.number}">
          <span class="now-card-title">${escapeHtml(card.title)}</span><span class="now-card-go">答える</span>
        </button>`).join("");
      const rows = [
        !userCards.length && !userNow.length ? ["あなた", "今やることはありません"] : null,
        ...userNow.map((row) => ["あなたの番", row.title, "is-user"]),
        nextUser ? ["次のあなたの番", `${nextUser.at ? `${formatWhen(nextUser.at)} ` : ""}${nextUser.title}`] : null,
        ...alerts.map((row) => ["要確認", `${row.title}（${row.problem.text}）`, "is-late"]),
        ...doing.map((row) => ["作業中", row.title]),
      ].filter(Boolean);
      return `<section class="now-section${userCards.length ? " has-user-card" : ""}">
        <h3 class="section-label">${userCards.length ? `あなたの番（${userCards.length}件）` : "今のアクション"}</h3>
        ${cards}
        ${rows.length ? `<dl class="now-rows">${rows.map(([label, text, className = ""]) =>
          `<div class="${className}"><dt>${escapeHtml(label)}</dt><dd>${escapeHtml(text)}</dd></div>`).join("")}</dl>` : ""}
      </section>`;
    }

    function renderReports(goal) {
      const reports = [...(goal.progress || [])].reverse();
      if (!reports.length) return "";
      const item = (report) => `<li><span class="report-when">${escapeHtml(reportedAgo(report.at))}</span><span>${linkify(reportText(report))}</span></li>`;
      const older = reports.slice(REPORTS_SHOWN);
      return `<section class="surface-section">
        <h3 class="section-label">最新の報告</h3>
        <ul class="report-list">${reports.slice(0, REPORTS_SHOWN).map(item).join("")}</ul>
        ${older.length ? fold("reports", `これまでの報告 ${older.length}件`, `<ul class="report-list">${older.map(item).join("")}</ul>`) : ""}
      </section>`;
    }

    function renderBackground(goal) {
      const part = (label, value) => value ? `<h4 class="section-label">${label}</h4><p class="section-body">${linkify(value)}</p>` : "";
      const cards = goal.cards || [];
      const cardList = cards.length
        ? `<h4 class="section-label">関係するカード ${cards.length}件</h4><div class="goal-card-list">${cards.map((c) => renderCardItem(c, { hideGoal: true })).join("")}</div>`
        : "";
      return fold("background", "背景と記録", `${part("説明", goal.description)}
        ${goal.timeline ? "" : part("完了の条件", goal.done_when)}${part("確かめる場所", goal.verify_at)}${cardList}`);
    }

    function renderDetail(goal, { userCards, closeHtml, headActions }) {
      const isActive = goal.status === "active";
      const missing = isActive ? missingParts(goal) : [];
      const track = goal.timeline ? view.renderTrack(view.stepsOf(goal.timeline)) : "";
      return `
        <header class="detail-header">
          <div class="detail-meta-row">${idBadgeHtml(goal.number, "detail-item-number")}<span>ゴール</span>${headActions}</div>
          <h2 class="detail-title">${escapeHtml(goal.title)}</h2>
          <div class="goal-head-status">${deadlineHtml(goal)}</div>
          ${isActive && goal.deadline && !isAgreed(goal) ? `<p class="tentative-note">担当が仮に置いた時期です。まだあなたと合意していません。</p>` : ""}
          ${track ? `<div class="track-row is-large">${track}</div>` : ""}
          ${missing.length ? `<p class="goal-missing">足りないもの: ${missing.join("、")}</p>` : ""}
        </header>
        ${isActive ? renderNow(goal, userCards) : ""}
        ${renderReports(goal)}
        ${view.renderTimeline(goal.timeline, { end: { deadline: goal.deadline, doneWhen: goal.done_when, isTentative: Boolean(goal.deadline) && !isAgreed(goal) }, fold })}
        ${renderBackground(goal)}
        ${closeHtml}`;
    }

    return { renderListItem, renderDetail, daysLabel };
  }

  const exported = { create, missingParts, reportText, reportedAgo };
  root.DecisionInboxGoals = exported;
  if (typeof module !== "undefined" && module.exports) {
    module.exports = exported;
  }
})(typeof window !== "undefined" ? window : globalThis);
