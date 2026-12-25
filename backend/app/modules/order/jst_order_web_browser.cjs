// 聚水潭普通订单网页只读读取器：正式订单接口查不到时，由同步任务自动兜底。
// 输入（标准输入 JSON）：{"oid_list":["6849600"]}；输出（标准输出）：
// {"ok":true,"items":[...],"requested":1,"matched":1}，仅输出快照所需字段。
// 使用已登录的订单列表页面按内部订单号筛选，读取页面自身 LoadDataToJSON 结果；
// 不点击导出模板、不下载文件、不写聚水潭。任何诊断信息都走 stderr。
const fs = require("fs");
const { chromium } = require(process.env.CRM_JST_PLAYWRIGHT || "/opt/crm-jst-browser-login/playwright");

const PROFILE = process.env.CRM_JST_PROFILE || "/var/lib/crm-jst-browser/profile";
const MAX_IDS = 50;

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
  if (!Array.isArray(ids) || !ids.length || ids.length > MAX_IDS) throw new Error("订单号数量不合法");
  const cleaned = ids.map((id) => String(id).trim());
  if (cleaned.some((id) => !/^\d{1,19}$/.test(id) || id === "0" || BigInt(id) >= 2n ** 63n)) {
    throw new Error("订单号格式不合法");
  }
  if (new Set(cleaned).size !== cleaned.length) throw new Error("订单号重复");
  return cleaned;
}

async function firstVisible(page, get, timeout = 30000, last = false) {
  const deadline = Date.now() + timeout;
  do {
    const frames = last ? [...page.frames()].reverse() : page.frames();
    for (const frame of frames) {
      try {
        const matches = await get(frame).all();
        if (last) matches.reverse();
        for (const match of matches) if (await match.isVisible()) return match;
      } catch {}
    }
    if (Date.now() < deadline) await page.waitForTimeout(250);
  } while (Date.now() < deadline);
  return null;
}

const text = (value, exact = true) => (frame) => frame.getByText(value, { exact });

async function need(page, get, label, timeout = 30000, last = false) {
  const locator = await firstVisible(page, get, timeout, last);
  if (!locator) throw new Error("未找到：" + label);
  return locator;
}

async function orderFilter(page) {
  return (
    (await firstVisible(
      page,
      (frame) => frame.getByRole("textbox", { name: "内部订单号", exact: true }),
      4500,
    )) ?? (await need(page, (frame) => frame.locator('input[placeholder*="批量搜索"]').first(), "内部订单号"))
  );
}

function legacyJson(body) {
  const index = body.indexOf("|");
  if (index < 0) return null;
  try {
    const outer = JSON.parse(body.slice(index + 1));
    let value = outer && outer.ReturnValue;
    if (typeof value === "string") value = JSON.parse(value);
    return value && typeof value === "object" ? value : null;
  } catch {
    return null;
  }
}

function cleanItem(item) {
  if (!item || typeof item !== "object") return null;
  return {
    oi_id: item.oi_id ?? null,
    sku_id: item.sku_id ?? null,
    name: item.name ?? null,
    qty: item.qty ?? null,
    price: item.price ?? null,
    amount: item.amount ?? null,
    is_gift: item.is_gift === true,
    sku_type: item.sku_type || "normal",
    raw_so_id: item.raw_so_id ?? null,
    src_combine_sku_id: item.src_combine_sku_id ?? item.combine_sku_id ?? null,
  };
}

function cleanRow(row) {
  return {
    o_id: String(row.o_id),
    so_id: row.so_id ?? null,
    shop_id: row.shop_id ?? null,
    shop_name: row.shop_name ?? null,
    src_status: row.src_status ?? null,
    type: row.type ?? null,
    labels: row.labels ?? null,
    order_date: row.order_date ?? null,
    pay_date: row.pay_date ?? null,
    pay_amount: row.pay_amount ?? null,
    paid_amount: row.paid_amount ?? null,
    freight: row.freight ?? null,
    free_amount: row.free_amount ?? null,
    shop_free_amount: row.shop_free_amount ?? null,
    platform_free_amount: row.platform_free_amount ?? null,
    currency: row.currency ?? null,
    buyer_id: row.buyer_id ?? null,
    drp_co_id_from: row.drp_co_id_from ?? null,
    drp_from: row.outer_drp_co_id_name || null,
    order_staff_name: row.order_staff_name || null,
    is_split: row.is_split === true,
    is_merge: row.is_merge === true,
    wms_co_id: row.wms_co_id ?? null,
    outer_pay_id: row.outer_pay_id ?? null,
    node: typeof row.node === "string" ? row.node : null,
    link_o_id: row.link_o_id ?? null,
    as_id: row.as_id ?? null,
    items: Array.isArray(row.items) ? row.items.map(cleanItem).filter(Boolean) : null,
  };
}

