(function (root) {
  "use strict";

  // ゴールに要る3つ。足りないものは一覧の下にまとめる
  function missingParts(goal) {
    const hasNextStep = Boolean(goal.timeline && (goal.timeline.next || (goal.timeline.upcoming || []).some((row) => row.step_id && (row.at || row.next_check))));
    return [
      [goal.done_when, "達成条件"],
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

  function create({ escapeHtml, linkify, formatItemId, timeline: view, idBadgeHtml, fold, renderCardItem, statusBadge }) {
    const { formatDay, daysUntil } = root.DecisionInboxTimeline;
    const { icon } = root.DecisionInboxIcons;

    const isAgreed = (goal) => ["fixed", "agreed"].includes(goal.deadline_kind);

    // 仮の目標時期は、破線で囲んで合意した期限と見分ける。過ぎても遅れとは数えず、決め直す合図にする
    function daysLabel(goal) {
      const days = daysUntil(goal.deadline);
      if (!isAgreed(goal)) {
        return { text: `仮 ${days < 0 ? `${-days}日過ぎ` : days === 0 ? "今日" : `${days}日後`}`, className: "is-tentative" };
      }
      if (days < 0) return { text: `${-days}日遅れ`, className: "is-late" };
      return { text: days === 0 ? "今日まで" : `あと${days}日`, className: "" };
    }

    function deadlineHtml(goal) {
      if (goal.status !== "active") return statusBadge(goal);
      if (!goal.deadline) return `<span class="goal-days is-missing">期限が未定</span>`;
      const { text, className } = daysLabel(goal);
      const title = { fixed: "動かせない期限", agreed: "合意した期限" }[goal.deadline_kind] || "担当が仮に置いた時期。まだ合意していない";
      return `<span class="goal-days ${className}" title="${title}">${goal.deadline_kind === "fixed" ? icon("lock", "動かせない期限") : ""}${text}</span>
        <span class="goal-deadline">${escapeHtml(formatDay(goal.deadline))}</span>`;
    }

    // 先に見るべきゴールだけに理由を返す。あなたの番、遅れ、今日の順に1つだけ選ぶ
    function attentionOf(goal, userCards) {
      const line = goal.timeline;
      if (userCards.length) {
        const more = userCards.length > 1 ? `（ほか${userCards.length - 1}件）` : "";
        return { icon: "user", label: "あなたの番", text: `${userCards[0].title}${more}` };
      }
      if (line?.doing?.needs_user) return { icon: "user", label: "あなたの番", text: line.doing.title };
      const days = goal.deadline && isAgreed(goal) ? daysUntil(goal.deadline) : null;
      const next = line?.next;
      if (next?.is_late || days < 0) return { icon: "alert", label: "遅れ", text: next?.title || "" };
      if (next?.days_left === 0 || line?.check_today_count || days === 0) return { icon: "today", label: "今日", text: next?.title || "" };
      return null;
    }

    function nextOf(goal) {
      const { doing, next } = goal.timeline || {};
      if (doing) return { icon: icon("doing", "進行中"), text: doing.title };
      return next ? { icon: icon("planned", "次の工程"), label: formatDay(next.at), text: next.title } : null;
    }

    function renderListItem(goal, { isSelected, userCards }) {
      const isActive = goal.status === "active";
      const attention = isActive ? attentionOf(goal, userCards) : null;
      const step = attention || (isActive ? nextOf(goal) : null);
      const missing = isActive ? missingParts(goal) : [];
      return `
        <button type="button" class="card-item goal-item${attention ? " needs-attention" : ""}${isSelected ? " is-selected" : ""}" role="option"
          aria-selected="${isSelected ? "true" : "false"}" data-key="${escapeHtml(goal.key)}" data-number="${goal.number || ""}">
          ${attention ? `<span class="item-mark is-${attention.icon}">${icon(attention.icon)}</span>` : ""}
          <span class="item-head"><span class="card-item-title">${escapeHtml(goal.title)}</span>${idBadgeHtml(goal.number)}</span>
          <span class="goal-item-when">${deadlineHtml(goal)}${goal.timeline ? `<span class="track-row">${view.renderTrack(goal.timeline.track, { isCompact: true })}</span>` : ""}</span>
          ${step ? `<span class="goal-now">${attention ? "" : step.icon}${step.label ? `<b>${escapeHtml(step.label)}</b>` : ""}<span>${escapeHtml(step.text)}</span></span>` : ""}
          ${missing.length ? `<span class="goal-missing">足りないもの: ${missing.join("、")}</span>` : ""}
        </button>`;
    }

    function renderUserTurn(goal, userCards) {
      const cardKeys = new Set(userCards.map((card) => card.key));
      const steps = (goal.timeline?.upcoming || []).filter((row) => row.needs_user && row.state === "doing" && !cardKeys.has(row.card?.key));
      if (!userCards.length && !steps.length) return "";
      return `<section class="user-turn">
        <h3 class="user-turn-title">${icon("user")}あなたの番</h3>
        ${userCards.map((card) => `
        <button type="button" class="now-card" data-timeline-card="${escapeHtml(card.key)}" data-number="${card.number}">
          <span class="now-card-title">${escapeHtml(card.title)}</span><span class="now-card-go">答える</span>
        </button>`).join("")}
        ${steps.map((row) => `<p class="now-card-title">${linkify(row.title)}</p>`).join("")}
      </section>`;
    }

    function renderBackground(goal) {
      const part = (label, value) => value ? `<h4 class="section-label">${label}</h4><p class="section-body">${linkify(value)}</p>` : "";
      const cards = goal.cards || [];
      const cardList = cards.length
        ? `<h4 class="section-label">関係するカード ${cards.length}件</h4><div class="goal-card-list">${cards.map((c) => renderCardItem(c, { hideGoal: true })).join("")}</div>`
        : "";
      return fold("background", "背景と記録", `${part("説明", goal.description)}
        ${goal.status === "active" ? "" : part("達成条件", goal.done_when)}${part("確かめる場所", goal.verify_at)}${cardList}`);
    }

    function renderDetail(goal, { userCards, closeHtml, headActions }) {
      const isActive = goal.status === "active";
      const missing = isActive ? missingParts(goal) : [];
      const steps = goal.timeline ? view.stepsOf(goal.timeline) : [];
      const doneCount = steps.filter((row) => row.state === "done").length;
      return `
        <header class="detail-header">
          <div class="detail-meta-row">${idBadgeHtml(goal.number, "detail-item-number")}<span>ゴール</span>${headActions}</div>
          <h2 class="detail-title">${escapeHtml(goal.title)}</h2>
          ${goal.done_when ? `<p class="goal-done-when" title="${escapeHtml(goal.done_when)}">${icon("goal", "達成条件")}<span>${escapeHtml(goal.done_when)}</span></p>` : ""}
          <div class="goal-head-status">${deadlineHtml(goal)}${steps.length
            ? `<span class="goal-steps">完了 <b>${doneCount}</b> / 全 <b>${steps.length}</b> 工程</span>` : ""}</div>
          ${steps.length ? `<div class="track-row is-large">${view.renderTrack(steps)}</div>` : ""}
          ${missing.length ? `<p class="goal-missing">足りないもの: ${missing.join("、")}</p>` : ""}
        </header>
        ${isActive ? renderUserTurn(goal, userCards) : ""}
        ${view.renderTimeline(goal.timeline, {
          end: isActive ? { deadline: goal.deadline, doneWhen: goal.done_when, isTentative: !isAgreed(goal) } : null,
          reports: (goal.progress || []).map((report) => ({ at: report.at, text: reportText(report) })),
          fold,
        })}
        ${renderBackground(goal)}
        ${closeHtml}`;
    }

    return { renderListItem, renderDetail, daysLabel, attentionOf };
  }

  const exported = { create, missingParts, reportText };
  root.DecisionInboxGoals = exported;
  if (typeof module !== "undefined" && module.exports) {
    module.exports = exported;
  }
})(typeof window !== "undefined" ? window : globalThis);
