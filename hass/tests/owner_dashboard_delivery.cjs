// AGE-596 V01. An already authorized document can arrive too late to hear another tab sign out.
// Use real response bodies and policies, with all requests answered inside the test.
const assert = require("node:assert/strict");
const {chromium} = require(process.env.PLAYWRIGHT_MODULE);
const {documents, allowed, denied} = JSON.parse(require("node:fs").readFileSync(0, "utf8"));
const base = "http://127.0.0.1:8471/admin/";

async function check(browser, name, order) {
  const context = await browser.newContext({serviceWorkers: "block"});
  const pages = [], checks = [], unexpected = [];
  const ready = Promise.withResolvers(), deliver = Promise.withResolvers();
  try {
    await context.route("**/*", async route => {
      const req = route.request();
      if (req.url() === base + "sign-in" && req.method() === "GET")
        return route.fulfill({body: "Signed out"});
      if (req.url() === base + name && req.method() === "GET") {
        pages.push(name);
        if (order === "late") {
          ready.resolve();
          await deliver.promise;
        }
        return route.fulfill(documents[name]);
      }
      if (req.url() === base + "account" && req.method() === "HEAD") {
        checks.push("HEAD");
        if (order === "pending") {
          ready.resolve();
          await deliver.promise;
        }
        return route.fulfill(order === "late" ? denied : allowed);
      }
      unexpected.push(req.method());
      return route.abort();
    });
    const other = await context.newPage();
    await other.goto(base + "sign-in");
    const page = await context.newPage();
    page.setDefaultTimeout(5000);
    await page.addInitScript(() => {
      window.revealed = false;
      new MutationObserver(() => {
        const main = document.querySelector("main");
        if (main && !main.hidden && main.querySelector("h1")) window.revealed = true;
      }).observe(document, {childList: true, attributes: true, subtree: true});
    });
    const opened = page.goto(base + name);
    if (order !== "current") {
      // Either the document itself or a positive answer to its HEAD is still on the way.
      await Promise.race([ready.promise, opened.then(() => page.waitForFunction(() => window.revealed)
        .then(() => assert.fail("revealed without waiting for revalidation")))]);
      await other.evaluate(() => {
        const channel = new BroadcastChannel("shop-sign-out");
        channel.postMessage("close");
        channel.close();
      });
      if (order === "pending") await page.getByText("Sign in to see the shop", {exact: true}).waitFor();
      deliver.resolve();
    }
    await opened;
    if (order === "current") {
      await page.locator("main h1").waitFor();
    } else {
      await page.getByText("Sign in to see the shop", {exact: true}).waitFor();
      await page.waitForLoadState("networkidle");
      assert.equal(await page.evaluate(() => window.revealed), false, name + " " + order);
      assert.equal(await page.locator("main h1").count(), 0);
    }
    assert.deepEqual(pages, [name]);
    assert.deepEqual(checks, ["HEAD"]);
    assert.deepEqual(unexpected, []);
  } finally {
    deliver.resolve();
    await context.close();
  }
}

(async () => {
  const browser = await chromium.launch({headless: true, executablePath: process.env.CHROMIUM_PATH || undefined});
  try {
    for (const name of Object.keys(documents)) {
      for (const order of ["current", "late", "pending"]) await check(browser, name, order);
    }
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
