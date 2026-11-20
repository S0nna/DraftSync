import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, rmSync, readFileSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { openCollectorStore, reserveRequest, transaction } from "../store.mjs";

test("persists sliding-window reservations across restarts and enforces both limits", () => {
  const dir = mkdtempSync(join(tmpdir(), "draftsync-collector-test-"));
  try {
    let store = openCollectorStore(dir);
    const base = 1000000;
    for (let i = 0; i < 15; i++) assert.equal(reserveRequest(store.db, base), 0);
    assert.equal(reserveRequest(store.db, base), 1000);
    store.close();
    store = openCollectorStore(dir);
    assert.equal(reserveRequest(store.db, base + 999), 1);
    for (let second = 1; second <= 2; second++) {
      for (let i = 0; i < 15; i++) assert.equal(reserveRequest(store.db, base + second * 1000), 0);
    }
    assert.equal(reserveRequest(store.db, base + 3000), 117000);
    assert.equal(reserveRequest(store.db, base + 120000), 0);
    store.close();
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("exclusive lock rejects a second collector and transaction rolls back", () => {
  const dir = mkdtempSync(join(tmpdir(), "draftsync-collector-test-"));
  try {
    const store = openCollectorStore(dir);
    assert.throws(() => openCollectorStore(dir), /lock exists/);
    assert.throws(() => transaction(store.db, () => {
      store.db.prepare("INSERT INTO requests VALUES (1)").run();
      throw new Error("interrupt");
    }), /interrupt/);
    assert.equal(store.db.prepare("SELECT COUNT(*) AS count FROM requests").get().count, 0);
    store.close();
    const restarted = openCollectorStore(dir);
    restarted.close();
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("Linux recovers a dead owner's lock but refuses an unidentifiable lock", { skip: process.platform !== "linux" }, () => {
  const dir = mkdtempSync(join(tmpdir(), "draftsync-stale-lock-"));
  const lock = join(dir, "collector.lock");
  try {
    const bootId = readFileSync("/proc/sys/kernel/random/boot_id", "utf8").trim();
    writeFileSync(lock, JSON.stringify({ pid: 2147483647, bootId }));
    const store = openCollectorStore(dir);
    store.close();
    writeFileSync(lock, "");
    assert.throws(() => openCollectorStore(dir), /lock exists/);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});
