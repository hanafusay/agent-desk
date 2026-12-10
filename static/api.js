// 判断ボードの API を呼ぶ。app.js と、node で動かすテスト（tests/test_static_js.py）の両方から使う。
(function (root) {
  "use strict";

  // 応答の本文を JSON として読めないときは、成功の応答でも失敗として扱う。
  // 空の結果として扱うと、画面が「0件」と表示してしまうため。
  async function api(method, path, body, fetchImpl = root.fetch) {
    const opts = { method, headers: {} };
    if (body !== undefined) {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body);
    }
    const res = await fetchImpl(path, opts);
    let data = null;
    try {
      data = await res.json();
    } catch (_err) {
      data = null;
    }
    if (!res.ok) {
      const d = data || {};
      const msg = d.details ? d.details.join(" / ") : d.message || d.error || `HTTP ${res.status}`;
      throw new Error(msg);
    }
    if (data === null || typeof data !== "object") {
      throw new Error(`応答を読めませんでした（HTTP ${res.status}）`);
    }
    return data;
  }

  // 一覧の応答に配列が無いときは失敗にする。呼び出し側は前の一覧を残す。
  function requireList(data, field) {
    if (!data || !Array.isArray(data[field])) {
      throw new Error(`応答に ${field} の一覧がありません`);
    }
    return data[field];
  }

  const exported = { api, requireList };
  root.DecisionInboxApi = exported;
  if (typeof module !== "undefined" && module.exports) {
    module.exports = exported;
  }
})(typeof window !== "undefined" ? window : globalThis);
