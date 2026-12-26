// 聚水潭供销订单只读读取器：由订单同步在正式接口查不到时自动调用。
// 输入（标准输入 JSON）：{"oid_list":["6844040"]}；输出（标准输出）：
// {"ok":true,"items":[...],"requested":1,"matched":1}，仅返回供销订单原始行。
// 任何诊断信息都走 stderr，避免污染 stdout JSON。
const fs = require("fs");


const PROFILE = process.env.CRM_JST_PROFILE || "/var/lib/crm-jst-browser/profile";
const ERP_HOME = "https://www.erp321.com/epaas";
const DISTRIBUTE_ORIGIN = "https://innerorder.scm121.com";
const API_URL = "https://innerapi.scm121.com/api/inner/order/list";
const LIST_BODY = {
  dateQueryType: "OrderDate",
  orderTypeEnum: "INCLUDE_SUP",
  orderStatus: ["WaitPay", "WaitConfirm", "WaitFConfirm", "WaitOuterSent", "Question", "Sent", "Delivering"],
  noteType: "NOFILTER",
  orderByKey: 0,
  ascOrDesc: false,
  pageNum: 1,
  pageSize: 100,
  searchType: 1,
};
const FALLBACK_APP_VERSION = "TOWER_20261223203213";

class CodedError extends Error {
  constructor(code, message) {
    super(message);
    this.exitCode = code;
  }
}

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

function readInput() {
  const raw = fs.readFileSync(0, "utf8").trim();
  if (!raw) throw new Error("缺少输入");
  const data = JSON.parse(raw);
  const ids = data && data.oid_list;
  if (!Array.isArray(ids) || !ids.length || ids.length > 300) throw new Error("订单号数量不合法");
  const cleaned = ids.map((id) => String(id).trim());
  if (cleaned.some((id) => !/^\d{1,19}$/.test(id) || id === "0" || BigInt(id) >= 2n ** 63n)) {
    throw new Error("订单号格式不合法");
  }
  if (new Set(cleaned).size !== cleaned.length) throw new Error("订单号重复");
  return cleaned;
}

function apiHeaders(token, captured) {
  const base = {
    "Content-Type": "application/json;charset=UTF-8",
    Accept: "application/json",
    Authorization: token,
    source: "SUPPLIER",
    appcode: "sc.scm121.com",
    "app-version": FALLBACK_APP_VERSION,
    Origin: DISTRIBUTE_ORIGIN,
    Referer: `${DISTRIBUTE_ORIGIN}/distribute`,
  };
  if (!captured) return base;
  const wanted = new Set(["content-type", "accept", "authorization", "source", "appcode",
    "app-version", "origin", "referer", "gwfp", "x-requested-with"]);
  for (const [key, value] of Object.entries(captured)) {
    const lower = key.toLowerCase();
    if (wanted.has(lower) && value) base[key] = value;
  }
  return base;
}

async function tokenFromCookies(context) {
  const cookies = await context.cookies();
  const cookie = cookies.find((item) => item.name === "DISTRYBUTION_TOKEN");
  if (!cookie || !cookie.value) return null;
  const nowSeconds = Date.now() / 1000;
  if (typeof cookie.expires === "number" && cookie.expires > 0 && cookie.expires <= nowSeconds + 30) return null;
  return cookie.value;
}

async function fetchOrders(context, token, captured, ids) {
  const items = [];
  for (let offset = 0; offset < ids.length; offset += 100) {
    const chunk = ids.slice(offset, offset + 100);
    const response = await context.request.post(API_URL, {
      headers: apiHeaders(token, captured),
      data: { ...LIST_BODY, oidList: chunk },
      timeout: 20000,
    });
    if (response.status() === 401 || response.status() === 403) {
      throw new CodedError(21, "CRM_LOGIN_REQUIRED");
    }
    if (!response.ok()) throw new Error(`供销订单接口 HTTP ${response.status()}`);
    let payload;
    try {
      payload = await response.json();
    } catch (error) {
      throw new Error("供销订单接口返回不是 JSON");
    }
    if (!payload || payload.success !== true || String(payload.code) !== "0000" || !Array.isArray(payload.data)) {
      const code = payload && payload.code ? String(payload.code) : "unknown";
      const message = payload && payload.message ? String(payload.message) : "接口失败";
      if (code === "1006" || /token/i.test(message)) {
        throw new CodedError(21, "CRM_LOGIN_REQUIRED");
      }
      throw new Error(`供销订单接口失败：${code} ${message}`);
    }
    const wanted = new Set(chunk);
    for (const row of payload.data) {
      if (row && wanted.has(String(row.oid))) items.push(row);
    }
  }
  return items;
}

