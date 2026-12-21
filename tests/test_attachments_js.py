from __future__ import annotations

import json
import shutil
import subprocess
import unittest
from pathlib import Path

from app import blobs

ROOT = Path(__file__).resolve().parent.parent

NODE_SCRIPT = r"""
const assert = require("node:assert/strict");
const { api } = require(process.argv[1]);
const { create, planBatch, MAX_ATTACHMENTS, MAX_ATTACHMENT_BYTES } = require(process.argv[2]);

const png = (size = 10) => ({ type: "image/png", size });

function setup(apiImpl) {
  const toasts = [];
  const urls = { created: 0, revoked: [] };
  const urlApi = {
    createObjectURL: () => `blob:${++urls.created}`,
    revokeObjectURL: (u) => urls.revoked.push(u),
  };
  const att = create({ api: apiImpl, showToast: (m) => toasts.push(m), doc: null, urlApi, clipboard: null });
  return { att, toasts, urls };
}

(async () => {
  let seen = null;
  const fetchImpl = async (path, opts) => {
    seen = opts;
    return { ok: true, status: 201, json: async () => ({ attachment: { id: "x.png" } }) };
  };
  const blob = new Blob(["abc"], { type: "image/png" });
  await api("POST", "/api/attachments", blob, fetchImpl);
  assert.equal(seen.body, blob);
  assert.equal(seen.headers["Content-Type"], undefined);
  await api("POST", "/api/x", { a: 1 }, fetchImpl);
  assert.equal(seen.body, '{"a":1}');
  assert.equal(seen.headers["Content-Type"], "application/json");

  const plan = planBatch([png(), { type: "text/plain", size: 1 }, png(MAX_ATTACHMENT_BYTES + 1), png(), png()], MAX_ATTACHMENTS - 2);
  assert.deepEqual({ a: plan.accepted.length, big: plan.tooLarge, drop: plan.dropped }, { a: 2, big: 1, drop: 1 });
  assert.equal(planBatch([png()], MAX_ATTACHMENTS).accepted.length, 0);

  {
    let calls = 0;
    const { att, toasts } = setup(async () => { calls += 1; return { attachment: { id: "a.png" } }; });
    await att.upload("k", [png(MAX_ATTACHMENT_BYTES + 1)]);
    assert.equal(calls, 0);
    assert.equal(toasts.length, 1);
    assert.deepEqual(att.ids("k"), []);
  }

  {
    let n = 0;
    const { att, toasts } = setup(async () => ({ attachment: { id: `${++n}.png`, path: "/p" } }));
    await att.upload("k", Array.from({ length: 13 }, () => png()));
    assert.equal(att.ids("k").length, MAX_ATTACHMENTS);
    assert.equal(n, MAX_ATTACHMENTS);
    assert.equal(toasts.length, 1);
  }

  {
    let n = 0;
    const release = [];
    const { att, toasts } = setup(() => new Promise((resolve) => {
      release.push(() => resolve({ attachment: { id: `${++n}.png`, path: "/p" } }));
    }));
    const first = att.upload("k", Array.from({ length: 8 }, () => png()));
    assert.equal(att.isUploading("k"), true);
    const second = att.upload("k", Array.from({ length: 8 }, () => png()));
    assert.equal(toasts.length, 1);
    for (let i = 0; i < 10; i += 1) {
      while (release.length === 0) await new Promise((r) => setImmediate(r));
      release.shift()();
    }
    await Promise.all([first, second]);
    assert.equal(att.ids("k").length, MAX_ATTACHMENTS);
    assert.equal(att.isUploading("k"), false);
  }

  {
    const { att, toasts } = setup(async () => { throw new Error("HTTP 500"); });
    await att.upload("k", [png()]);
    assert.deepEqual(att.ids("k"), []);
    assert.match(toasts[0], /HTTP 500/);
    assert.equal(att.isUploading("k"), false);
  }

  {
    const { att, urls } = setup(async () => ({ attachment: { id: "same.png", path: "/p" } }));
    await att.upload("k", [png(), png()]);
    assert.deepEqual(att.ids("k"), ["same.png"]);
    att.clear("k");
    assert.deepEqual(att.ids("k"), []);
    assert.deepEqual(urls.revoked, ["blob:1"]);
  }
  console.log("ok");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""


@unittest.skipUnless(shutil.which("node"), "node が無い")
class AttachmentsClientTest(unittest.TestCase):
    def test_upload_limits_and_raw_blob_body(self) -> None:
        p = subprocess.run(
            ["node", "-e", NODE_SCRIPT, str(ROOT / "static" / "api.js"), str(ROOT / "static" / "attachments.js")],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout.strip(), "ok")

    def test_client_limits_match_server(self) -> None:
        p = subprocess.run(
            ["node", "-e", "const a = require(process.argv[1]); console.log(JSON.stringify([a.MAX_ATTACHMENTS, a.MAX_ATTACHMENT_BYTES]))",
             str(ROOT / "static" / "attachments.js")],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout), [blobs.MAX_ATTACHMENTS_PER_DECISION, blobs.MAX_ATTACHMENT_BYTES])


if __name__ == "__main__":
    unittest.main()