async function readResultCount(page) {
  for (const frame of page.frames()) {
    try {
      const found = await frame.evaluate(() => {
        const body = document.body ? document.body.innerText : "";
        const plain = body.match(/总共\s*\d+\s*页\s*(\d+)\s*条记录/);
        if (plain) return Number(plain[1]);
        const paged = body.match(/每页记录数\s*共\s*(\d+)条\s*\d+\/\d+页/);
        return paged ? Number(paged[1]) : null;
      });
      if (Number.isInteger(found)) return found;
    } catch {}
  }
  return null;
}

(async () => {
  const ids = readInput();
  const wanted = new Set(ids);
  let context;
  try {
    context = await chromium.launchPersistentContext(PROFILE, {
      executablePath: "/usr/bin/google-chrome",
      args: ["--restore-last-session", "--disable-dev-shm-usage"],
      headless: true,
      chromiumSandbox: true,
      acceptDownloads: false,
      viewport: { width: 1280, height: 840 },
    }).catch((error) => {
      if (/ProcessSingleton|SingletonLock|user data directory is already in use/i.test(error.message || "")) {
        throw new CodedError(20, "CRM_PROFILE_BUSY");
      }
      throw error;
    });

    const page = context.pages()[0] || (await context.newPage());
    let captureEnabled = false;
    const captured = new Map();

    context.on("response", async (response) => {
      if (!captureEnabled) return;
      const url = response.url();
      if (!url.includes("/app/order/order/list.aspx") || !/[?&]am___=LoadDataToJSON(?:&|$)/.test(url)) return;
      try {
        const body = await response.text();
        const data = legacyJson(body);
        if (!data || !Array.isArray(data.datas)) return;
        for (const row of data.datas) {
          if (!row || typeof row !== "object" || row.o_id === undefined || row.o_id === null) continue;
          const key = String(row.o_id);
          if (wanted.has(key)) captured.set(key, row);
        }
      } catch {}
    });

    await page.goto("https://www.erp321.com/epaas", {
      waitUntil: "domcontentloaded",
      timeout: 60000,
    });
    if (await firstVisible(page, text("账号密码登录"), 4000)) {
      throw new CodedError(21, "CRM_LOGIN_REQUIRED");
    }
    const reminder = await firstVisible(page, text(/订购到期或即将到期店铺\/异常提醒/, false), 3000);
    if (reminder) await page.mouse.click(1172, 162);
    if (await firstVisible(page, text("点击Logo图标，可快速搜索菜单！"), 1000)) await page.mouse.click(347, 36);
    await page.mouse.click(30, 82);
    await need(page, text("订单操作"), "订单菜单");
    await page.mouse.click(121, 67);
    await need(page, text("内部订单号"), "订单表");

    const filter = await orderFilter(page);
    captureEnabled = true;
    await filter.fill(ids.join(","));
    await filter.press("Enter");

    let observed = null;
    const countDeadline = Date.now() + 15000;
    while (Date.now() < countDeadline) {
      observed = await readResultCount(page);
      if (observed !== null) break;
      await sleep(250);
    }
    if (observed === null) throw new Error("未找到指定订单的结果数");
    if (observed > ids.length) throw new Error("网页返回数量超出请求范围");

    const rowsDeadline = Date.now() + 8000;
    while (Date.now() < rowsDeadline) {
      if (captured.size >= observed) break;
      await sleep(200);
    }
    const currentFilter = (await (await orderFilter(page)).inputValue()).trim();
    if (currentFilter !== ids.join(",")) throw new Error("内部订单号筛选值不一致");
    if (captured.size !== observed) throw new Error("网页订单结果未完整返回");

    const rows = [...captured.values()].map(cleanRow);
    if (rows.some((row) => !wanted.has(row.o_id))
        || new Set(rows.map((row) => row.o_id)).size !== rows.length) {
      throw new Error("网页订单结果范围不一致");
    }
    const output = { ok: true, items: rows, requested: ids.length, matched: rows.length };
    process.stdout.write(JSON.stringify(output));
  } catch (error) {
    const code = error instanceof CodedError ? error.exitCode : 1;
    const message = error instanceof CodedError ? error.message : `CR-ORDER-WEB-ERROR: ${error.message || error}`;
    process.stderr.write(message + "\n");
    process.exitCode = code;
  } finally {
    if (context) await context.close().catch(() => {});
  }
})();