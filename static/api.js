// 判断ボードの API を呼ぶ。app.js と、node で動かすテスト（tests/test_static_js.py）の両方から使う。
(function (root) {
  "use strict";

  const GET_TIMEOUT_MS = 15000;

  // 応答の本文を JSON として読めないときは、成功の応答でも失敗として扱う。
  // 空の結果として扱うと、画面が「0件」と表示してしまうため。
  async function api(method, path, body, fetchImpl = root.fetch) {
    const opts = { method, headers: {} };
    if (typeof Blob !== "undefined" && body instanceof Blob) {
      opts.body = body;
    } else if (body !== undefined) {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body);
    }
    if (method === "GET") opts.signal = AbortSignal.timeout(GET_TIMEOUT_MS);
    let res;
    try {
      res = await fetchImpl(path, opts);
    } catch (err) {
      if (err.name === "TimeoutError") throw new Error(`${GET_TIMEOUT_MS / 1000}秒待っても応答がありません`);
      throw err;
    }
    let data = null;
    try {
      data = await res.json();
    } catch (_err) {
      data = null;
    }
    if (!res.ok) {
      const d = data || {};
      const msg = d.details ? d.details.join(" / ") : d.message || d.error || `HTTP ${res.status}`;
      throw Object.assign(new Error(msg), { status: res.status });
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

  function isValidItemNumber(value) {
    return typeof value === "number" && Number.isInteger(value) && value > 0;
  }

  function formatItemId(number) {
    return isValidItemNumber(number) ? `#${number}` : "";
  }

  function itemPath(number) {
    return isValidItemNumber(number) ? `/items/${number}` : "/";
  }

  // /items/42 を正規URLとし、?id=42・?item=42・#42 からの流入も受け付ける。
  function parseItemNumber(pathname, search = "", hash = "") {
    const pathMatch = String(pathname || "").match(/^\/items\/([1-9]\d*)\/?$/);
    if (pathMatch) {
      return Number(pathMatch[1]);
    }
    if (search) {
      const params = new URLSearchParams(String(search).replace(/^\?/, ""));
      for (const key of ["id", "item"]) {
        const raw = (params.get(key) || "").trim();
        if (/^[1-9]\d*$/.test(raw)) {
          return Number(raw);
        }
      }
    }
    const hashMatch = String(hash || "").match(/^#([1-9]\d*)$/);
    if (hashMatch) {
      return Number(hashMatch[1]);
    }
    return null;
  }

  const exported = { api, requireList, isValidItemNumber, formatItemId, itemPath, parseItemNumber };
  root.DecisionInboxApi = exported;
  if (typeof module !== "undefined" && module.exports) {
    module.exports = exported;
  }
})(typeof window !== "undefined" ? window : globalThis);
