// 判断の補足に添える画像。app.js と、node で動かすテスト（tests/test_attachments_js.py）の両方から使う。
// 画像まわりの更新は、サムネイルの入れ物だけを直接書き換える。
// renderDetail を呼ぶと textarea が作り直され、スマホのキーボードが閉じるため。
(function (root) {
  "use strict";

  const MAX_ATTACHMENTS = 10;
  // サーバーの上限（app/blobs.py の MAX_ATTACHMENT_BYTES）と同じ値。超える画像は送らずに断る
  const MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024;

  // 渡された画像を、送るもの・大きすぎて断るもの・添付できる残り枚数を超えて落とすものに分ける。
  // taken は、添付済みと送信中を合わせた枚数。
  function planBatch(blobs, taken) {
    const images = blobs.filter((b) => b && typeof b.type === "string" && b.type.startsWith("image/"));
    const fits = images.filter((b) => b.size <= MAX_ATTACHMENT_BYTES);
    const remaining = Math.max(0, MAX_ATTACHMENTS - taken);
    const accepted = fits.slice(0, remaining);
    return { accepted, tooLarge: images.length - fits.length, dropped: fits.length - accepted.length };
  }

  function create({ api, showToast, doc = root.document, urlApi = root.URL, clipboard = root.navigator && root.navigator.clipboard }) {
    const listByKey = {};
    const uploadingByKey = {};
    let activeKey = null;

    const listOf = (key) => listByKey[key] || [];
    const uploadingOf = (key) => uploadingByKey[key] || 0;

    function refresh(key) {
      if (!doc || activeKey !== key) return;
      const strip = doc.getElementById("attach-strip");
      if (!strip) return;
      strip.replaceChildren(
        ...listOf(key).map((att) => {
          const item = doc.createElement("div");
          item.className = "attach-item";
          const img = doc.createElement("img");
          img.src = att.previewUrl;
          img.alt = "添付画像";
          const remove = doc.createElement("button");
          remove.type = "button";
          remove.className = "attach-remove";
          remove.setAttribute("aria-label", "この画像を外す");
          remove.textContent = "×";
          remove.addEventListener("click", () => removeOne(key, att.id));
          item.append(img, remove);
          return item;
        })
      );
      const uploading = uploadingOf(key);
      const status = doc.getElementById("attach-status");
      if (status) status.textContent = uploading > 0 ? `画像を送信中（${uploading}枚）…` : "";
      const submit = doc.getElementById("decide-submit-btn");
      if (submit) submit.disabled = uploading > 0;
    }

    function removeOne(key, id) {
      const gone = listOf(key).find((a) => a.id === id);
      if (gone) urlApi.revokeObjectURL(gone.previewUrl);
      listByKey[key] = listOf(key).filter((a) => a.id !== id);
      refresh(key);
    }

    function clear(key) {
      listOf(key).forEach((a) => urlApi.revokeObjectURL(a.previewUrl));
      delete listByKey[key];
    }

    async function upload(key, blobs) {
      const { accepted, tooLarge, dropped } = planBatch(blobs, listOf(key).length + uploadingOf(key));
      if (tooLarge > 0) {
        showToast(`画像は1枚${MAX_ATTACHMENT_BYTES / (1024 * 1024)}MBまでです（${tooLarge}枚は添付しませんでした）`);
      }
      if (dropped > 0) {
        showToast(`添付できる画像は${MAX_ATTACHMENTS}枚までです（${dropped}枚は追加しませんでした）`);
      }
      if (accepted.length === 0) return;
      uploadingByKey[key] = uploadingOf(key) + accepted.length;
      refresh(key);
      for (const blob of accepted) {
        try {
          const { attachment } = await api("POST", "/api/attachments", blob);
          if (!attachment || typeof attachment.id !== "string") {
            throw new Error("応答に attachment がありません");
          }
          if (!listOf(key).some((a) => a.id === attachment.id)) {
            listByKey[key] = [
              ...listOf(key),
              { id: attachment.id, path: attachment.path, previewUrl: urlApi.createObjectURL(blob) },
            ];
          }
        } catch (err) {
          showToast(`画像を添付できませんでした: ${err.message}`);
        } finally {
          uploadingByKey[key] -= 1;
          refresh(key);
        }
      }
    }

    function button(id, label) {
      const btn = doc.createElement("button");
      btn.type = "button";
      btn.id = id;
      btn.className = "btn btn-secondary btn-compact";
      btn.textContent = label;
      return btn;
    }

    // 詳細ペインを描いた直後に呼ぶ。#attach-area に操作を組み立て、補足の textarea への貼り付けも受ける。
    function bind(card, noteEl) {
      activeKey = card.key;
      const area = doc && doc.getElementById("attach-area");
      if (!area) return;
      const strip = doc.createElement("div");
      strip.id = "attach-strip";
      strip.className = "attach-strip";
      const actions = doc.createElement("div");
      actions.className = "attach-actions";
      const input = doc.createElement("input");
      input.type = "file";
      input.accept = "image/*";
      input.multiple = true;
      input.hidden = true;
      const pick = button("attach-pick-btn", "画像を添付");
      pick.addEventListener("click", () => input.click());
      input.addEventListener("change", () => {
        const files = Array.from(input.files || []);
        input.value = "";
        upload(card.key, files);
      });
      const status = doc.createElement("span");
      status.id = "attach-status";
      status.className = "attach-status";
      status.setAttribute("role", "status");
      actions.append(pick);
      if (clipboard && clipboard.read) {
        const paste = button("attach-paste-btn", "クリップボードの画像を貼る");
        paste.addEventListener("click", async () => {
          try {
            const blobs = [];
            for (const item of await clipboard.read()) {
              const type = item.types.find((t) => t.startsWith("image/"));
              if (type) blobs.push(await item.getType(type));
            }
            if (blobs.length === 0) {
              showToast("クリップボードに画像がありません");
              return;
            }
            upload(card.key, blobs);
          } catch (err) {
            showToast(`クリップボードを読めませんでした: ${err.message}`);
          }
        });
        actions.append(paste);
      }
      actions.append(status, input);
      area.replaceChildren(strip, actions);
      if (noteEl) {
        noteEl.addEventListener("paste", (event) => {
          const data = event.clipboardData;
          if (!data) return;
          const files = Array.from(data.files || []).filter((f) => f.type.startsWith("image/"));
          if (files.length === 0) return;
          if (!data.getData("text/plain")) event.preventDefault();
          upload(card.key, files);
        });
      }
      refresh(card.key);
    }

    return {
      bind,
      upload,
      clear,
      ids: (key) => listOf(key).map((a) => a.id),
      isUploading: (key) => uploadingOf(key) > 0,
    };
  }

  const exported = { create, planBatch, MAX_ATTACHMENTS, MAX_ATTACHMENT_BYTES };
  root.DecisionInboxAttachments = exported;
  if (typeof module !== "undefined" && module.exports) {
    module.exports = exported;
  }
})(typeof window !== "undefined" ? window : globalThis);
