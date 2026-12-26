(() => {
  "use strict";

  const state = {
    tab: "active",
    lane: "decision",
    query: "",
    project: "",
    projects: [],
    matchedGoalKeys: null,
    cards: [],
    goals: [],
    goalByCardKey: new Map(),
    selectedKey: null,
    selectedOptionByKey: {},
    noteByKey: {},
    undoTarget: null,
    undoRafId: null,
    pollTimer: null,
    pendingOutboundConfirm: null,
    graceSeconds: 5,
    issueLabel: "Issue",
    renderedDetailSig: null,
    // 今のタブの一覧を一度でも読めたか。読めていないときは「空です」と表示しない
    loaded: false,
    loadFailed: false,
    lastLoadedAt: null,
    loadsInFlight: 0,
    loadSeq: 0,
    appliedLoadSeq: 0,
    fullItem: null,
    fullItemLoadingKey: null,
    fullItemError: null,
    pendingItemNumber: null,
    // URL から直接開いた対象が一覧の取得条件に含まれないときの表示用
    directItem: null,
    routeSeq: 0,
    // 開いている折りたたみ。5秒ごとの描き直しで閉じないように覚える
    openFolds: new Set(),
  };

  const DEFAULT_PAGE_TITLE = "私のボール — decision-inbox";
  const { api, requireList, isValidItemNumber, formatItemId, itemPath, parseItemNumber } = window.DecisionInboxApi;
  const attachments = window.DecisionInboxAttachments.create({ api, showToast });

  const outbound = window.DecisionInboxOutbound.create({ api, showToast, escapeHtml, onCardChanged: refreshCardKeepingSelection });
  const timelineView = window.DecisionInboxTimeline.create({ escapeHtml, linkify, formatItemId });
  const { daysUntil } = window.DecisionInboxTimeline;
  const { icon } = window.DecisionInboxIcons;
  const { missingParts } = window.DecisionInboxGoals;
  const goalView = window.DecisionInboxGoals.create({
    escapeHtml, linkify, formatItemId, timeline: timelineView, idBadgeHtml, renderCardItem,
    statusBadge: goalStatusBadge,
    fold: (name, summary, body) => foldHtml(`${state.selectedKey}:${name}`, summary, body),
  });

  const OTHER_OPTION_ID = "__other__";

  const els = {
    app: document.getElementById("app"),
    mobileBackBtn: document.getElementById("mobile-back-btn"),
    activeCountBadge: document.getElementById("active-count-badge"),
    tabActive: document.getElementById("tab-active"),
    tabHistory: document.getElementById("tab-history"),
    laneTabs: document.getElementById("lane-tabs"),
    searchInput: document.getElementById("search-input"),
    projectSelect: document.getElementById("project-select"),
    otherTabs: document.getElementById("other-tabs"),
    refreshBtn: document.getElementById("refresh-btn"),
    cardList: document.getElementById("card-list"),
    listEmpty: document.getElementById("list-empty"),
    detailScroll: document.querySelector(".detail-scroll"),
    detailEmpty: document.getElementById("detail-empty"),
    detailContent: document.getElementById("detail-content"),
    composer: document.getElementById("composer"),
    undoBar: document.getElementById("undo-bar"),
    undoMessage: document.getElementById("undo-message"),
    undoSub: document.getElementById("undo-sub"),
    undoBtn: document.getElementById("undo-btn"),
    undoProgressFill: document.getElementById("undo-progress-fill"),
    confirmModal: document.getElementById("confirm-modal"),
    confirmModalBody: document.getElementById("confirm-modal-body"),
    confirmCancelBtn: document.getElementById("confirm-cancel-btn"),
    confirmSubmitBtn: document.getElementById("confirm-submit-btn"),
    toast: document.getElementById("toast"),
    loadError: document.getElementById("load-error"),
    loadErrorText: document.getElementById("load-error-text"),
    loadErrorRetry: document.getElementById("load-error-retry"),
  };

  let toastTimer = null;

  function showToast(message) {
    els.toast.textContent = message;
    els.toast.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => {
      els.toast.hidden = true;
    }, 2800);
  }

  function idBadgeHtml(number, extraClass = "") {
    const label = formatItemId(number);
    if (!label) return "";
    const cls = extraClass ? `item-number ${extraClass}` : "item-number";
    return `<span class="${cls}">${escapeHtml(label)}</span>`;
  }

  function fullItemUrl(number) {
    return new URL(itemPath(number), window.location.origin).href;
  }

  function renderRefCopyActions(number) {
    const idText = formatItemId(number);
    if (!idText) return "";
    const urlText = fullItemUrl(number);
    return `
      <span class="detail-ref-actions">
        <button type="button" class="ref-copy-btn" data-copy-text="${escapeHtml(idText)}" data-copy-label="${escapeHtml(idText)} をコピーしました" title="${escapeHtml(idText)} をコピー" aria-label="${escapeHtml(idText)} をコピー">${icon("hash")}</button>
        <button type="button" class="ref-copy-btn" data-copy-text="${escapeHtml(urlText)}" data-copy-label="URLをコピーしました" title="このページのURLをコピー" aria-label="このページのURLをコピー">${icon("link")}</button>
      </span>
    `;
  }

  // Slack は text/plain が Markdown に見えると変換し、番号付きの行に続く行を項目へ連結する。
  // Slack 独自の slack/texty を添えると、Slack は Markdown として解釈せず行どおりに貼る。
  // slack/texty は copy イベントの clipboardData でしか書けない。
  function copyWithSlackTexty(text) {
    let written = false;
    const onCopy = (event) => {
      event.preventDefault();
      event.clipboardData.setData("text/plain", text);
      event.clipboardData.setData("slack/texty", JSON.stringify({ ops: [{ insert: text }] }));
      written = true;
    };
    document.addEventListener("copy", onCopy, true);
    try {
      return document.execCommand("copy") && written;
    } catch (_err) {
      return false;
    } finally {
      document.removeEventListener("copy", onCopy, true);
    }
  }

  async function copyText(text, successMessage) {
    const ok =
      copyWithSlackTexty(text) ||
      (await navigator.clipboard?.writeText(text).then(
        () => true,
        () => false
      ));
    showToast(ok ? successMessage : "コピーできませんでした");
  }

  function bindRefCopyEvents() {
    els.detailContent.querySelectorAll("[data-copy-text]").forEach((btn) => {
      btn.addEventListener("click", () => {
        copyText(btn.dataset.copyText || "", btn.dataset.copyLabel || "コピーしました");
      });
    });
  }

  function syncUrlAndTitle({ push = false, clear = false } = {}) {
    const inMobileList = isMobile() && els.app.dataset.view === "list";
    const selected = clear || inMobileList ? null : getSelectedCard();
    const hasNum = selected && isValidItemNumber(selected.number);
    const targetPath = hasNum ? itemPath(selected.number) : "/";
    const targetTitle = hasNum
      ? `${formatItemId(selected.number)} ${selected.title} — 私のボール`
      : DEFAULT_PAGE_TITLE;

    if (document.title !== targetTitle) {
      document.title = targetTitle;
    }
    const current = window.location.pathname + window.location.search + window.location.hash;
    if (current !== targetPath) {
      const historyState = { number: hasNum ? selected.number : null };
      if (push) {
        window.history.pushState(historyState, "", targetPath);
      } else {
        window.history.replaceState(historyState, "", targetPath);
      }
    }
  }

  function escapeHtml(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function linkify(str) {
    return String(str ?? "")
      .split(/(https?:\/\/[A-Za-z0-9\-._~:/?#[\]@!$&*+,;=%]*[A-Za-z0-9\-_~/#[\]@$&*+=%])/)
      .map((part, i) =>
        i % 2 === 1
          ? `<a href="${escapeHtml(part)}" target="_blank" rel="noopener noreferrer">${escapeHtml(part)}</a>`
          : escapeHtml(part)
      )
      .join("");
  }

  function isSafeHref(url) {
    const scheme = String(url ?? "").replace(/[\s\u0000-\u001f]/g, "").toLowerCase().split(":")[0];
    return !["javascript", "data", "vbscript"].includes(scheme);
  }

  function isMobile() {
    return window.matchMedia("(max-width: 859px)").matches;
  }

  function isListHidden() {
    return isMobile() && els.app.dataset.view === "detail";
  }

  function setMobileView(view) {
    els.app.dataset.view = view;
    els.mobileBackBtn.hidden = !(isMobile() && view === "detail");
  }

  function formatMonthDay(value) {
    const parts = value.split("-");
    return parts.length === 3 ? `${Number(parts[1])}/${Number(parts[2])}` : value;
  }

  function formatDeadline(deadline) {
    if (!deadline) return "期限なし";
    const monthDay = formatMonthDay(deadline);
    return monthDay === deadline ? deadline : `${monthDay}まで`;
  }

  const DECISION_KIND = {
    decidable: true,
    lane: "decision",
    ownerBadge: null,
    recLabel: "結論（推奨）",
    recClass: "info-section",
    withdrawnLabel: "取り下げ",
    withdrawnText: "このカードは取り下げられました。",
  };
  const WORK_KIND = {
    decidable: false,
    lane: "work",
    recLabel: "方針",
    recClass: "surface-section",
    withdrawnLabel: "完了",
    withdrawnText: "この作業は完了しました。",
  };
  const KINDS = {
    human: DECISION_KIND,
    agent: { ...WORK_KIND, ownerBadge: { className: "badge-info", label: () => "エージェント作業中" } },
    external: { ...WORK_KIND, ownerBadge: { className: "badge-warning", label: (card) => `${card.waiting_on}の返事待ち` } },
  };

  const GOAL_KIND = { decidable: false, lane: "goal", ownerBadge: null };

  function kindOf(card) {
    if (card.isGoal) return GOAL_KIND;
    return KINDS[card.owner] || DECISION_KIND;
  }

  function isDecision(card) {
    return kindOf(card).decidable;
  }

  function ownerLabel(card) {
    const badge = kindOf(card).ownerBadge;
    return badge ? badge.label(card) : "";
  }

  function stateLabel(card) {
    const map = {
      open: "判断待ち",
      decided: "返送中",
      delivered: "返送済み",
      failed: "返送失敗",
      snoozed: "保留中",
      withdrawn: kindOf(card).withdrawnLabel,
    };
    return map[card.state] || card.state;
  }

  function formatElapsed(iso) {
    const minutes = Math.max(0, (Date.now() - Date.parse(iso)) / 60000);
    if (minutes < 60) return `${Math.floor(minutes)}分`;
    if (minutes < 60 * 24) return `${Math.floor(minutes / 60)}時間`;
    return `${(minutes / (60 * 24)).toFixed(1)}日`;
  }

  function allGoalItems() {
    return state.goals.map(toGoalItem);
  }

  function toGoalItem(goal) {
    return { ...goal, goalKey: goal.key, key: goalItemKey(goal), isGoal: true };
  }

  const GOAL_STATUS = {
    active: { label: "進行中", className: "badge-info" },
    completed: { label: "完了", className: "badge-neutral" },
    cancelled: { label: "取りやめ", className: "badge-neutral" },
  };

  const TAB_LABELS = { active: "対応中", history: "閉じたもの" };
  const LANE_LABELS = { goal: "ゴール", decision: "判断待ち", work: "ほかの作業", closed: "カード" };
  const LANES_BY_TAB = { active: ["decision", "goal", "work"], history: ["goal", "closed"] };
  const DEFAULT_LANE = { active: "decision", history: "closed" };

  // ゴールのキーとカードのキーが同じでも選択が混ざらないよう、一覧ではゴールに接頭辞を付ける
  function goalItemKey(goal) {
    return `goal::${goal.key}`;
  }

  function formatProgressDate(iso) {
    const d = new Date(iso);
    return Number.isNaN(d.getTime()) ? "" : `${d.getMonth() + 1}/${d.getDate()}`;
  }

  function goalOf(cardKey) {
    return state.goalByCardKey.get(cardKey) || null;
  }

  function isFiltering() {
    return Boolean(state.query || state.project);
  }

  function placeOf(item) {
    if (item.isGoal) return { tab: item.status === "active" ? "active" : "history", lane: "goal" };
    return ["open", "decided", "failed"].includes(item.state)
      ? { tab: "active", lane: kindOf(item).lane }
      : { tab: "history", lane: "closed" };
  }

  function listedItems() {
    const goals = allGoalItems().filter((goal) => !state.matchedGoalKeys || state.matchedGoalKeys.has(goal.goalKey));
    return [...goals, ...state.cards];
  }

  function itemsIn(tab, lane) {
    return listedItems().filter((item) => {
      const place = placeOf(item);
      return place.tab === tab && place.lane === lane;
    });
  }

  // 対応中は、3つのまとまりを1つの一覧に続けて並べる。閉じたものは件数が多いので、選んだ1つだけを出す
  function isOneList() {
    return state.tab === "active";
  }

  function visibleCards() {
    if (!isOneList()) return itemsIn(state.tab, state.lane);
    const goals = itemsIn("active", "goal");
    return [
      ...itemsIn("active", "decision"),
      ...readyGoals(goals).flat(),
      ...goals.filter((goal) => missingParts(goal).length),
      ...itemsIn("active", "work"),
    ];
  }

  // [先に見るもの, 順調なもの]
  function readyGoals(goals) {
    const ready = goals.filter((goal) => !missingParts(goal).length);
    const needsAttention = (goal) => Boolean(goalView.attentionOf(goal, userCardsOf(goal)));
    const isUserTurn = (goal) => goalView.attentionOf(goal, userCardsOf(goal)).icon === "user";
    const attention = ready.filter(needsAttention);
    return [[...attention.filter(isUserTurn), ...attention.filter((goal) => !isUserTurn(goal))], ready.filter((goal) => !needsAttention(goal))];
  }

  function userCardsOf(goal) {
    return state.cards.filter((c) => c.state === "open" && isDecision(c) && goalOf(c.key)?.key === (goal.goalKey || goal.key));
  }

  function foldHtml(key, summary, body) {
    return `<details class="fold" data-fold="${escapeHtml(key)}"${state.openFolds.has(key) ? " open" : ""}>
      <summary>${escapeHtml(summary)}</summary><div class="fold-body">${body}</div></details>`;
  }

  function showPlaceOf(item) {
    if (isFiltering() && !listedItems().some((listed) => listed.key === item.key)) return;
    const { tab, lane } = placeOf(item);
    state.tab = tab;
    state.lane = lane;
  }

  function renderTopTabs() {
    const items = listedItems();
    for (const [tab, el] of [["active", els.tabActive], ["history", els.tabHistory]]) {
      const on = state.tab === tab;
      el.classList.toggle("is-active", on);
      el.setAttribute("aria-selected", on ? "true" : "false");
      const count = el.querySelector(".tab-count");
      count.hidden = !isFiltering();
      count.textContent = state.loaded ? String(items.filter((item) => placeOf(item).tab === tab).length) : NOT_LOADED_COUNT;
    }
  }

  function searchedNumberItem() {
    const numbers = state.query.normalize("NFKC").split(/\s+/).filter((term) => /^#?\d+$/.test(term));
    return listedItems().find((item) => numbers.some((term) => term.replace("#", "") === String(item.number)));
  }

  function otherTabButtons() {
    if (!isFiltering()) return [];
    const buttons = [];
    const numbered = searchedNumberItem();
    if (numbered) buttons.push({ ...placeOf(numbered), note: formatItemId(numbered.number) });
    if (visibleCards().length === 0) {
      for (const [tab, lanes] of Object.entries(LANES_BY_TAB)) {
        for (const lane of lanes) {
          const count = itemsIn(tab, lane).length;
          const isAdded = buttons.some((b) => b.tab === tab && b.lane === lane);
          if (count > 0 && !isAdded) buttons.push({ tab, lane, note: `${count}件` });
        }
      }
    }
    return buttons.filter((b) => b.tab !== state.tab || (!isOneList() && b.lane !== state.lane));
  }

  function renderOtherTabs() {
    const buttons = otherTabButtons();
    els.otherTabs.hidden = buttons.length === 0;
    els.otherTabs.innerHTML = `ほかのタブにあります${buttons
      .map(({ tab, lane, note }) =>
        `<button type="button" class="ref-copy-btn" data-tab="${tab}" data-lane="${lane}">${TAB_LABELS[tab]}の${LANE_LABELS[lane]}（${note}）</button>`)
      .join("")}`;
  }

  function renderProjectSelect() {
    const names = ["", ...state.projects];
    if (JSON.stringify(names) !== JSON.stringify([...els.projectSelect.options].map((o) => o.value))) {
      els.projectSelect.replaceChildren(...names.map((name) => new Option(name || "全プロジェクト", name)));
      els.projectSelect.value = state.project;
    }
    els.projectSelect.hidden = state.projects.length === 0;
    els.projectSelect.classList.toggle("is-active", Boolean(state.project));
  }

  function renderLaneTabs() {
    for (const tab of els.laneTabs.querySelectorAll(".lane-tab")) {
      tab.hidden = !LANES_BY_TAB[state.tab].includes(tab.dataset.lane);
      const isActive = tab.dataset.lane === state.lane;
      tab.classList.toggle("is-active", isActive);
      tab.setAttribute("aria-selected", isActive ? "true" : "false");
    }
    for (const count of els.laneTabs.querySelectorAll("[data-lane-count]")) {
      const items = itemsIn(state.tab, count.dataset.laneCount);
      const counted = isOneList() ? items.filter((item) => !item.isGoal || !missingParts(item).length) : items;
      count.textContent = state.loaded ? String(counted.length) : NOT_LOADED_COUNT;
    }
  }

  function renderBadges(card) {
    const badges = [];
    const ownerBadge = kindOf(card).ownerBadge;
    if (ownerBadge && card.state === "open") {
      badges.push(`<span class="badge ${ownerBadge.className}">${escapeHtml(ownerBadge.label(card))}</span>`);
    }
    if (card.state === "failed") {
      badges.push(`<span class="badge badge-danger">返送失敗</span>`);
    } else if (card.state === "decided") {
      badges.push(`<span class="badge badge-warning">返送中</span>`);
    } else if (card.state === "delivered") {
      badges.push(`<span class="badge badge-info">返送済み</span>`);
    } else if (card.state === "withdrawn") {
      badges.push(`<span class="badge badge-neutral">${escapeHtml(stateLabel(card))}</span>`);
    }

    if (card.priority === "high" && card.state === "open") {
      badges.push(`<span class="badge badge-danger">高</span>`);
    }
    if (card.deadline && (card.state === "open" || card.state === "failed")) {
      const late = -daysUntil(card.deadline);
      badges.push(`<span class="badge ${late > 0 ? "badge-danger" : "badge-neutral"}">${escapeHtml(formatDeadline(card.deadline))}${late > 0 ? ` ${late}日遅れ` : ""}</span>`);
    }
    return badges.join("");
  }

  function selectedListItem() {
    return [...state.cards, ...allGoalItems()].find((c) => c.key === state.selectedKey) || null;
  }

  function getSelectedCard() {
    const found = selectedListItem();
    if (found && !found.partial) return found;
    if (state.fullItem && state.fullItem.item.key === state.selectedKey) {
      const isCurrent = !found || state.fullItem.version === itemVersion(found);
      if (isCurrent || (found.isGoal && !fullItemErrorOf(found))) return state.fullItem.item;
    }
    if (state.directItem && state.directItem.key === state.selectedKey) return state.directItem;
    return found;
  }

  function fullItemErrorOf(item) {
    return state.fullItemError && state.fullItemError.key === item.key ? state.fullItemError : null;
  }

  function itemVersion(item) {
    if (!item.isGoal) return item.updated_at;
    const cardsUpdatedAt = item.cards
      ? item.cards.reduce((max, c) => (max === null || c.updated_at > max ? c.updated_at : max), null)
      : item.cards_updated_at;
    return JSON.stringify([item.updated_at, item.next_check, item.close_request, cardsUpdatedAt, item.timeline?.digest]);
  }

  async function loadFullItem() {
    const item = selectedListItem();
    if (!item || !item.partial || state.fullItemLoadingKey === item.key) return;
    const version = itemVersion(item);
    if (state.fullItem && state.fullItem.item.key === item.key && state.fullItem.version === version) return;
    state.fullItemLoadingKey = item.key;
    let fullItem = null;
    let error = null;
    try {
      fullItem = item.isGoal
        ? toGoalItem((await api("GET", `/api/goals/${encodeURIComponent(item.goalKey)}`)).goal)
        : (await api("GET", `/api/cards/${encodeURIComponent(item.key)}`)).card;
    } catch (err) {
      error = { key: item.key, message: err.message };
    }
    if (state.fullItemLoadingKey === item.key) state.fullItemLoadingKey = null;
    if (state.selectedKey !== item.key) return;
    if (fullItem) state.fullItem = { version, item: fullItem };
    state.fullItemError = error;
    renderDetailKeepingNoteFocus();
    if (fullItem) loadFullItem();
  }

  function ensureSelection() {
    if (state.directItem && state.directItem.key === state.selectedKey) {
      return;
    }
    // 当たったカードから開いた、結果に無いゴールの選択を残す
    if (isFiltering() && selectedListItem()) return;
    const cards = visibleCards();
    if (cards.length === 0) {
      state.selectedKey = null;
      return;
    }
    const exists = cards.some((c) => c.key === state.selectedKey);
    if (!exists) {
      if (!isMobile()) {
        state.selectedKey = cards[0].key;
      } else {
        state.selectedKey = null;
        setMobileView("list");
      }
    }
  }

  const EMPTY_TEXT = {
    decision: ["判断待ちはありません", "エージェントが判断を求めると、ここに並びます。"],
    goal: ["active のゴールはありません", "依頼の目的が登録されると、ここに並びます。"],
    work: ["進行中の作業はありません", "エージェントの作業と外部の返事待ちが、ここに並びます。"],
    closed: ["閉じたカードはまだありません", "返送済み・取り下げ済み・完了したカードがここに表示されます。"],
    closedGoal: ["閉じたゴールはまだありません", "完了・取りやめにしたゴールがここに並びます。"],
    filtered: ["当てはまるカードとゴールはありません", "言葉を短くするか、プロジェクトの選択を外すと見つかることがあります。"],
    filteredElsewhere: ["このタブに当てはまるものはありません", "上のボタンで移れます。"],
    loading: ["一覧を読み込み中です", "読み終わると、ここに並びます。"],
    loadFailed: ["一覧を読み込めませんでした", "上の「再読み込み」で読み直せます。自動でも読み直します。"],
  };
  const NOT_LOADED_COUNT = "–";
  const FILTERED_POLL_MS = 30000;

  function visibleListPositions() {
    if (els.cardList.scrollTop === 0) return [];
    const { top, bottom } = els.cardList.getBoundingClientRect();
    return [...els.cardList.querySelectorAll(".card-item")]
      .map((el) => ({ key: el.dataset.key, rect: el.getBoundingClientRect() }))
      .filter(({ rect }) => rect.bottom > top && rect.top < bottom)
      .map(({ key, rect }) => ({ key, offset: rect.top - top }));
  }

  // 1枚を基準にすると、そのカードの並び替えに一覧がついて行くので、移動量の中央値だけ戻す
  function restoreListPosition(positions) {
    const offsets = new Map(positions.map(({ key, offset }) => [key, offset]));
    const top = els.cardList.getBoundingClientRect().top;
    const shifts = [...els.cardList.querySelectorAll(".card-item")]
      .filter((el) => offsets.has(el.dataset.key))
      .map((el) => el.getBoundingClientRect().top - top - offsets.get(el.dataset.key))
      .sort((a, b) => a - b);
    if (shifts.length) els.cardList.scrollTop += shifts[Math.floor((shifts.length - 1) / 2)];
  }

  function renderList() {
    renderTopTabs();
    renderProjectSelect();
    renderOtherTabs();
    els.activeCountBadge.hidden = isFiltering();
    if (state.tab === "active" && !isFiltering()) {
      els.activeCountBadge.textContent = state.loaded ? String(state.cards.filter(isDecision).length) : NOT_LOADED_COUNT;
    }
    renderLaneTabs();
    updateSkipButton();

    const cards = visibleCards();
    if (cards.length === 0) {
      els.cardList.innerHTML = "";
      els.listEmpty.hidden = false;
      const lane = isFiltering()
        ? listedItems().length > 0 ? "filteredElsewhere" : "filtered"
        : state.tab === "history" && state.lane === "goal" ? "closedGoal" : state.lane;
      const [title, desc] = EMPTY_TEXT[state.loaded ? lane : state.loadFailed ? "loadFailed" : "loading"];
      els.listEmpty.querySelector(".empty-title").textContent = title;
      els.listEmpty.querySelector(".empty-desc").textContent = desc;
      return;
    }

    els.listEmpty.hidden = true;
    // スマホの詳細表示中は一覧の位置を測れないので、戻ったときに描き直す
    if (isListHidden()) return;
    const positions = visibleListPositions();
    els.cardList.innerHTML = isOneList() ? renderSections() : cards.map(renderListItem).join("");
    restoreListPosition(positions);
  }

  function renderListItem(item) {
    return item.isGoal
      ? goalView.renderListItem(item, { isSelected: item.key === state.selectedKey, userCards: userCardsOf(item) })
      : renderCardItem(item);
  }

  function renderSections() {
    const section = (lane, body) => `<section class="list-section" data-section="${lane}" role="group" aria-label="${LANE_LABELS[lane]}">
      <h2 class="list-section-title">${LANE_LABELS[lane]}</h2>${body}</section>`;
    const list = (items, empty) => items.map(renderListItem).join("") || `<p class="list-section-empty">${empty}</p>`;
    const goals = itemsIn("active", "goal");
    const [attention, onTrack] = readyGoals(goals);
    const group = (label, className, items) => items.length
      ? `<div class="goal-group ${className}" role="group" aria-label="${label}"><h3 class="goal-group-title">${label}<span>${items.length}</span></h3>
          <div class="goal-group-items">${items.map(renderListItem).join("")}</div></div>`
      : "";
    const goalsHtml = group("要対応・今日", "is-attention", attention) + group("順調", "is-on-track", onTrack)
      || `<p class="list-section-empty">期限と工程がそろったゴールはありません</p>`;
    const incomplete = goals.filter((goal) => missingParts(goal).length);
    if (incomplete.some((goal) => goal.key === state.selectedKey)) state.openFolds.add("incomplete-goals");
    const incompleteHtml = incomplete.length
      ? foldHtml("incomplete-goals", `期限か工程がそろっていないゴール ${incomplete.length}件`, incomplete.map(renderListItem).join(""))
      : "";
    return section("decision", list(itemsIn("active", "decision"), "判断待ちはありません"))
      + section("goal", goalsHtml + incompleteHtml)
      + section("work", list(itemsIn("active", "work"), "ほかの作業はありません"));
  }

  function currentSection() {
    const top = els.cardList.getBoundingClientRect().top;
    const sections = [...els.cardList.querySelectorAll(".list-section")];
    return sections.filter((el) => el.getBoundingClientRect().top - top <= 120).pop() || sections[0];
  }

  let isJumping = false;

  function jumpToSection(lane) {
    const section = els.cardList.querySelector(`[data-section="${lane}"]`);
    if (!section) return;
    isJumping = true;
    state.lane = lane;
    els.cardList.scrollTop += section.getBoundingClientRect().top - els.cardList.getBoundingClientRect().top - 4;
    renderLaneTabs();
    requestAnimationFrame(() => requestAnimationFrame(() => { isJumping = false; }));
  }

  function cardSummary(card) {
    if (card.state === "failed") return `失敗: ${card.last_error || "返送に失敗しました"}`;
    if (card.state === "decided") return `判断済み: ${card.decision_label || ""}`;
    if (card.next_action) return `次: ${card.next_action}`;
    return `推奨: ${card.recommendation}`;
  }

  // 一覧の左に置く形。判断待ちは、まとまりの見出しと位置で分かるので付けない
  function cardMark(card) {
    if (card.state === "failed") return ["alert", "返送失敗"];
    if (card.state === "decided") return ["doing", "返送中"];
    if (card.state === "delivered") return ["done", "返送済み"];
    if (card.state !== "open") return isDecision(card) ? ["planned", stateLabel(card)] : ["done", stateLabel(card)];
    return { agent: ["doing", "エージェント作業中"], external: ["wait", "返事待ち"] }[card.owner] || null;
  }

  function cardDeadlineHtml(card) {
    if (!card.deadline || (card.state !== "open" && card.state !== "failed")) return "";
    const late = -daysUntil(card.deadline);
    return late > 0
      ? `<span class="card-item-deadline is-late">${icon("alert")}${late}日遅れ</span>`
      : `<span class="card-item-deadline">${escapeHtml(formatDeadline(card.deadline))}</span>`;
  }

  function renderCardItem(card, { hideGoal = false } = {}) {
    const isSelected = card.key === state.selectedKey;
    const mark = cardMark(card);
    const classes = ["card-item"];
    if (mark) classes.push("has-mark");
    if (isSelected) classes.push("is-selected");
    if (card.state === "failed") classes.push("is-failed");
    const linkedGoal = !hideGoal ? goalOf(card.key) : null;
    const isWaiting = card.state === "open" && card.owner === "external";
    const isHigh = card.priority === "high" && card.state === "open";

    return `
      <button type="button" class="${classes.join(" ")}" role="option"
        aria-selected="${isSelected ? "true" : "false"}"
        data-key="${escapeHtml(card.key)}"
        data-number="${isValidItemNumber(card.number) ? card.number : ""}">
        ${mark ? `<span class="item-mark is-${mark[0]}">${icon(...mark)}</span>` : ""}
        <span class="item-head"><span class="card-item-title">${isHigh ? icon("high", "優先度が高い") : ""}${escapeHtml(card.title)}</span>${idBadgeHtml(card.number)}</span>
        <span class="card-item-meta">
          <span class="card-item-project">${escapeHtml(isWaiting ? card.waiting_on : card.project)}</span>
          ${cardDeadlineHtml(card)}
          ${card.last_activity_at ? `<span class="card-item-elapsed" title="最後の動きからの時間">${escapeHtml(formatElapsed(card.last_activity_at))}</span>` : ""}
        </span>
        <span class="card-item-rec">${escapeHtml(cardSummary(card))}</span>
        ${linkedGoal ? `<span class="card-item-goal">${icon("goal", "ゴール")}<span>${escapeHtml(linkedGoal.title)}</span></span>` : ""}
      </button>
    `;
  }

  function renderGoalDetail(goal) {
    els.detailContent.innerHTML = goalView.renderDetail(goal, {
      userCards: userCardsOf(goal),
      headActions: renderRefCopyActions(goal.number),
      closeHtml: goal.status === "active" ? renderGoalClose(goal) : "",
    });
    bindRefCopyEvents();
    for (const btn of els.detailContent.querySelectorAll(".goal-card-list .card-item")) {
      btn.addEventListener("click", () => openLinkedCard(btn.dataset.key, btn.dataset.number));
    }
    for (const btn of els.detailContent.querySelectorAll("[data-timeline-card]")) {
      btn.addEventListener("click", () => openLinkedCard(btn.dataset.timelineCard, btn.dataset.number));
    }
    for (const btn of els.detailContent.querySelectorAll("[data-close-option]")) {
      btn.addEventListener("click", () => requestGoalClose(goal, btn.dataset.closeOption));
    }
    const retryBtn = document.getElementById("goal-close-retry-btn");
    if (retryBtn) retryBtn.addEventListener("click", () => retryGoalClose(goal));
  }

  function goalStatusBadge(goal) {
    const s = GOAL_STATUS[goal.status] || { label: goal.status, className: "badge-neutral" };
    return `<span class="badge ${s.className}">${escapeHtml(s.label)}</span>`;
  }

  // ボードはゴールを閉じない。押した内容を猶予の後に担当エージェントへ送り、エージェントが確かめてから閉じる
  function renderGoalClose(goal) {
    const req = goal.close_request;
    const secs = Math.round(state.graceSeconds);
    let hint = `押すと${secs}秒間は取り消せます。${secs}秒たつと担当エージェントへ送り、担当エージェントが残りのカードを確かめてから閉じます。`;
    if (!goal.reply_to) hint = "返送先が未登録のため押せません。担当エージェントがゴールを登録し直すと押せます。";
    else if (req && req.state === "delivered") {
      hint = `${formatProgressDate(req.requested_at)}に「${req.label}」を送りました。担当エージェントが閉じるまで、ここに残ります。`;
    }
    const disabled = !goal.reply_to || (req && req.state === "decided") ? "disabled" : "";
    const failed =
      req && req.state === "failed"
        ? `<section class="error-banner" role="alert">
            <p class="error-banner-title">「${escapeHtml(req.label)}」を送れませんでした</p>
            <p class="error-banner-detail">${escapeHtml(req.error || "不明なエラー")}</p>
            <div class="action-row">
              <button type="button" id="goal-close-retry-btn" class="btn btn-primary">再送する</button>
            </div>
          </section>`
        : "";
    return `
      ${failed}
      ${foldHtml(`${goal.key}:close`, req && req.state === "delivered" ? `「${req.label}」を送り済み` : "このゴールを閉じる", `
        <p class="send-hint">${escapeHtml(hint)}</p>
        <div class="action-row">
          <button type="button" class="btn btn-secondary" data-close-option="complete" ${disabled}>完了にする</button>
          <button type="button" class="btn btn-secondary" data-close-option="cancel" ${disabled}>やめる</button>
        </div>`)}
    `;
  }

  async function requestGoalClose(goal, option) {
    try {
      const res = await api("POST", `/api/goals/${encodeURIComponent(goal.goalKey)}/close`, { option });
      startGoalUndoBar(res.goal);
      await loadCards();
    } catch (err) {
      showToast(`送れませんでした: ${err.message}`);
    }
  }

  async function retryGoalClose(goal) {
    try {
      await api("POST", `/api/goals/${encodeURIComponent(goal.goalKey)}/close-retry`, {});
      showToast("再送を開始しました");
      await loadCards();
      setTimeout(() => loadCards(), 1200);
    } catch (err) {
      showToast(`再送に失敗しました: ${err.message}`);
    }
  }

  function openLinkedCard(key, numberStr) {
    const card = state.cards.find((c) => c.key === key);
    if (card) {
      showPlaceOf(card);
      selectCard(key, { pushHistory: true });
      return;
    }
    const num = Number(numberStr);
    if (isValidItemNumber(num)) {
      openItemByNumber(num, { pushHistory: true });
    }
  }

  const CONTEXT_LINES_SHOWN = 9;

  function renderContext(card) {
    const lines = card.context.split("\n").length;
    const isLong = lines > CONTEXT_LINES_SHOWN + 3 || card.context.length > 420;
    const isClamped = isLong && !state.openFolds.has(`${card.key}:context`);
    return `<p class="section-body${isClamped ? " is-clamped" : ""}">${linkify(card.context)}</p>
      ${isClamped ? `<button type="button" class="more-btn" data-context-more>続きを読む（全部で${lines}行）</button>` : ""}`;
  }

  function renderSubIssue(sub) {
    if (typeof sub === "string") {
      return `<li>${escapeHtml(sub)}</li>`;
    }
    if (sub && typeof sub === "object") {
      const title = sub.title || sub.label || sub.question || "";
      const detail = sub.detail || sub.recommendation || "";
      return `<li>${escapeHtml(title)}${detail ? ` — ${escapeHtml(detail)}` : ""}</li>`;
    }
    return "";
  }

  function noteRequirementLabel(optionId) {
    return optionId === OTHER_OPTION_ID ? "（必須）" : "（任意）";
  }

  function sendHint(card) {
    const secs = Math.round(state.graceSeconds);
    const confirm =
      card.outbound && card.outbound.length > 0 ? "送る前に外部送信案の全文を確認する画面が出ます。" : "";
    return `${confirm}押すと${secs}秒間は取り消せます。${secs}秒たつと選んだ判断と補足を担当エージェントへ返します。`;
  }

  function detailSignature() {
    const item = getSelectedCard();
    const userCards = item?.isGoal ? userCardsOf(item).map((c) => [c.key, c.title]) : null;
    return JSON.stringify(item ? [item, item.partial && fullItemErrorOf(item), userCards] : detailEmptyText());
  }

  function detailEmptyText() {
    const target = state.pendingItemNumber === null ? "" : `#${state.pendingItemNumber} を`;
    if (state.loadFailed && !state.loaded) return [`${target}読み込めませんでした`, "上の「再読み込み」で読み直せます。自動でも読み直します。"];
    if (!state.loaded) return [`${target}読み込み中です`, ""];
    return ["カードを選択してください", "左の一覧から判断する案件を選ぶと、結論・論点・選択肢が表示されます。"];
  }

  function renderPartialDetail(item) {
    const error = fullItemErrorOf(item);
    els.detailContent.innerHTML = `
      <header class="detail-header">
        <div class="detail-meta-row">${idBadgeHtml(item.number, "detail-item-number")}</div>
        <h2 class="detail-title">${escapeHtml(item.title)}</h2>
      </header>
      ${error
        ? `<section class="error-banner" role="alert">
            <p class="error-banner-title">内容を読み込めませんでした</p>
            <p class="error-banner-detail">${escapeHtml(error.message)}</p>
            <div class="action-row"><button type="button" id="detail-reload-btn" class="btn btn-primary">再読み込み</button></div>
          </section>`
        : `<p class="section-body" role="status">内容を読み込み中です</p>`}
    `;
    if (error) document.getElementById("detail-reload-btn").addEventListener("click", () => reload());
  }

  function renderDetailKeepingNoteFocus() {
    if (detailSignature() !== state.renderedDetailSig) {
      renderDetail();
    }
  }

  function renderDetail() {
    const card = getSelectedCard();
    state.renderedDetailSig = detailSignature();
    if (card && !fullItemErrorOf(card)) loadFullItem();
    if (!card) {
      const [title, desc] = detailEmptyText();
      els.detailEmpty.querySelector(".empty-title").textContent = title;
      els.detailEmpty.querySelector(".empty-desc").textContent = desc;
      els.detailEmpty.hidden = false;
      els.detailContent.hidden = true;
      els.detailContent.innerHTML = "";
      renderComposer(null);
      return;
    }

    els.detailEmpty.hidden = true;
    els.detailContent.hidden = false;
    renderComposer(card.partial || card.isGoal ? null : card);

    if (card.partial) {
      renderPartialDetail(card);
      return;
    }
    if (card.isGoal) {
      renderGoalDetail(card);
      return;
    }
    const goal = goalOf(card.key);

    const replyLabel =
      card.reply_to.kind === "t3"
        ? `T3: ${card.reply_to.thread_id}`
        : card.reply_to.kind === "file"
          ? `File: ${card.reply_to.path}`
          : `tmux: ${card.reply_to.target}`;

    const issueLinkHtml = card.issue_url && isSafeHref(card.issue_url)
      ? `<a href="${escapeHtml(card.issue_url)}" target="_blank" rel="noopener noreferrer">${escapeHtml(state.issueLabel)} を開く</a>`
      : card.issue_id
        ? `<span>${escapeHtml(state.issueLabel)}: ${escapeHtml(card.issue_id)}</span>`
        : "";

    const issuesHtml = (card.issues || [])
      .map((issue, idx) => {
        const subItems = (issue.sub_issues || []).map(renderSubIssue).join("");
        const subOpts = (issue.options || [])
          .map((o) => (typeof o === "string" ? `<li>${escapeHtml(o)}</li>` : `<li>${escapeHtml(o.label || "")}</li>`))
          .join("");
        return `
          <li class="issue-item">
            <p class="issue-question">${idx + 1}. ${linkify(issue.question)}</p>
            ${issue.recommendation ? `<p class="issue-rec">推奨: ${linkify(issue.recommendation)}</p>` : ""}
            ${subItems ? `<ul class="sub-issue-list">${subItems}</ul>` : ""}
            ${subOpts ? `<ul class="sub-issue-list">${subOpts}</ul>` : ""}
          </li>
        `;
      })
      .join("");

    const sourcesHtml =
      card.sources && card.sources.length > 0
        ? `
          <section class="surface-section">
            <h3 class="section-label">出典</h3>
            <ul class="source-list">
              ${card.sources
                .map(
                  (src) =>
                    isSafeHref(src.url)
                      ? `<li><a href="${escapeHtml(src.url)}" target="_blank" rel="noopener noreferrer">${escapeHtml(src.label || src.url)}</a></li>`
                      : `<li>${escapeHtml(src.label || src.url)}</li>`
                )
                .join("")}
            </ul>
          </section>
        `
        : "";

    const mediaHtml =
      card.media && card.media.length > 0
        ? `
          <section class="surface-section">
            <h3 class="section-label">画像・動画 ${card.media.length}件</h3>
            <div class="media-list${card.media.length > 1 ? " is-strip" : ""}">
              ${card.media
                .map((m) => {
                  const url = escapeHtml(m.url);
                  const alt = escapeHtml(m.caption || m.name || "");
                  const body =
                    m.kind === "video"
                      ? `<video class="media-video" src="${url}" controls playsinline preload="metadata"></video>`
                      : `<a href="${url}" target="_blank" rel="noopener"><img class="media-image" src="${url}" alt="${alt}" loading="lazy"></a>`;
                  return `<figure class="media-item">${body}${
                    m.caption ? `<figcaption class="media-caption">${linkify(m.caption)}</figcaption>` : ""
                  }</figure>`;
                })
                .join("")}
            </div>
          </section>
        `
        : "";

    let stateSectionHtml = "";
    if (card.state === "failed") {
      stateSectionHtml = `
        <section class="error-banner" role="alert">
          <p class="error-banner-title">返送に失敗しました（試行 ${card.retry_count} 回）</p>
          <p class="error-banner-detail">${escapeHtml(card.last_error || "不明なエラー")}</p>
          <div class="action-row">
            <button type="button" id="retry-btn" class="btn btn-primary">再送する</button>
          </div>
        </section>
      `;
    } else if (card.state === "open" && !isDecision(card)) {
      stateSectionHtml = "";
    } else if (card.state === "open") {
      const optionsHtml = card.options
        .map(
          (opt, idx) => `
            <button type="button" class="option-btn" data-option-id="${escapeHtml(opt.id)}">
              <span class="option-radio" aria-hidden="true"></span>
              <span class="option-text">
                <span class="option-label-row">
                  <span class="option-label">${escapeHtml(opt.label)}</span>
                  <span class="option-kbd">${idx + 1}</span>
                </span>
                <span class="option-effect">${escapeHtml(opt.effect)}</span>
              </span>
            </button>
          `
        )
        .join("");
      stateSectionHtml = `
        <section class="decision-panel" aria-label="判断を選ぶ">
          <h3 class="section-label">判断を選ぶ</h3>
          <div class="option-list">${optionsHtml}</div>
          <p class="send-hint">${escapeHtml(sendHint(card))}</p>
        </section>
      `;
    } else if (card.state === "decided") {
      stateSectionHtml = `
        <section class="surface-section">
          <h3 class="section-label">判断済み（返送待機中）</h3>
          <p class="section-body">${decisionSummaryText(card)}</p>
        </section>
      `;
    } else {
      stateSectionHtml = `
        <section class="surface-section">
          <h3 class="section-label">処理結果（${escapeHtml(stateLabel(card))}）</h3>
          <p class="section-body">${
            card.decision_label ? decisionSummaryText(card) : kindOf(card).withdrawnText
          }</p>
          ${card.withdraw_reason ? `<p class="section-body">${linkify(card.withdraw_reason)}</p>` : ""}
        </section>
      `;
    }

    els.detailContent.innerHTML = `
      <header class="detail-header">
        <div class="detail-meta-row">
          ${idBadgeHtml(card.number, "detail-item-number")}
          <span class="detail-project">${escapeHtml(card.project)}</span>
          ${renderBadges(card)}
          ${renderRefCopyActions(card.number)}
        </div>
        <h2 class="detail-title">${escapeHtml(card.title)}</h2>
        ${goal ? `<button type="button" class="detail-goal-link" data-goal-key="${escapeHtml(goalItemKey(goal))}">${icon("goal", "ゴール")}<span>${escapeHtml(goal.title)}</span>${
          goal.status === "active" && goal.deadline ? `<b class="${goalView.daysLabel(goal).className}">${goalView.daysLabel(goal).text}</b>` : ""}</button>` : ""}
      </header>

      ${card.state === "failed" ? stateSectionHtml : ""}

      ${
        card.next_action
          ? `<section class="info-section">
        <h3 class="section-label">次の一手${ownerLabel(card) ? `（${escapeHtml(ownerLabel(card))}）` : ""}</h3>
        <p class="section-body">${linkify(card.next_action)}</p>
      </section>`
          : ""
      }

      <section class="${kindOf(card).recClass}">
        <h3 class="section-label">${kindOf(card).recLabel}</h3>
        <p class="section-body">${linkify(card.recommendation)}</p>
      </section>

      ${card.state !== "failed" ? stateSectionHtml : ""}

      <section class="surface-section">
        <h3 class="section-label">何の話か</h3>
        ${renderContext(card)}
      </section>

      ${mediaHtml}

      ${
        issuesHtml
          ? `<section class="surface-section">
        <h3 class="section-label">論点・サブ論点</h3>
        <ol class="issue-list">${issuesHtml}</ol>
      </section>`
          : ""
      }

      ${outbound.sectionHtml(card)}
      ${sourcesHtml}
      ${foldHtml(`${card.key}:record`, "起票と返送先", `<div class="detail-submeta">
          <span>起票: ${escapeHtml(card.created_by)}</span>
          <span>返送先: ${escapeHtml(replyLabel)}</span>
          ${issueLinkHtml}
        </div>`)}
    `;

    const contextMore = els.detailContent.querySelector("[data-context-more]");
    if (contextMore) {
      contextMore.addEventListener("click", () => {
        state.openFolds.add(`${card.key}:context`);
        contextMore.previousElementSibling.classList.remove("is-clamped");
        contextMore.remove();
      });
    }
    const goalLink = els.detailContent.querySelector(".detail-goal-link");
    if (goalLink) {
      goalLink.addEventListener("click", async () => {
        // 閉じたカードが進行中のゴールに属するときなど、ゴールが別の表示にあるときは切り替えてから開く
        const target = allGoalItems().find((g) => g.key === goalLink.dataset.goalKey);
        const tab = target ? placeOf(target).tab : "active";
        if (tab !== state.tab && !isFiltering()) {
          applyTabState(tab, "goal");
          state.selectedKey = goalLink.dataset.goalKey;
          state.directItem = target || null;
          if (isMobile()) setMobileView("detail");
          await loadCards({ preserveSelectedKey: goalLink.dataset.goalKey, scrollToSelected: true, pushUrl: true });
          return;
        }
        if (target) showPlaceOf(target);
        selectCard(goalLink.dataset.goalKey, { pushHistory: true });
      });
    }
    bindRefCopyEvents();
    bindDetailEvents(card);
  }

  // 同じカードの間は textarea を作り直さない。作り直すとカーソルが外れ、スマホではキーボードも閉じる
  function renderComposer(card) {
    if (!card || card.state !== "open" || !isDecision(card)) {
      delete els.composer.dataset.key;
      els.composer.hidden = true;
      els.composer.innerHTML = "";
      return;
    }
    if (!state.selectedOptionByKey[card.key] && card.options.length > 0) {
      state.selectedOptionByKey[card.key] = card.options[0].id;
    }
    els.composer.hidden = false;
    if (els.composer.dataset.key !== card.key) buildComposer(card);
    replaceHtmlIfChanged(
      document.getElementById("composer-option"),
      card.options
        .map((opt, idx) => `<option value="${escapeHtml(opt.id)}">${idx + 1}. ${escapeHtml(opt.label)}</option>`)
        .join("")
    );
    syncSelectedOption(card);
  }

  function buildComposer(card) {
    els.composer.dataset.key = card.key;
    els.composer.innerHTML = `
      <section class="decision-panel" aria-label="判断入力">
        <div class="composer-choice">
          <select id="composer-option" class="composer-option" aria-label="選んでいる判断"></select>
          <div id="attach-area" class="attach-area"></div>
        </div>
        <textarea id="decision-note" class="note-field" rows="1">${escapeHtml(state.noteByKey[card.key] || "")}</textarea>
        <p id="note-error" class="note-error" role="alert" hidden>「その他」を選んだときは補足を書いてください。</p>
        <div class="action-row decision-bar">
          <button type="button" id="skip-btn" class="btn btn-secondary"></button>
          <button type="button" id="decide-submit-btn" class="btn btn-primary">この判断で返す</button>
        </div>
      </section>
    `;

    const noteEl = document.getElementById("decision-note");
    noteEl.addEventListener("input", () => {
      state.noteByKey[card.key] = noteEl.value;
      document.getElementById("note-error").hidden = true;
    });

    document
      .getElementById("composer-option")
      .addEventListener("change", (e) => chooseOption(card, e.target.value));

    attachments.bind(card, noteEl);

    document
      .getElementById("decide-submit-btn")
      .addEventListener("click", () => handleDecideRequest(getSelectedCard()));

    // detail が 0 はキーボード操作
    document
      .getElementById("skip-btn")
      .addEventListener("click", (e) => skipToNextDecision({ keepFocus: e.detail === 0 }));
    updateSkipButton();
  }

  const renderedHtml = new WeakMap();

  function replaceHtmlIfChanged(element, html) {
    if (renderedHtml.get(element) === html) return;
    element.innerHTML = html;
    renderedHtml.set(element, html);
  }

  function chooseOption(card, optionId) {
    state.selectedOptionByKey[card.key] = optionId;
    syncSelectedOption(card);
    document.getElementById("note-error").hidden = true;
    if (optionId === OTHER_OPTION_ID) document.getElementById("decision-note").focus({ preventScroll: true });
  }

  function syncSelectedOption(card) {
    const selected = state.selectedOptionByKey[card.key];
    els.detailContent.querySelectorAll(".option-btn").forEach((btn) => {
      const on = btn.dataset.optionId === selected;
      btn.classList.toggle("is-selected", on);
      btn.setAttribute("aria-pressed", on ? "true" : "false");
    });
    document.getElementById("composer-option").value = selected;
    const noteEl = document.getElementById("decision-note");
    const hint = selected === OTHER_OPTION_ID ? "「その他」の中身を書く" : "条件や期限など";
    noteEl.placeholder = `補足${noteRequirementLabel(selected)}${hint}`;
    noteEl.setAttribute("aria-label", `補足${noteRequirementLabel(selected)}`);
  }

  async function refreshCardKeepingSelection(key, changed) {
    try {
      const card = changed || (await api("GET", `/api/cards/${encodeURIComponent(key)}`)).card;
      state.cards = state.cards.map((c) => (c.key === key ? card : c));
      if (state.selectedKey === key) {
        state.directItem = card;
        state.fullItem = { version: itemVersion(card), item: card };
        renderDetailKeepingNoteFocus();
      }
    } catch (err) {
      showToast(`カードを読み直せませんでした: ${err.message}`);
    }
    await loadCards(state.selectedKey === key ? { preserveSelectedKey: key } : {});
  }

  function bindDetailEvents(card) {
    outbound.bind(els.detailContent, card);
    const optionButtons = els.detailContent.querySelectorAll(".option-btn");
    optionButtons.forEach((btn) => btn.addEventListener("click", () => chooseOption(card, btn.dataset.optionId)));
    if (optionButtons.length > 0) syncSelectedOption(card);

    const retryBtn = document.getElementById("retry-btn");
    if (retryBtn) {
      retryBtn.addEventListener("click", () => handleRetry(card));
    }
  }

  function decisionSummaryText(card) {
    const lines = [`選択: ${card.decision_label || card.decision_option || ""}`];
    if (card.decision_note) lines.push(`補足: ${card.decision_note}`);
    if (card.decision_attachments.length > 0) lines.push(`添付画像: ${card.decision_attachments.length}枚`);
    return escapeHtml(lines.join("\n"));
  }

  function handleDecideRequest(card) {
    if (!card) return;
    if (attachments.isUploading(card.key)) {
      showToast("画像の送信が終わるまでお待ちください");
      return;
    }
    const optionId = state.selectedOptionByKey[card.key];
    if (!optionId) {
      showToast("選択肢を選んでください");
      return;
    }
    const note = (state.noteByKey[card.key] || "").trim();
    if (optionId === OTHER_OPTION_ID && !note) {
      const errorEl = document.getElementById("note-error");
      if (errorEl) errorEl.hidden = false;
      const noteEl = document.getElementById("decision-note");
      if (noteEl) noteEl.focus();
      return;
    }

    if (outbound.blocksDecision(els.detailContent, card)) return;
    if (card.outbound && card.outbound.length > 0 && card.outbound_hash) {
      openConfirmModal(card, optionId, note);
      return;
    }
    executeDecide(card, optionId, note, null);
  }

  function openConfirmModal(card, optionId, note) {
    state.pendingOutboundConfirm = { card, optionId, note };
    const opt = card.options.find((o) => o.id === optionId);
    const bodyHtml = `
      <div class="outbound-meta">選択した判断: ${escapeHtml(opt ? opt.label : optionId)}</div>
      ${outbound.confirmHtml(card)}
    `;
    els.confirmModalBody.innerHTML = bodyHtml;
    els.confirmModal.hidden = false;
    els.confirmSubmitBtn.focus();
  }

  function closeConfirmModal() {
    els.confirmModal.hidden = true;
    state.pendingOutboundConfirm = null;
  }

  async function executeDecide(card, optionId, note, confirmedHash) {
    try {
      const payload = { option: optionId, note };
      const attachmentIds = attachments.ids(card.key);
      if (attachmentIds.length > 0) {
        payload.attachments = attachmentIds;
      }
      if (confirmedHash) {
        payload.confirmed_outbound_hash = confirmedHash;
      }
      const res = await api("POST", `/api/cards/${encodeURIComponent(card.key)}/decide`, payload);
      const updated = res.card;
      delete state.noteByKey[card.key];
      attachments.clear(card.key);
      delete els.composer.dataset.key;
      startUndoBar(updated);
      await loadCards({ advanceAfterKey: card.key });
    } catch (err) {
      showToast(`判断の確定に失敗しました: ${err.message}`);
      await refreshCardKeepingSelection(card.key);
    }
  }

  async function handleRetry(card) {
    try {
      await api("POST", `/api/cards/${encodeURIComponent(card.key)}/retry`, {});
      showToast("再送を開始しました");
      await loadCards();
      setTimeout(() => loadCards(), 1200);
    } catch (err) {
      showToast(`再送に失敗しました: ${err.message}`);
    }
  }

  function startUndoBar(card) {
    startUndo({
      selectKey: card.key,
      undoPath: `/api/cards/${encodeURIComponent(card.key)}/undo`,
      title: card.title,
      optionLabel: card.decision_label || card.decision_option,
      decidedAt: card.decided_at,
      graceUntil: card.grace_until,
    });
  }

  function startGoalUndoBar(goal) {
    const req = goal.close_request;
    startUndo({
      selectKey: goalItemKey(goal),
      undoPath: `/api/goals/${encodeURIComponent(goal.key)}/close-undo`,
      title: goal.title,
      optionLabel: req.label,
      decidedAt: req.requested_at,
      graceUntil: req.grace_until,
    });
  }

  function startUndo(target) {
    stopUndoBar();
    const decidedMs = target.decidedAt ? Date.parse(target.decidedAt) : Date.now();
    const graceUntilMs = target.graceUntil ? Date.parse(target.graceUntil) : Date.now() + 5000;
    const graceTotalMs = Math.max(1000, graceUntilMs - decidedMs);

    state.undoTarget = { ...target, graceUntilMs, graceTotalMs };

    els.undoSub.textContent = `${target.title}（${target.optionLabel}）`;
    els.undoBar.hidden = false;

    const tick = () => {
      if (!state.undoTarget) return;
      const remainingMs = state.undoTarget.graceUntilMs - Date.now();
      if (remainingMs <= 0) {
        stopUndoBar();
        setTimeout(() => loadCards(), 500);
        setTimeout(() => loadCards(), 2000);
        return;
      }
      const secs = Math.ceil(remainingMs / 1000);
      els.undoMessage.textContent = `返送まで ${secs}秒`;
      const ratio = Math.max(0, Math.min(1, remainingMs / state.undoTarget.graceTotalMs));
      els.undoProgressFill.style.transform = `scaleX(${ratio})`;
      state.undoRafId = requestAnimationFrame(tick);
    };
    state.undoRafId = requestAnimationFrame(tick);
  }

  function stopUndoBar() {
    if (state.undoRafId !== null) {
      cancelAnimationFrame(state.undoRafId);
      state.undoRafId = null;
    }
    state.undoTarget = null;
    els.undoBar.hidden = true;
  }

  async function handleUndo() {
    if (!state.undoTarget) return;
    const { selectKey: key, undoPath } = state.undoTarget;
    try {
      await api("POST", undoPath, {});
      stopUndoBar();
      state.selectedKey = key;
      const item = selectedListItem();
      if (item) showPlaceOf(item);
      await loadCards();
      if (isMobile()) {
        setMobileView("detail");
      }
      showToast("判断を取り消しました");
    } catch (err) {
      stopUndoBar();
      showToast(`取り消しできませんでした: ${err.message}`);
      await loadCards();
    }
  }

  // 判断前の並びで、判断したカードの下にあったカードを選ぶ。最後なら上のカードを選ぶ。
  // 再取得で並びが変わっても、判断前の並びを基準にする。判断待ちのカードを優先する。
  function neighborKey(prevKeys, decidedKey, cards) {
    const idx = prevKeys.indexOf(decidedKey);
    if (idx < 0) return null;
    const byKey = new Map(cards.map((c) => [c.key, c]));
    const order = [...prevKeys.slice(idx + 1), ...prevKeys.slice(0, idx).reverse()];
    const present = order.map((key) => byKey.get(key)).filter(Boolean);
    const open = present.find((c) => c.state === "open" && isDecision(c));
    // 判断待ちが無くなったら一覧へ戻す。ゴールや作業の詳細へは進めない
    return (open || (isOneList() ? null : present[0]) || {}).key || null;
  }

  function listPath() {
    return isFiltering()
      ? `/api/search?${new URLSearchParams({ q: state.query, project: state.project })}`
      : `/api/board?tab=${state.tab}`;
  }

  async function loadCards(options = {}) {
    const path = listPath();
    const filtering = isFiltering();
    const seq = ++state.loadSeq;
    const isStale = () => listPath() !== path || seq < state.appliedLoadSeq;
    state.loadsInFlight += 1;
    try {
      const data = await api("GET", path);
      const cards = requireList(data, "cards");
      const goals = requireList(data, "goals");
      const matchedGoalKeys = filtering ? new Set(requireList(data, "matched_goal_keys")) : null;
      const projects = requireList(data, "projects");
      if (isStale()) return;
      state.appliedLoadSeq = seq;
      const prevKeys = visibleCards().map((c) => c.key);
      const prevSelected = getSelectedCard();
      state.cards = cards;
      state.goals = goals;
      state.matchedGoalKeys = matchedGoalKeys;
      state.projects = projects;
      state.goalByCardKey = new Map(goals.flatMap((goal) => goal.card_keys.map((key) => [key, goal])));
      state.loaded = true;
      state.lastLoadedAt = new Date();
      hideLoadError();

      if (options.preserveSelectedKey) {
        state.selectedKey = options.preserveSelectedKey;
        const inVisible = visibleCards().some((c) => c.key === state.selectedKey);
        if (inVisible) {
          state.directItem = null;
        }
      } else if (options.advanceAfterKey && state.selectedKey === options.advanceAfterKey) {
        state.directItem = null;
        state.selectedKey = neighborKey(prevKeys, options.advanceAfterKey, visibleCards());
        els.detailScroll.scrollTop = 0;
        if (isMobile()) {
          setMobileView(state.selectedKey ? "detail" : "list");
        }
      }

      const isWritingNote = prevSelected?.key === state.selectedKey && Boolean(state.noteByKey[state.selectedKey]);
      if (filtering && isWritingNote && !selectedListItem()) {
        state.directItem = prevSelected;
      }
      ensureSelection();
      renderList();
      renderDetailKeepingNoteFocus();
      loadFullItem();
      syncUrlAndTitle({ push: Boolean(options.pushUrl) });
      if (options.advanceAfterKey || options.scrollToSelected) {
        const selectedEl = els.cardList.querySelector(".card-item.is-selected");
        if (selectedEl) selectedEl.scrollIntoView({ block: "nearest" });
      }

      if (!state.undoTarget && (state.tab === "active" || filtering)) {
        const decidedCard = state.cards.find(
          (c) => c.state === "decided" && !c.delivering && c.grace_until && Date.parse(c.grace_until) > Date.now()
        );
        const closingGoal = state.goals.find(
          (g) =>
            g.close_request &&
            g.close_request.state === "decided" &&
            !g.close_request.delivering &&
            Date.parse(g.close_request.grace_until) > Date.now()
        );
        if (decidedCard) {
          startUndoBar(decidedCard);
        } else if (closingGoal) {
          startGoalUndoBar(closingGoal);
        }
      }
    } catch (err) {
      if (isStale()) return;
      showLoadError(err);
    } finally {
      state.loadsInFlight -= 1;
    }
  }

  function reload() {
    return state.pendingItemNumber === null ? loadCards() : openItemByNumber(state.pendingItemNumber);
  }

  function formatClock(date) {
    return date.toLocaleTimeString("ja-JP", { hour: "2-digit", minute: "2-digit", second: "2-digit" });
  }

  // 次に読めるまで出し続ける。一覧を読めた後の失敗では詳細ペインに触らない（入力中のメモを消さないため）
  function showLoadError(err) {
    const kept = state.lastLoadedAt ? `${formatClock(state.lastLoadedAt)} 時点の一覧を表示しています。` : "";
    els.loadErrorText.textContent = `読み込めませんでした（${formatClock(new Date())}）: ${err.message}。${kept}`;
    els.loadError.hidden = false;
    state.loadFailed = true;
    if (!state.loaded) {
      renderList();
      renderDetailKeepingNoteFocus();
    }
  }

  function hideLoadError() {
    els.loadError.hidden = true;
    els.loadErrorText.textContent = "";
    state.loadFailed = false;
  }

  function selectCard(key, { pushHistory = true } = {}) {
    state.routeSeq += 1;
    state.directItem = null;
    state.pendingItemNumber = null;
    state.fullItemError = null;
    state.selectedKey = key;
    if (isMobile()) {
      setMobileView("detail");
    }
    renderList();
    renderDetail();
    syncUrlAndTitle({ push: pushHistory });
  }

  function applyTabState(tab, lane = DEFAULT_LANE[tab]) {
    state.tab = tab;
    state.lane = lane;
    state.cards = [];
    state.goals = [];
    state.matchedGoalKeys = null;
    state.goalByCardKey = new Map();
    state.pendingItemNumber = null;
    state.fullItemError = null;
    state.loaded = false;
    state.lastLoadedAt = null;
    renderTopTabs();
    hideLoadError();
  }

  async function openItemByNumber(num, { pushHistory = false } = {}) {
    const seq = ++state.routeSeq;
    state.loadsInFlight += 1;
    if (!state.loaded) {
      state.pendingItemNumber = num;
      renderDetailKeepingNoteFocus();
    }
    try {
      const res = await api("GET", `/api/items/${num}`);
      if (seq !== state.routeSeq) return false;
      state.pendingItemNumber = null;
      let directItem;
      if (res.kind === "goal" && res.goal) {
        directItem = toGoalItem(res.goal);
      } else if (res.kind === "card" && res.card) {
        directItem = res.card;
      } else {
        throw new Error(`#${num} を開けませんでした`);
      }

      const targetKey = directItem.key;
      const target = placeOf(directItem);
      const needTabSwitch = !isFiltering() && (state.tab !== target.tab || !state.loaded);
      if (needTabSwitch) {
        applyTabState(target.tab, target.lane);
      } else {
        showPlaceOf(directItem);
      }
      state.selectedKey = targetKey;
      state.directItem = directItem;
      state.fullItem = { version: itemVersion(directItem), item: directItem };
      if (isMobile()) {
        setMobileView("detail");
      }
      if (needTabSwitch) {
        renderList();
        renderDetail();
        await loadCards({ preserveSelectedKey: targetKey, scrollToSelected: true, pushUrl: pushHistory });
      } else {
        const inVisible = visibleCards().some((c) => c.key === targetKey);
        if (inVisible) state.directItem = null;
        renderList();
        renderDetail();
        syncUrlAndTitle({ push: pushHistory });
        const selectedEl = els.cardList.querySelector(".card-item.is-selected");
        if (selectedEl) selectedEl.scrollIntoView({ block: "nearest" });
      }
      return true;
    } catch (err) {
      if (seq !== state.routeSeq) return false;
      if (err.status === 404) {
        state.pendingItemNumber = null;
        state.directItem = null;
        await loadCards();
        showToast(`#${num} は見つかりませんでした`);
        return false;
      }
      if (!state.loaded) {
        showLoadError(err);
        await loadCards();
        if (seq !== state.routeSeq || !state.loaded) return false;
      }
      state.pendingItemNumber = null;
      showToast(`#${num} を読み込めませんでした: ${err.message}`);
      return false;
    } finally {
      state.loadsInFlight -= 1;
    }
  }

  function nextDecision() {
    const cards = visibleCards();
    const idx = cards.findIndex((c) => c.key === state.selectedKey);
    const isTarget = (c) => c.key !== state.selectedKey && c.state === "open" && isDecision(c);
    const below = cards.slice(idx + 1).find(isTarget);
    const card = below || cards.find(isTarget);
    return card ? { key: card.key, wraps: !below } : null;
  }

  function updateSkipButton() {
    const btn = document.getElementById("skip-btn");
    if (!btn) return;
    const next = nextDecision();
    btn.disabled = !next;
    const none = state.loaded && !next;
    btn.textContent = none ? "ほかの判断待ちなし" : next?.wraps ? "最初の判断に戻る" : "スキップして次へ";
  }

  function skipToNextDecision({ keepFocus }) {
    const next = nextDecision();
    if (!next) return;
    selectCard(next.key);
    if (keepFocus) document.getElementById("skip-btn")?.focus({ preventScroll: true });
    els.detailScroll.scrollTop = 0;
    const selectedEl = els.cardList.querySelector(".card-item.is-selected");
    if (selectedEl) selectedEl.scrollIntoView({ block: "nearest" });
  }

  function moveSelection(delta) {
    const cards = visibleCards();
    if (cards.length === 0) return;
    const idx = cards.findIndex((c) => c.key === state.selectedKey);
    const nextIdx = idx < 0 ? 0 : Math.max(0, Math.min(cards.length - 1, idx + delta));
    selectCard(cards[nextIdx].key, { pushHistory: false });
    const activeEl = els.cardList.querySelector(".card-item.is-selected");
    if (activeEl) {
      activeEl.scrollIntoView({ block: "nearest" });
    }
  }

  els.cardList.addEventListener("click", (e) => {
    const btn = e.target.closest(".card-item");
    if (!btn) return;
    selectCard(btn.dataset.key, { pushHistory: true });
  });

  els.laneTabs.addEventListener("click", (e) => {
    const tab = e.target.closest(".lane-tab");
    if (!tab) return;
    if (isOneList()) jumpToSection(tab.dataset.lane);
    else if (tab.dataset.lane !== state.lane) showLane(state.tab, tab.dataset.lane);
  });

  els.cardList.addEventListener("scroll", () => {
    if (!isOneList() || isJumping || isListHidden()) return;
    const lane = currentSection()?.dataset.section;
    if (!lane || lane === state.lane) return;
    state.lane = lane;
    renderLaneTabs();
  }, { passive: true });

  // toggle は親へ伝わらないので、キャプチャで受ける
  document.addEventListener("toggle", (e) => {
    const key = e.target.dataset?.fold;
    if (!key) return;
    if (e.target.open) state.openFolds.add(key);
    else state.openFolds.delete(key);
  }, true);

  els.mobileBackBtn.addEventListener("click", () => {
    state.directItem = null;
    state.selectedKey = null;
    setMobileView("list");
    renderList();
    renderDetail();
    syncUrlAndTitle({ push: true, clear: true });
  });

  let searchTimer = null;

  function applyFilter() {
    clearTimeout(searchTimer);
    const query = els.searchInput.value.trim();
    const project = els.projectSelect.value;
    if (query === state.query && project === state.project) return;
    state.query = query;
    state.project = project;
    state.routeSeq += 1;
    applyTabState(state.tab, state.lane);
    state.directItem = null;
    state.selectedKey = null;
    els.cardList.innerHTML = "";
    els.cardList.scrollTop = 0;
    renderList();
    return loadCards();
  }

  els.searchInput.addEventListener("input", () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(applyFilter, 250);
  });
  els.searchInput.addEventListener("keydown", (e) => {
    // Safari は変換を確定する Enter を isComposing なしの 229 で送る
    if (e.isComposing || e.keyCode === 229) return;
    if (e.key === "Escape") els.searchInput.value = "";
    if (e.key === "Escape" || e.key === "Enter") {
      e.preventDefault();
      applyFilter();
      els.searchInput.blur();
    }
  });
  els.projectSelect.addEventListener("change", () => {
    applyFilter();
    els.projectSelect.blur();
  });

  function showLane(tab, lane) {
    state.tab = tab;
    state.lane = lane;
    state.directItem = null;
    state.selectedKey = null;
    els.cardList.scrollTop = 0;
    ensureSelection();
    renderList();
    renderDetail();
    syncUrlAndTitle({ push: false });
  }

  function setTab(tab, lane = DEFAULT_LANE[tab]) {
    state.routeSeq += 1;
    setMobileView("list");
    if (isFiltering()) {
      showLane(tab, lane);
      return;
    }
    applyTabState(tab, lane);
    // 読み込みに失敗したときに、前のタブの一覧を残さない
    showLane(tab, lane);
    return loadCards();
  }

  for (const [tab, el] of [["active", els.tabActive], ["history", els.tabHistory]]) {
    el.addEventListener("click", () => {
      if (state.tab !== tab) setTab(tab);
    });
  }
  els.otherTabs.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-lane]");
    if (btn) setTab(btn.dataset.tab, btn.dataset.lane);
  });

  els.refreshBtn.addEventListener("click", () => reload());
  els.loadErrorRetry.addEventListener("click", () => reload());
  els.undoBtn.addEventListener("click", () => handleUndo());

  els.confirmCancelBtn.addEventListener("click", () => closeConfirmModal());
  els.confirmSubmitBtn.addEventListener("click", () => {
    if (!state.pendingOutboundConfirm) return;
    const { card, optionId, note } = state.pendingOutboundConfirm;
    closeConfirmModal();
    executeDecide(card, optionId, note, card.outbound_hash);
  });

  els.confirmModal.addEventListener("click", (e) => {
    if (e.target === els.confirmModal) {
      closeConfirmModal();
    }
  });

  document.addEventListener("keydown", (e) => {
    if (e.target === els.searchInput || e.target === els.projectSelect || outbound.isOpen()) return;
    if (!els.confirmModal.hidden) {
      if (e.key === "Escape") {
        e.preventDefault();
        closeConfirmModal();
      }
      return;
    }

    const activeTag = document.activeElement ? document.activeElement.tagName : "";
    const inInput = activeTag === "TEXTAREA" || activeTag === "INPUT";

    if (inInput) {
      if (e.key === "Escape") {
        document.activeElement.blur();
      } else if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) {
        e.preventDefault();
        const card = getSelectedCard();
        if (card && card.state === "open" && isDecision(card)) {
          handleDecideRequest(card);
        }
      }
      return;
    }

    if (e.metaKey || e.ctrlKey || e.altKey) return;
    if (activeTag === "SELECT" && !/^[1-9]$/.test(e.key)) {
      if (e.key === "Escape") document.activeElement.blur();
      return;
    }

    if (e.key === "j" || e.key === "ArrowDown") {
      e.preventDefault();
      moveSelection(1);
    } else if (e.key === "k" || e.key === "ArrowUp") {
      e.preventDefault();
      moveSelection(-1);
    } else if (e.key >= "1" && e.key <= "9") {
      const card = getSelectedCard();
      if (card && card.state === "open") {
        const optIdx = Number(e.key) - 1;
        if (card.options[optIdx]) {
          e.preventDefault();
          state.selectedOptionByKey[card.key] = card.options[optIdx].id;
          syncSelectedOption(card);
          document.getElementById("note-error").hidden = true;
        }
      }
    } else if (e.key === "Enter" && !document.activeElement?.closest("#skip-btn, .outbound-card")) {
      const card = getSelectedCard();
      if (card && card.state === "open" && isDecision(card)) {
        e.preventDefault();
        handleDecideRequest(card);
      } else if (card && card.state === "failed") {
        e.preventDefault();
        handleRetry(card);
      }
    } else if (e.key === "u" || e.key === "z") {
      if (state.undoTarget) {
        e.preventDefault();
        handleUndo();
      }
    } else if (e.key === "r") {
      e.preventDefault();
      reload();
    }
  });

  window.addEventListener("popstate", () => {
    const num = parseItemNumber(window.location.pathname, window.location.search, window.location.hash);
    if (num !== null) {
      openItemByNumber(num, { pushHistory: false });
      return;
    }
    state.routeSeq += 1;
    state.pendingItemNumber = null;
    state.directItem = null;
    if (isMobile()) {
      state.selectedKey = null;
      setMobileView("list");
      renderList();
      renderDetail();
      syncUrlAndTitle({ clear: true });
    } else {
      ensureSelection();
      renderList();
      renderDetail();
      syncUrlAndTitle();
    }
  });

  window.matchMedia("(max-width: 859px)").addEventListener("change", () => {
    if (!isMobile()) {
      els.mobileBackBtn.hidden = true;
      ensureSelection();
      renderList();
      renderDetailKeepingNoteFocus();
      syncUrlAndTitle();
    } else {
      els.mobileBackBtn.hidden = els.app.dataset.view !== "detail";
    }
  });

  // キーボードを出しても 100dvh は縮まないブラウザがあるので、見えている高さに合わせる
  const viewport = window.visualViewport;
  if (viewport) {
    const fitViewport = () => {
      const rootStyle = document.documentElement.style;
      if (viewport.scale === 1 && window.innerHeight - viewport.height > 100) {
        rootStyle.setProperty("--app-height", `${viewport.height}px`);
        window.scrollTo(0, 0);
      } else {
        rootStyle.removeProperty("--app-height");
      }
    };
    viewport.addEventListener("resize", fitViewport);
  }

  api("GET", "/api/health")
    .then((health) => {
      state.graceSeconds = health.grace_seconds;
      state.issueLabel = health.issue_label || state.issueLabel;
    })
    .catch(() => {})
    .finally(() => {
      renderDetail();
    });
  state.pendingItemNumber = parseItemNumber(window.location.pathname, window.location.search, window.location.hash);
  reload();
  // 閉じたものは増えるほど重く、開いている間に変わることも少ないので、読めた後は自動で読み直さない
  state.pollTimer = setInterval(() => {
    const awaitingReply =
      state.cards.some((c) => c.state === "decided") || state.goals.some((g) => g.close_request?.state === "decided");
    const filteredDue = awaitingReply || Date.now() - state.lastLoadedAt >= FILTERED_POLL_MS;
    const needsPoll = !state.loaded || (isFiltering() ? filteredDue : state.tab === "active");
    if (needsPoll && state.loadsInFlight === 0 && document.visibilityState === "visible" && els.confirmModal.hidden) {
      reload();
    }
  }, 5000);
})();
