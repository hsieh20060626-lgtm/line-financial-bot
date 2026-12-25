/**
 * 川投顧 Google Apps Script Web App
 * 綁定既有 Google 試算表，客戶名單使用「工作表1」A 欄。
 * 公告防重複紀錄使用「公告紀錄」工作表。
 */
function jsonResponse(data) {
  return ContentService.createTextOutput(JSON.stringify(data))
    .setMimeType(ContentService.MimeType.JSON);
}

function doPost(e) {
  try {
    const body = JSON.parse((e && e.postData && e.postData.contents) || "{}");
    const action = String(body.action || "");

    // 驗證 Python 傳來的 API Secret；未設定或不符時一律拒絕。
    const expected = PropertiesService
      .getScriptProperties()
      .getProperty("GOOGLE_SHEET_API_SECRET");
    if (!expected || body.apiSecret !== expected) {
      throw new Error("未授權的請求");
    }

    const ss = SpreadsheetApp.getActiveSpreadsheet();

    if (action === "add") {
      const userId = String(body.userId || "").trim();
      if (!/^U[A-Za-z0-9]{9,}$/.test(userId)) {
        throw new Error("LINE UID 格式不正確");
      }
      const lock = LockService.getScriptLock();
      lock.waitLock(10000);
      try {
        const blockedSheet = ss.getSheetByName("客戶封鎖名單");
        if (blockedSheet && blockedSheet.getLastRow() > 1) {
          const blockedIds = blockedSheet.getRange(2, 1, blockedSheet.getLastRow() - 1, 1).getDisplayValues().flat();
          if (blockedIds.some(value => String(value).trim() === userId)) {
            return jsonResponse({status: "success", action: "add", blocked: true, verified: true});
          }
        }
        const sheet = ss.getSheetByName("工作表1");
        if (!sheet) throw new Error("找不到工作表1");
        const lastRow = sheet.getLastRow();
        const values = lastRow > 0
          ? sheet.getRange(1, 1, lastRow, 1).getDisplayValues().flat()
          : [];
        const exists = values.some(v => String(v).trim() === userId);
        if (!exists) sheet.appendRow([userId]);
        SpreadsheetApp.flush();
        const verifyLast = sheet.getLastRow();
        const verifyValues = verifyLast > 0
          ? sheet.getRange(1, 1, verifyLast, 1).getDisplayValues().flat()
          : [];
        const verified = verifyValues.some(v => String(v).trim() === userId);
        if (!verified) throw new Error("UID 寫入後驗證失敗");
        return jsonResponse({
          status: "success", action: "add",
          added: !exists, verified: true
        });
      } finally {
        lock.releaseLock();
      }
    }

    if (action === "get") {
      const sheet = ss.getSheetByName("工作表1");
      if (!sheet) throw new Error("找不到工作表1");
      const lastRow = sheet.getLastRow();
      const values = lastRow > 0
        ? sheet.getRange(1, 1, lastRow, 1).getDisplayValues().flat()
        : [];
      const blockedSheet = ss.getSheetByName("客戶封鎖名單");
      const blockedIds = blockedSheet && blockedSheet.getLastRow() > 1
        ? blockedSheet.getRange(2, 1, blockedSheet.getLastRow() - 1, 1).getDisplayValues().flat().map(v => String(v).trim())
        : [];
      const blockedSet = new Set(blockedIds);
      const seen = {};
      const userIds = values.map(v => String(v).trim())
        .filter(v => /^U[A-Za-z0-9]{9,}$/.test(v))
        .filter(v => !blockedSet.has(v))
        .filter(v => {
          if (seen[v]) return false;
          seen[v] = true;
          return true;
        });
      return jsonResponse({status: "success", userIds: userIds});
    }


    if (action === "list_customers") {
      const customerSheet = ss.getSheetByName("工作表1");
      if (!customerSheet) throw new Error("找不到工作表1");
      const raw = customerSheet.getLastRow() > 0
        ? customerSheet.getRange(1, 1, customerSheet.getLastRow(), 1).getDisplayValues().flat()
        : [];
      const blockedSheet = ss.getSheetByName("客戶封鎖名單");
      const blockedRaw = blockedSheet && blockedSheet.getLastRow() > 1
        ? blockedSheet.getRange(2, 1, blockedSheet.getLastRow() - 1, 1).getDisplayValues().flat()
        : [];
      const unique = values => [...new Set(values.map(v => String(v).trim()).filter(v => /^U[A-Za-z0-9]{9,}$/.test(v)))];
      const blockedCustomers = unique(blockedRaw);
      const blockedSet = new Set(blockedCustomers);
      const customers = unique(raw).filter(uid => !blockedSet.has(uid));
      return jsonResponse({status: "success", customers: customers, blockedCustomers: blockedCustomers});
    }

    if (action === "delete_customer") {
      const userId = String(body.userId || "").trim();
      if (!/^U[A-Za-z0-9]{9,}$/.test(userId)) throw new Error("LINE UID 格式不正確");
      const lock = LockService.getScriptLock();
      lock.waitLock(10000);
      try {
        const sheet = ss.getSheetByName("工作表1");
        if (!sheet) throw new Error("找不到工作表1");
        let blockedSheet = ss.getSheetByName("客戶封鎖名單");
        if (!blockedSheet) {
          blockedSheet = ss.insertSheet("客戶封鎖名單");
          blockedSheet.appendRow(["LINE UID", "停用時間"]);
        }
        const blockedIds = blockedSheet.getLastRow() > 1
          ? blockedSheet.getRange(2, 1, blockedSheet.getLastRow() - 1, 1).getDisplayValues().flat()
          : [];
        if (!blockedIds.some(value => String(value).trim() === userId)) blockedSheet.appendRow([userId, new Date()]);
        const lastRow = sheet.getLastRow();
        if (lastRow > 0) {
          const ids = sheet.getRange(1, 1, lastRow, 1).getDisplayValues().flat();
          for (let i = ids.length - 1; i >= 0; i--) {
            if (String(ids[i]).trim() === userId) sheet.deleteRow(i + 1);
          }
        }
        SpreadsheetApp.flush();
        const verifyLast = sheet.getLastRow();
        const verifyIds = verifyLast > 0 ? sheet.getRange(1, 1, verifyLast, 1).getDisplayValues().flat() : [];
        const verifyBlocked = blockedSheet.getLastRow() > 1 ? blockedSheet.getRange(2, 1, blockedSheet.getLastRow() - 1, 1).getDisplayValues().flat() : [];
        const deleted = !verifyIds.some(v => String(v).trim() === userId) && verifyBlocked.some(v => String(v).trim() === userId);
        if (!deleted) throw new Error("停用後驗證失敗");
        return jsonResponse({status: "success", deleted: true});
      } finally { lock.releaseLock(); }
    }

    if (action === "restore_customer") {
      const userId = String(body.userId || "").trim();
      if (!/^U[A-Za-z0-9]{9,}$/.test(userId)) throw new Error("LINE UID 格式不正確");
      const lock = LockService.getScriptLock();
      lock.waitLock(10000);
      try {
        const sheet = ss.getSheetByName("工作表1");
        if (!sheet) throw new Error("找不到工作表1");
        const blockedSheet = ss.getSheetByName("客戶封鎖名單");
        if (blockedSheet && blockedSheet.getLastRow() > 1) {
          const ids = blockedSheet.getRange(2, 1, blockedSheet.getLastRow() - 1, 1).getDisplayValues().flat();
          for (let i = ids.length - 1; i >= 0; i--) {
            if (String(ids[i]).trim() === userId) blockedSheet.deleteRow(i + 2);
          }
        }
        const lastRow = sheet.getLastRow();
        const ids = lastRow > 0 ? sheet.getRange(1, 1, lastRow, 1).getDisplayValues().flat() : [];
        if (!ids.some(value => String(value).trim() === userId)) sheet.appendRow([userId]);
        SpreadsheetApp.flush();
        const verifyLast = sheet.getLastRow();
        const verifyIds = verifyLast > 0 ? sheet.getRange(1, 1, verifyLast, 1).getDisplayValues().flat() : [];
        const stillBlocked = blockedSheet && blockedSheet.getLastRow() > 1
          ? blockedSheet.getRange(2, 1, blockedSheet.getLastRow() - 1, 1).getDisplayValues().flat().some(v => String(v).trim() === userId)
          : false;
        if (!verifyIds.some(v => String(v).trim() === userId) || stillBlocked) throw new Error("恢復後驗證失敗");
        return jsonResponse({status: "success", restored: true});
      } finally { lock.releaseLock(); }
    }

    if (action === "add_feedback") {
      const userId = String(body.userId || "").trim();
      const content = String(body.content || "").trim();
      const category = String(body.category || "一般建議").trim().slice(0, 40);
      if (!/^U[A-Za-z0-9]{9,}$/.test(userId)) throw new Error("LINE UID 格式不正確");
      if (!content || content.length > 2000) throw new Error("回饋內容需介於 1 至 2000 字");
      const lock = LockService.getScriptLock();
      lock.waitLock(10000);
      try {
        let sheet = ss.getSheetByName("客戶回饋");
        if (!sheet) {
          sheet = ss.insertSheet("客戶回饋");
          sheet.appendRow(["回饋編號", "提交時間", "LINE UID", "回饋內容", "分類", "狀態", "管理員備註"]);
        }
        if (sheet.getLastRow() === 0) {
          sheet.appendRow(["回饋編號", "提交時間", "LINE UID", "回饋內容", "分類", "狀態", "管理員備註"]);
        }
        const now = new Date();
        const stamp = Utilities.formatDate(now, Session.getScriptTimeZone(), "yyyyMMddHHmmss");
        const feedbackId = "FB-" + stamp + "-" + Utilities.getUuid().replace(/-/g, "").slice(0, 6).toUpperCase();
        sheet.appendRow([feedbackId, now, userId, content, category, "待處理", ""]);
        SpreadsheetApp.flush();
        return jsonResponse({status: "success", feedbackId: feedbackId, createdAt: now.toISOString()});
      } finally {
        lock.releaseLock();
      }
    }

    if (action === "list_feedback") {
      const sheet = ss.getSheetByName("客戶回饋");
      if (!sheet || sheet.getLastRow() < 2) {
        return jsonResponse({status: "success", feedbacks: []});
      }
      const limit = Math.max(1, Math.min(Number(body.limit) || 20, 100));
      const lastRow = sheet.getLastRow();
      const startRow = Math.max(2, lastRow - limit + 1);
      const rows = sheet.getRange(startRow, 1, lastRow - startRow + 1, 7).getDisplayValues();
      const feedbacks = rows.reverse().map(row => ({
        feedbackId: row[0], createdAt: row[1], userId: row[2],
        content: row[3], category: row[4], status: row[5], adminNote: row[6]
      }));
      return jsonResponse({status: "success", feedbacks: feedbacks});
    }

    if (action === "update_feedback") {
      const feedbackId = String(body.feedbackId || "").trim();
      const status = String(body.status || "").trim();
      const adminNote = String(body.adminNote || "").trim().slice(0, 500);
      const allowed = ["待處理", "評估中", "已完成", "不採用"];
      if (!/^FB-[A-Za-z0-9-]{10,40}$/.test(feedbackId) || !allowed.includes(status)) {
        throw new Error("回饋編號或狀態不正確");
      }
      const lock = LockService.getScriptLock();
      lock.waitLock(10000);
      try {
        const sheet = ss.getSheetByName("客戶回饋");
        if (!sheet || sheet.getLastRow() < 2) throw new Error("找不到回饋紀錄");
        const ids = sheet.getRange(2, 1, sheet.getLastRow() - 1, 1).getDisplayValues().flat();
        const index = ids.findIndex(value => String(value).trim() === feedbackId);
        if (index < 0) throw new Error("找不到回饋編號");
        const row = index + 2;
        sheet.getRange(row, 6, 1, 2).setValues([[status, adminNote]]);
        SpreadsheetApp.flush();
        return jsonResponse({status: "success", updated: true, feedbackId: feedbackId});
      } finally {
        lock.releaseLock();
      }
    }

    if (action === "claim_announcement") {
      const eventId = String(body.eventId || "").trim();
      const announcementKey = String(body.announcementKey || "").trim();
      const userId = String(body.userId || "").trim();
      if (!eventId || eventId.length > 200 ||
          !/^[a-f0-9]{64}$/i.test(announcementKey) ||
          !/^U[A-Za-z0-9]{9,}$/.test(userId)) {
        throw new Error("公告防重複資料格式不正確");
      }

      const lock = LockService.getScriptLock();
      lock.waitLock(10000);
      try {
        let sheet = ss.getSheetByName("公告紀錄");
        if (!sheet) {
          sheet = ss.insertSheet("公告紀錄");
          sheet.appendRow(["event_id", "announcement_key", "user_id", "created_at"]);
        }
        if (sheet.getLastRow() === 0) {
          sheet.appendRow(["event_id", "announcement_key", "user_id", "created_at"]);
        }
        const lastRow = sheet.getLastRow();
        const rows = lastRow > 1
          ? sheet.getRange(2, 1, lastRow - 1, 4).getValues()
          : [];
        const now = new Date();
        const cutoff = now.getTime() - 5 * 60 * 1000;
        const duplicate = rows.some(row => {
          const oldEvent = String(row[0] || "");
          const oldKey = String(row[1] || "");
          const oldTime = row[3] instanceof Date
            ? row[3].getTime() : new Date(row[3]).getTime();
          return oldEvent === eventId ||
            (oldKey === announcementKey && isFinite(oldTime) && oldTime >= cutoff);
        });
        if (duplicate) {
          return jsonResponse({status: "success", claimed: false, duplicate: true});
        }
        sheet.appendRow([eventId, announcementKey, userId, now]);
        SpreadsheetApp.flush();
        return jsonResponse({status: "success", claimed: true, duplicate: false});
      } finally {
        lock.releaseLock();
      }
    }

    const SWING_SHEET_NAME = "波段選股績效";
    const SWING_FIELDS = [
      "pick_id", "week", "pick_date", "code", "name", "kind", "regime", "rank",
      "signal_close", "stop", "target", "atr",
      "entry_date", "entry_price", "bench_entry",
      "status", "exit_date", "exit_price", "hit_target",
      "max_gain_pct", "max_dd_pct", "net_ret_pct", "bench_ret_pct", "excess_pct",
      "days_held", "updated_at"
    ];

    if (action === "list_swing_picks") {
      const sheet = ss.getSheetByName(SWING_SHEET_NAME);
      if (!sheet || sheet.getLastRow() < 2) {
        return jsonResponse({status: "success", records: []});
      }
      const limit = Math.max(1, Math.min(Number(body.limit) || 300, 1000));
      const lastRow = sheet.getLastRow();
      const startRow = Math.max(2, lastRow - limit + 1);
      const rows = sheet.getRange(startRow, 1, lastRow - startRow + 1, SWING_FIELDS.length).getDisplayValues();
      const records = rows
        .filter(row => String(row[0] || "").trim() !== "")
        .map(row => {
          const obj = {};
          for (let i = 0; i < SWING_FIELDS.length; i++) {
            obj[SWING_FIELDS[i]] = row[i];
          }
          return obj;
        });
      return jsonResponse({status: "success", records: records});
    }

    if (action === "upsert_swing_picks") {
      const incoming = Array.isArray(body.records) ? body.records : [];
      if (incoming.length === 0 || incoming.length > 100) {
        throw new Error("選股績效寫入筆數需介於 1 至 100");
      }
      const lock = LockService.getScriptLock();
      lock.waitLock(10000);
      try {
        let sheet = ss.getSheetByName(SWING_SHEET_NAME);
        if (!sheet) {
          sheet = ss.insertSheet(SWING_SHEET_NAME);
          sheet.appendRow(SWING_FIELDS);
        }
        if (sheet.getLastRow() === 0) {
          sheet.appendRow(SWING_FIELDS);
        }
        const lastRow = sheet.getLastRow();
        const existingIndex = {};
        if (lastRow > 1) {
          const ids = sheet.getRange(2, 1, lastRow - 1, 1).getDisplayValues().flat();
          for (let i = 0; i < ids.length; i++) {
            const id = String(ids[i] || "").trim();
            if (id) existingIndex[id] = i + 2;
          }
        }
        let inserted = 0;
        let updated = 0;
        const toAppend = [];
        for (let r = 0; r < incoming.length; r++) {
          const rec = incoming[r] || {};
          const pickId = String(rec.pick_id || "").trim();
          if (!pickId || pickId.length > 60) continue;
          const rowValues = SWING_FIELDS.map(f => {
            const v = rec[f];
            return (v === undefined || v === null) ? "" : v;
          });
          if (existingIndex[pickId]) {
            sheet.getRange(existingIndex[pickId], 1, 1, SWING_FIELDS.length).setValues([rowValues]);
            updated++;
          } else {
            toAppend.push(rowValues);
            existingIndex[pickId] = lastRow + toAppend.length;
            inserted++;
          }
        }
        if (toAppend.length > 0) {
          sheet.getRange(lastRow + 1, 1, toAppend.length, SWING_FIELDS.length).setValues(toAppend);
        }
        SpreadsheetApp.flush();
        return jsonResponse({status: "success", inserted: inserted, updated: updated});
      } finally {
        lock.releaseLock();
      }
    }

    throw new Error("不支援的 action");
  } catch (error) {
    return jsonResponse({status: "error", message: String(error && error.message || error)});
  }
}
