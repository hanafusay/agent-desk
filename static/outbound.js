(function (root) {
  "use strict";

  const hasUnresolved = (card) => card.outbound_edits.some((e) => e.status !== "applied");
  const isEditable = (card) => card.state === "open" && card.owner === "human";
  const editAt = (card, index) => card.outbound_edits.find((e) => e.index === index);
  const isRewritten = (edit) => edit?.status === "applied" && edit.body !== edit.draft_body;

  // 編集中に担当が登録し直したカードから、同じ宛先の送信案を探す
  function relocate(outbound, index, expected) {
    const same = outbound
      .map((item, i) => ({ item, index: i }))
      .filter(({ item }) => item.channel === expected.channel && item.to === expected.to);
    return same.find((found) => found.index === index) || same[0] || null;
  }

  function create({ api, showToast, escapeHtml, onCardChanged, doc = root.document }) {
    const byId = (id) => doc.getElementById(id);
    const modal = byId("edit-modal");
    const bodyField = byId("edit-body");
    const notice = byId("edit-notice");
    const latest = byId("edit-latest");
    const saveBtn = byId("edit-save-btn");
    let editing = null;

    const cardPath = (key, action = "") => `/api/cards/${encodeURIComponent(key)}${action}`;

    function metaHtml(item, badge = "") {
      return `<div class="outbound-meta">${escapeHtml(item.channel)} / 宛先: ${escapeHtml(item.to)}${badge}</div>`;
    }

    function badgeHtml(card, index) {
      return isRewritten(editAt(card, index)) ? ' <span class="badge badge-info">編集済み</span>' : "";
    }

    function copyButtonHtml(body) {
      return `<button type="button" class="ref-copy-btn" data-copy-text="${escapeHtml(body)}" data-copy-label="本文をコピーしました" title="本文をコピー">本文コピー</button>`;
    }

    function actionHtml(card, edit, action, label, className) {
      const n = card.outbound_edits.indexOf(edit);
      return `<button type="button" class="${className}" data-outbound-action="${action}" data-edit="${n}">${label}</button>`;
    }

    function unresolvedHtml(card, edit, text, actions) {
      if (!isEditable(card)) {
        return `<p class="outbound-meta">使わなかった、あなたの文面</p><pre class="outbound-body">${escapeHtml(edit.body)}</pre>`;
      }
      return `
        <div class="outbound-conflict" role="alert">
          <p class="outbound-conflict-text">${text}</p>
          <pre class="outbound-body">${escapeHtml(edit.body)}</pre>
          <div class="outbound-conflict-actions">
            ${actions.map(([action, label, style]) => actionHtml(card, edit, action, label, `btn btn-compact ${style}`)).join("")}
          </div>
        </div>`;
    }

    function supersededHtml(card, edit) {
      return unresolvedHtml(
        card,
        edit,
        "あなたが編集した後に、担当が文面を出し直しました。上が担当の新しい文面、下があなたの文面です。どちらを使うか選ぶまで、判断を返せません。",
        [
          ["use-draft", "担当の新しい文面を使う", "btn-secondary"],
          ["use-edit", "自分の文面を使う", "btn-primary"],
        ]
      );
    }

    function removedHtml(card, edit) {
      return `
        <div class="outbound-card">
          <div class="outbound-head">${metaHtml(edit)}<div class="outbound-actions">${copyButtonHtml(edit.body)}</div></div>
          ${unresolvedHtml(
            card,
            edit,
            "あなたが編集した後に、担当がこの送信案を外しました。下はあなたの文面で、このままでは送られません。破棄するまで、判断を返せません。必要なら、コピーして補足に貼ってください。",
            [["discard", "自分の文面を破棄する", "btn-secondary"]]
          )}
        </div>`;
    }

    function originalHtml(card, edit) {
      return `
        <details class="outbound-original">
          <summary>担当の元の文面</summary>
          <pre class="outbound-body">${escapeHtml(edit.draft_body)}</pre>
          ${isEditable(card) ? actionHtml(card, edit, "revert", "元の文面に戻す", "ref-copy-btn") : ""}
        </details>`;
    }

    function itemHtml(card, item, index) {
      const edit = editAt(card, index);
      const superseded = edit?.status === "superseded";
      return `
        <div class="outbound-card">
          <div class="outbound-head">
            ${metaHtml(item, badgeHtml(card, index))}
            <div class="outbound-actions">
              ${isEditable(card) && !superseded ? `<button type="button" class="ref-copy-btn" data-outbound-action="edit" data-index="${index}">編集</button>` : ""}
              ${copyButtonHtml(item.body)}
            </div>
          </div>
          <pre class="outbound-body">${escapeHtml(item.body)}</pre>
          ${superseded ? supersededHtml(card, edit) : ""}
          ${isRewritten(edit) ? originalHtml(card, edit) : ""}
        </div>`;
    }

    function sectionHtml(card) {
      const removed = card.outbound_edits.filter((e) => e.status === "removed");
      if (card.outbound.length === 0 && removed.length === 0) return "";
      return `
        <section class="surface-section">
          <h3 class="section-label">外部送信案（下書き・全文）</h3>
          ${card.outbound.map((item, index) => itemHtml(card, item, index)).join("")}
          ${removed.map((edit) => removedHtml(card, edit)).join("")}
        </section>`;
    }

    function confirmHtml(card) {
      return card.outbound
        .map(
          (item, index) => `
        <div class="outbound-card">
          ${metaHtml(item, badgeHtml(card, index))}
          <pre class="outbound-body">${escapeHtml(item.body)}</pre>
        </div>`
        )
        .join("");
    }

    async function change(card, payload, message) {
      let changed;
      try {
        changed = (await api("POST", cardPath(card.key, "/outbound"), payload)).card;
        showToast(message);
      } catch (err) {
        showToast(`変更できませんでした: ${err.message}`);
      }
      await onCardChanged(card.key, changed);
    }

    const editActions = {
      "use-edit": (card, edit) => replaceBody(card, edit, edit.body, "自分の文面にしました"),
      "use-draft": (card, edit) => replaceBody(card, edit, edit.draft_body, "担当の新しい文面にしました"),
      revert: (card, edit) => replaceBody(card, edit, edit.draft_body, "元の文面に戻しました"),
      discard: (card, edit) => change(card, { discard: edit }, "自分の文面を破棄しました"),
    };

    function replaceBody(card, { index }, body, message) {
      return change(card, { index, expected: card.outbound[index], body }, message);
    }

    function bind(container, card) {
      container.querySelectorAll("[data-outbound-action]").forEach((btn) =>
        btn.addEventListener("click", () => {
          const { outboundAction, index, edit } = btn.dataset;
          if (outboundAction === "edit") open(card, Number(index));
          else editActions[outboundAction](card, card.outbound_edits[Number(edit)]);
        })
      );
    }

    function blocksDecision(container, card) {
      if (!hasUnresolved(card)) return false;
      showToast("先に、外部送信案の食い違いを片付けてください");
      container.querySelector(".outbound-conflict").scrollIntoView({ block: "center" });
      return true;
    }

    function showNotice(text, latestBody = null) {
      notice.textContent = text;
      notice.hidden = !text;
      latest.textContent = latestBody || "";
      latest.hidden = latestBody === null;
    }

    function open(card, index) {
      const item = card.outbound[index];
      editing = { key: card.key, index, expected: item, saving: false };
      byId("edit-destination").textContent = `${item.channel} / 宛先: ${item.to}`;
      bodyField.value = item.body;
      editing.initial = bodyField.value;
      bodyField.readOnly = false;
      saveBtn.disabled = false;
      showNotice("");
      modal.hidden = false;
      bodyField.focus({ preventScroll: true });
      bodyField.setSelectionRange(0, 0);
      bodyField.scrollTop = 0;
    }

    function close() {
      editing = null;
      modal.hidden = true;
      bodyField.blur();
    }

    function cancel() {
      if (!editing || editing.saving) return;
      if (bodyField.value !== editing.initial && !root.confirm("編集した内容を保存せずに閉じますか？")) return;
      close();
    }

    // 編集中の内容を、担当が登録し直した送信案に付け替える。もう保存できなければ false
    async function followNewDraft(target) {
      const { card } = await api("GET", cardPath(target.key));
      if (!isEditable(card)) {
        showNotice("このカードは判断待ちではなくなったため、保存できません。必要なら、本文をコピーしてから閉じてください。");
        return false;
      }
      const found = relocate(card.outbound, target.index, target.expected);
      if (!found) {
        showNotice("編集している間に、担当がこの送信案を外したため、保存できません。必要なら、本文をコピーしてから閉じてください。");
        return false;
      }
      target.index = found.index;
      target.expected = found.item;
      target.initial = found.item.body;
      showNotice(
        "編集している間に、担当が文面を出し直しました。下が担当の新しい文面です。もう一度保存すると、あなたの文面を使います。",
        found.item.body
      );
      return true;
    }

    async function save() {
      const target = editing;
      if (!target || target.saving || saveBtn.disabled) return;
      if (!bodyField.value.trim()) {
        showNotice("本文が空です。本文を書いてから保存してください。");
        return;
      }
      if (bodyField.value === target.initial) {
        close();
        return;
      }
      target.saving = true;
      saveBtn.disabled = true;
      bodyField.readOnly = true;
      let saved = null;
      let canSave = true;
      try {
        const { index, expected } = target;
        saved = (await api("POST", cardPath(target.key, "/outbound"), { index, expected, body: bodyField.value })).card;
      } catch (err) {
        try {
          if (err.status !== 409) throw err;
          canSave = await followNewDraft(target);
        } catch (failure) {
          showNotice(`保存できませんでした: ${failure.message}。編集した内容は残っています。`);
        }
      }
      target.saving = false;
      bodyField.readOnly = false;
      saveBtn.disabled = !canSave;
      if (!saved) return;
      close();
      showToast("編集した文面を保存しました");
      await onCardChanged(target.key, saved);
    }

    saveBtn.addEventListener("click", save);
    byId("edit-cancel-btn").addEventListener("click", cancel);
    modal.addEventListener("keydown", (e) => {
      // Safari は変換を確定・取り消すキーを isComposing なしの 229 で送る
      if (e.isComposing || e.keyCode === 229) return;
      if (e.key === "Escape") {
        e.preventDefault();
        cancel();
      } else if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) {
        e.preventDefault();
        save();
      }
    });

    return { sectionHtml, confirmHtml, bind, blocksDecision, isOpen: () => editing !== null };
  }

  const exported = { create, relocate };
  root.DecisionInboxOutbound = exported;
  if (typeof module !== "undefined" && module.exports) {
    module.exports = exported;
  }
})(typeof window !== "undefined" ? window : globalThis);