async function openSupplyModule(context) {
  const page = context.pages()[0] || (await context.newPage());
  await page.goto(ERP_HOME, { waitUntil: "domcontentloaded", timeout: 60000 });
  const loginMarker = page.getByText("账号密码登录", { exact: true }).first();
  const distributionTab = page.getByText("分销", { exact: true }).first();
  const outcome = await Promise.race([
    distributionTab.waitFor({ state: "visible", timeout: 25000 }).then(() => "logged_in"),
    loginMarker.waitFor({ state: "visible", timeout: 25000 }).then(() => "login"),
  ]).catch(() => "timeout");
  if (outcome === "login") throw new CodedError(21, "CRM_LOGIN_REQUIRED");
  if (outcome !== "logged_in") throw new Error("聚水潭首页未就绪");
  await distributionTab.click({ timeout: 5000 });

  let menuFrame = null;
  const frameDeadline = Date.now() + 12000;
  while (Date.now() < frameDeadline) {
    for (const item of context.pages()) {
      for (const frame of item.frames()) {
        if (!frame.url().includes("gyl-menu")) continue;
        const hasGroup = await frame.evaluate(() =>
          [...document.querySelectorAll("h2,div,span")].some((el) => (el.innerText || "").trim() === "供应商工具")
        ).catch(() => false);
        if (hasGroup) { menuFrame = frame; break; }
      }
      if (menuFrame) break;
    }
    if (menuFrame) break;
    await sleep(300);
  }
  if (!menuFrame) throw new Error("未打开分销菜单");
  const clicked = await menuFrame.evaluate(() => {
    const groups = [...document.querySelectorAll(".group___2NIeQ")];
    const group = groups.find((el) => (el.querySelector("h2")?.innerText || "").includes("供应商工具"));
    let item = group
      ? [...group.querySelectorAll(".groupItem___fgLOe")].find((el) => (el.innerText || "").includes("供销订单"))
      : null;
    if (!item) {
      const candidates = [...document.querySelectorAll(".groupItem___fgLOe, a, button, li, div, span")]
        .filter((el) => el.children.length === 0 && (el.innerText || "").trim() === "供销订单");
      item = candidates[0] || null;
    }
    if (!item) return false;
    item.click();
    return true;
  }).catch(() => false);
  if (!clicked) throw new Error("未找到供销订单菜单");
  const deadline = Date.now() + 15000;
  while (Date.now() < deadline) {
    const token = await tokenFromCookies(context);
    if (token && context.pages().some((p) => p.url().includes("sc.scm121.com"))) return token;
    await sleep(300);
  }
  const token = await tokenFromCookies(context);
  if (!token) throw new CodedError(21, "CRM_LOGIN_REQUIRED");
  return token;
}

// Reuse the current tenant-checked collector session. Do not start another browser.
async function readSupply(context, ids) {
  const session = await tokenFromCookies(context) || await openSupplyModule(context);
  return fetchOrders(context, session, null, ids);
}
module.exports = {readSupply};

if (require.main === module) (async () => {
  const { chromium } = require(process.env.CRM_JST_PLAYWRIGHT || "/opt/crm-jst-browser-login/playwright");
  const ids = readInput();
  let context;
  try {
    context = await chromium.launchPersistentContext(PROFILE, {
      executablePath: "/usr/bin/google-chrome",
      headless: true,
      chromiumSandbox: true,
      acceptDownloads: false,
      viewport: { width: 1280, height: 840 },
      args: ["--disable-dev-shm-usage"],
    }).catch((error) => {
      if (/ProcessSingleton|SingletonLock|user data directory is already in use/i.test(error.message || "")) {
        throw new CodedError(20, "CRM_PROFILE_BUSY");
      }
      throw error;
    });

    let captured = null;
    context.on("request", (request) => {
      if (request.url().includes("innerapi.scm121.com/api/inner/order/list")) {
        const headers = request.headers();
        if (headers && (headers.authorization || headers.Authorization)) captured = headers;
      }
    });

    let token = await tokenFromCookies(context);
    let items = null;
    if (token) {
      try {
        items = await fetchOrders(context, token, null, ids);
      } catch (error) {
        if (!(error instanceof CodedError)) throw error;
        token = null; // 令牌失效：走网页刷新登录态，不直接判登录失败。
      }
    }
    if (!token) {
      token = await openSupplyModule(context);
      items = await fetchOrders(context, token, captured, ids);
    }
    const unique = new Map();
    for (const item of items) unique.set(String(item.oid), item);
    const output = { ok: true, items: [...unique.values()], requested: ids.length, matched: unique.size };
    process.stdout.write(JSON.stringify(output));
  } catch (error) {
    const code = error instanceof CodedError ? error.exitCode : 1;
    const message = error instanceof CodedError ? error.message : `CR-SUPPLY-ERROR: ${error.message || error}`;
    process.stderr.write(message + "\n");
    process.exitCode = code;
  } finally {
    if (context) await context.close().catch(() => {});
  }
})();
