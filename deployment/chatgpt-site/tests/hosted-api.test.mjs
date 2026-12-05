import assert from "node:assert/strict";
import test from "node:test";
import { readFileSync } from "node:fs";
import { createApi, ApiError, publicConfig, visibleSnapshot } from "../worker/api.mjs";

const userId = "11111111-1111-4111-8111-111111111111";
const accountId = "22222222-2222-4222-8222-222222222222";
const planId = "33333333-3333-4333-8333-333333333333";
const actionId = "44444444-4444-4444-8444-444444444444";
const env = { STOCK_COMP_SUPABASE_URL: "https://example.supabase.co", STOCK_COMP_SUPABASE_PUBLISHABLE_KEY: "sb_publishable_test" };
const strategies = ["All strategies — consensus", "Momentum V2"];
function snapshot(status = "CURRENT") {
  return { account: { portfolio_version: 1 }, portfolio: { cash: 95000, value: null }, positions: [{ ticker: "MSFT", price: null }], recommendations: [{ ticker: "AAPL" }], plan: { status }, regime: { name: "SIDEWAYS" } };
}
function request(path, method = "GET", body) {
  return new Request(`https://app.example/api/v1/${path}`, { method, headers: { Authorization: "Bearer user-token", "Content-Type": "application/json" }, ...(body ? { body: JSON.stringify(body) } : {}) });
}
function harness(handler = () => snapshot(), options = {}) {
  const calls = [];
  const api = createApi({ strategyNames: strategies, fetcher: async (target, config) => {
    calls.push({ url: String(target), ...config });
    if (String(target).endsWith("/auth/v1/user")) return Response.json({ id: userId });
    const value = await handler(String(target), config);
    return value instanceof Response ? value : Response.json(value);
  }, ...options });
  return { api, calls };
}

test("research and journal forward only authenticated read-only allowlisted paths", async () => {
  const configured = { ...env, STOCK_COMP_PYTHON_API_URL: "https://engine.onrender.com" };
  for (const path of ["research/company/AAPL", "recommendation-journal"]) {
    const { api, calls } = harness(() => ({ items: [] }));
    await api(request(path), configured);
    assert.equal(calls.length, 2);
    assert.equal(calls[1].url, `https://engine.onrender.com/v1/${path}`);
    assert.equal(calls[1].method, "GET");
    assert.equal(calls[1].headers.Authorization, "Bearer user-token");
    assert.equal(calls[1].body, undefined);
    await assert.rejects(api(request(path, "POST", {}), configured), e => e.status === 404);
  }
});

test("journal forwards a scoped continuation and rejects malformed cursors before compute", async () => {
  const {api,calls} = harness(() => ({}));
  const configured = {...env, STOCK_COMP_PYTHON_API_URL:"https://engine.onrender.com"};
  const query = "?cursor=" + planId + "%3A49";
  const req = request("recommendation-journal" + query + "&unexpected=ignored");
  req.headers.set("X-Portfolio-Id", accountId);
  await api(req,configured);
  assert.equal(calls.at(-1).url, "https://engine.onrender.com/v1/recommendation-journal" + query);
  assert.equal(calls.at(-1).headers["X-Portfolio-Id"], accountId);
  await assert.rejects(api(request("recommendation-journal?cursor=bad"),configured), e => e.status === 422);
  assert.equal(calls.filter(call=>call.url.includes("engine.onrender.com")).length,1);
});

test("snapshot update forwards declared intent only from the supported editor operations", async () => {
  for (const cause of ["EDITOR_SAVE","PORTFOLIO_RESET","CSV_IMPORT","PAPER_FILL"]) {
    const {api,calls} = harness(url => url.endsWith("update_competition_account_snapshot") ? accountId : snapshot());
    const req = request("accounts/current","PUT",{name:"Paper",starting_capital:1000,cash:1000,
      positions:[],snapshot_as_of:"2025-01-01T12:00:00Z",expected_portfolio_version:1,snapshot_cause:cause});
    req.headers.set("X-Portfolio-Id",accountId);
    if (cause === "PAPER_FILL") {
      await assert.rejects(api(req,env),e=>e.status===422);
      assert.equal(calls.length,1);
    } else {
      await api(req,{...env, STOCK_COMP_ACTIVITY_HISTORY_ENABLED:"true"});
      const write = calls.find(call=>call.url.endsWith("update_competition_account_snapshot"));
      assert.equal(JSON.parse(write.body).p_snapshot_cause,cause);
      assert.equal(write.headers["X-Portfolio-Id"],accountId);
    }
  }
});

test("default runtime submits new editor and reset requests once using the v53 signature", async () => {
  const legacyKeys = ["p_cash", "p_expected_portfolio_version", "p_name", "p_positions", "p_snapshot_as_of", "p_starting_capital"];
  for (const cause of ["EDITOR_SAVE", "CSV_IMPORT", "PORTFOLIO_RESET"]) {
    const {api, calls} = harness((url, options) => {
      if (url.endsWith("get_current_account_snapshot")) return snapshot();
      assert.ok(url.endsWith("update_competition_account_snapshot"));
      assert.deepEqual(Object.keys(JSON.parse(options.body)).sort(), legacyKeys);
      assert.equal(options.headers["X-Portfolio-Id"], accountId);
      return accountId;
    });
    const body = {name:"Paper", starting_capital:1000, cash:900, snapshot_as_of:"2025-01-01T12:00:00Z",
      positions:cause === "PORTFOLIO_RESET" ? [] : [{ticker:"AAPL", side:"LONG", quantity:1, average_price:100}],
      expected_portfolio_version:4, snapshot_cause:cause, STOCK_COMP_ACTIVITY_HISTORY_ENABLED:"true"};
    const req = request("accounts/current", "PUT", body);
    req.headers.set("X-Portfolio-Id", accountId);
    req.headers.set("STOCK_COMP_ACTIVITY_HISTORY_ENABLED", "true");
    await api(req, env);
    assert.equal(calls.length, 3);
    const sent = JSON.parse(calls[1].body);
    assert.equal(sent.p_expected_portfolio_version, 4);
    assert.equal(sent.p_positions.length, body.positions.length);
    assert.equal(JSON.parse(calls[2].body).p_account_id, accountId);
  }
});

test("ambiguous writes, missing signatures and failed reloads never redispatch an update", async () => {
  for (const failure of ["timeout", "signature", "reload"]) {
    let writes = 0;
    const {api} = harness(url => {
      if (url.endsWith("update_competition_account_snapshot")) {
        writes++;
        if (failure === "timeout") throw new DOMException("Timed out", "TimeoutError");
        if (failure === "signature") return Response.json({code:"PGRST202"}, {status:404});
        return accountId;
      }
      return Response.json({}, {status:500});
    });
    const req = request("accounts/current", "PUT", {name:"Paper", starting_capital:1000, cash:1000,
      positions:[], snapshot_as_of:"2025-01-01T12:00:00Z", expected_portfolio_version:1, snapshot_cause:"PORTFOLIO_RESET"});
    await assert.rejects(api(req, {...env, STOCK_COMP_ACTIVITY_HISTORY_ENABLED:"true"}), e => e.status >= 500);
    assert.equal(writes, 1);
  }
});

test("research refuses arbitrary destinations and malformed tickers", async () => {
  for (const path of ["research/company/https%3A%2F%2Fevil.example", "research/company/AAPL/extra", "research/company/TOOLONGTICKER"]) {
    const { api, calls } = harness();
    await assert.rejects(api(request(path), { ...env, STOCK_COMP_PYTHON_API_URL: "https://engine.onrender.com" }), e => e.status === 404);
    assert.equal(calls.length, 1);
  }
});
test("company research returns the provider evidence and availability supplied by Python", async () => {
  const report = {ticker:"AAPL", items:[], supplemental_items:[{
    kind:"ticker_news", title:"Fixture issuer report", published_at:"2026-12-01",
  }], providers:[{name:"massive", status:"ok"}, {name:"House annual index", status:"unavailable"}]};
  const {api, calls} = harness(() => report);
  const req = request("research/company/AAPL?provider=untrusted");
  req.headers.set("Cookie", "site-session");
  const result = await api(req, {...env, STOCK_COMP_PYTHON_API_URL:"https://compute.example.test"});
  assert.deepEqual(result, report);
  assert.equal(calls.length, 2);
  assert.equal(calls[1].url, "https://compute.example.test/v1/research/company/AAPL");
  assert.deepEqual(calls[1].headers, {Authorization:"Bearer user-token", "Content-Type":"application/json"});
});
test("native fetch retains its global receiver in Worker runtimes", async () => {
  const original = globalThis.fetch;
  let calls = 0;
  globalThis.fetch = function (target) {
    assert.equal(this, globalThis);
    calls += 1;
    return Promise.resolve(Response.json(String(target).endsWith("/auth/v1/user") ? { id: userId } : snapshot()));
  };
  try {
    const api = createApi({ strategyNames: strategies });
    assert.equal((await api(request("snapshot"), env)).portfolio.cash, 95000);
    assert.equal(calls, 2);
  } finally { globalThis.fetch = original; }
});
test("public config never exposes a server key, localhost compute, or fake demo", () => {
  assert.equal(publicConfig({ ...env, STOCK_COMP_SUPABASE_PUBLISHABLE_KEY: "sb_secret_no" }).storage_configured, false);
  assert.equal(publicConfig({ ...env, STOCK_COMP_PYTHON_API_URL: "http://127.0.0.1:8000" }).compute_configured, false);
  assert.equal(publicConfig(env).demo_mode, false);
  assert.equal(publicConfig(env).storage_configured, true);
  assert.equal(publicConfig({ ...env, STOCK_COMP_PYTHON_API_URL: "https://engine.onrender.com" }).compute_configured, true);
});
test("missing auth and storage fail before any account request", async () => {
  const { api, calls } = harness();
  await assert.rejects(api(new Request("https://app.example/api/v1/snapshot"), env), e => e.status === 401);
  await assert.rejects(api(request("snapshot"), {}), e => e.status === 503);
  assert.equal(calls.length, 0);
});
test("invalid Supabase user identity cannot access account rows", async () => {
  const { api, calls } = harness(() => null, { fetcher: async () => Response.json({ id: "bad" }) });
  await assert.rejects(api(request("snapshot"), env), e => e.status === 401);
  assert.equal(calls.length, 0);
});
test("snapshot uses caller token and preserves null prices and valuations", async () => {
  const { api, calls } = harness();
  const value = await api(request("snapshot"), env);
  assert.equal(value.portfolio.value, null);
  assert.equal(value.positions[0].price, null);
  assert.equal(calls[1].headers.Authorization, "Bearer user-token");
  assert.equal(calls[1].headers.apikey, env.STOCK_COMP_SUPABASE_PUBLISHABLE_KEY);
  assert.equal(JSON.parse(calls[1].body).p_account_id, null);
});
test("unavailable account gives onboarding 404, never demonstration data", async () => {
  const { api } = harness(() => null);
  await assert.rejects(api(request("snapshot"), env), e => e.status === 404);
});
test("stale portfolio suppresses current recommendations without changing saved source", () => {
  const original = snapshot("STALE");
  const value = visibleSnapshot(original);
  assert.deepEqual(value.recommendations, []);
  assert.equal(value.regime.name, "UNAVAILABLE");
  assert.equal(original.recommendations.length, 1);
});
test("account creation ignores caller ownership and reloads under caller RLS", async () => {
  const { api, calls } = harness(url => url.endsWith("create_or_get_competition_account") ? accountId : snapshot());
  await api(request("accounts", "POST", { name: "My account", starting_capital: 100000, cash: 100000, snapshot_as_of: "2026-10-10T12:00:00Z", user_id: "other" }), env);
  assert.deepEqual(Object.keys(JSON.parse(calls[1].body)).sort(), ["p_cash", "p_name", "p_snapshot_as_of", "p_starting_capital"]);
  assert.equal(JSON.parse(calls[2].body).p_account_id, accountId);
});
test("duplicate holdings rejected before snapshot replacement", async () => {
  const { api, calls } = harness();
  const position = { ticker: "MSFT", side: "LONG", quantity: 1, average_price: 100 };
  await assert.rejects(api(request("accounts/current", "PUT", { name: "My account", starting_capital: 100000, cash: 100000, snapshot_as_of: "2026-10-10T12:00:00Z", expected_portfolio_version: 1, positions: [position, position] }), env), e => e.status === 422);
  assert.equal(calls.length, 1);
});
test("cash, quantity, cost basis and version are validated before saving", async () => {
  const { api, calls } = harness();
  await assert.rejects(api(request("accounts/current", "PUT", { name: "My account", starting_capital: 100000, cash: -1, snapshot_as_of: "2026-10-10T12:00:00Z", expected_portfolio_version: 1, positions: [] }), env), e => e.status === 422);
  assert.equal(calls.length, 1);
});
test("paper actions preserve exact retry key and use checked database writer", async () => {
  const { api, calls } = harness(url => url.endsWith("record_recommendation_paper_action") ? actionId : snapshot());
  const result = await api(request("paper-actions", "POST", { recommendation_id: planId, quantity: 2, expected_portfolio_version: 1, idempotency_key: " key with  spaces " }), env);
  assert.equal(result.action_id, actionId);
  assert.equal(JSON.parse(calls[1].body).p_idempotency_key, " key with  spaces ");
  assert.equal(result.snapshot.portfolio.value, null);
});
test("too-short action retry identifiers and fractional paper shares fail", async () => {
  const { api, calls } = harness();
  for (const body of [{ quantity: 1, idempotency_key: "tiny" }, { quantity: 1.5, idempotency_key: "valid-key" }]) await assert.rejects(api(request("paper-actions", "POST", { recommendation_id: planId, expected_portfolio_version: 1, ...body }), env), e => e.status === 422);
  assert.equal(calls.length, 2);
});
test("database version conflict remains a conflict", async () => {
  const { api } = harness(() => Response.json({ code: "40001" }, { status: 400 }));
  await assert.rejects(api(request("snapshot"), env), e => e.status === 409);
});
test("missing compute blocks plan generation without saving or forging signals", async () => {
  const { api, calls } = harness();
  await assert.rejects(api(request("plans/current", "POST", { strategy: "Momentum V2" }), env), e => e.status === 503);
  assert.equal(calls.length, 1);
  assert.equal(calls.some(call => call.url.includes("save_generated")), false);
});
test("only fixed compute routes forward to HTTPS host and omit Site cookies", async () => {
  const { api, calls } = harness(() => ({ generated: true }));
  const result = await api(request("plans/current", "POST", { strategy: "Momentum V2" }), { ...env, STOCK_COMP_PYTHON_API_URL: "https://engine.onrender.com" });
  assert.equal(result.generated, true);
  assert.equal(calls[1].url, "https://engine.onrender.com/v1/plans/current");
  assert.deepEqual(Object.keys(calls[1].headers).sort(), ["Authorization", "Content-Type"]);
  assert.equal(calls[1].redirect, "manual");
});
test("hosted fetch works when runtime rejects redirect error mode", async () => {
  const api = createApi({ fetcher: async (target, options) => {
    if (options.redirect === "error") throw new TypeError("Unsupported redirect mode");
    assert.equal(options.redirect, "manual");
    return Response.json(String(target).endsWith("/auth/v1/user") ? { id: userId } : snapshot());
  } });
  assert.equal((await api(request("snapshot"), env)).portfolio.cash, 95000);
});
test("auth, storage and compute redirects are rejected without following credentials", async () => {
  for (const stage of ["auth", "storage", "compute"]) {
    let calls = 0;
    const api = createApi({ fetcher: async (target, options) => {
      calls++;
      assert.equal(options.redirect, "manual");
      const auth = String(target).endsWith("/auth/v1/user");
      return stage === "auth" || !auth
        ? new Response(null, { status: 302, headers: { Location: "https://untrusted.example" } })
        : Response.json({ id: userId });
    } });
    await assert.rejects(api(request(stage === "compute" ? "plans/current" : "snapshot", stage === "compute" ? "POST" : "GET", stage === "compute" ? {} : undefined), { ...env, STOCK_COMP_PYTHON_API_URL: "https://engine.onrender.com" }), e => e.status === 502 && e.message.includes("redirect"));
    assert.equal(calls, stage === "auth" ? 1 : 2);
  }
});
test("arbitrary paths never proxy or expose trusted plan writer", async () => {
  const { api, calls } = harness();
  await assert.rejects(api(request("rest/v1/rpc/save_generated_trading_plan", "POST", {}), env), e => e.status === 404);
  assert.equal(calls.length, 1);
});
test("saved settings compare timestamp and bind ownership to verified user", async () => {
  const { api, calls } = harness(() => [{ id: planId }]);
  const body = { name: "App settings", mode: "COMPETITION", rules: { strategy: "Momentum V2", app_settings: true } };
  await api(request("planning-profiles", "POST", { ...body, user_id: "forged" }), env);
  assert.equal(JSON.parse(calls[1].body).user_id, userId);
  await api(request(`planning-profiles/${planId}`, "PUT", { ...body, expected_updated_at: "2026-10-10T12:00:00Z" }), env);
  assert.equal(new URL(calls[3].url).searchParams.get("updated_at"), "eq.2026-10-10T12:00:00Z");
});
test("export contains full cloud table coverage and excludes user identifiers", async () => {
  const { api } = harness(() => [{ id: "row", user_id: userId }]);
  const result = await api(request("account-export"), env);
  assert.deepEqual(result.absent_tables, []);
  assert.equal(Object.keys(result.tables).length, 14);
  for (const name of ["holding_watch_settings", "holding_watch_alerts", "holding_watch_checks"]) assert.equal(result.counts[name], 1);
  assert.equal(result.counts.planning_profiles, 1);
  assert.equal("user_id" in result.tables.positions[0], false);
});
test("v53 exports preserve legacy watch settings and identify only proven missing tables", async () => {
  const name = "holding_watch_checks";
  const missing = {code:"PGRST205", message:`Could not find the table 'public.${name}' in the schema cache`};
  for (const [table, error, status, enabled, late, expected] of [
    [name, missing, 404, false, false, 200],
    [name, {code:"42P01", message:`relation "public.${name}" does not exist`}, 404, false, false, 200],
    [name, missing, 404, true, false, 503], [name, missing, 404, false, true, 503],
    [name, {...missing, message:"another relation is missing"}, 404, false, false, 503],
    ["plans", {code:"42P01", message:'relation "public.plans" does not exist'}, 404, false, false, 503],
    [name, missing, 403, false, false, 401], [name, missing, 500, false, false, 502],
    [name, {}, 200, false, false, 502],
  ]) {
    const {api} = harness(target => {
      const url = new URL(target);
      const relation = url.pathname.split("/").at(-1);
      if (relation === table) {
        if (late && url.searchParams.get("offset") === "0") return Array.from({length:500}, (_, id) => ({id}));
        return Response.json(error, {status});
      }
      if (relation === "holding_watch_settings") {
        assert.equal(url.searchParams.get("order"), "user_id.asc");
        return [{user_id:userId, enabled:true}];
      }
      return [];
    });
    const run = api(request("account-export"), {...env, STOCK_COMP_HOLDING_WATCH_UI_ENABLED:String(enabled)});
    if (expected === 200) {
      const exportData = await run;
      assert.deepEqual(exportData.absent_tables, [name]);
      assert.deepEqual(exportData.tables.holding_watch_settings, [{enabled:true}]);
    } else {
      await assert.rejects(run, e => e.status === expected);
    }
  }
});

test("upstream failures, redirects and invalid JSON never turn into successes", async () => {
  const { api } = harness(() => new Response("secret-error-data", { status: 500 }));
  await assert.rejects(api(request("snapshot"), env), e => e instanceof ApiError && e.status === 502 && !e.message.includes("secret-error-data"));
});

test("registry names preserve the actual Unicode planning modes", () => {
  const names = JSON.parse(readFileSync(new URL("../worker/strategies.json", import.meta.url), "utf8"));
  assert.ok(names.includes("All strategies — consensus"));
  assert.ok(names.includes("Automatic — market regime"));
  assert.ok(names.every(name => !name.includes("\ufffd")));
});
test("non-JSON errors retain auth and host-unavailable status", async () => {
  const { api } = harness(() => new Response("private upstream content", { status: 401 }));
  await assert.rejects(api(request("snapshot"), env), e => e.status === 401 && !e.message.includes("private upstream"));
  const compute = harness(() => new Response("host starting", { status: 503 }));
  await assert.rejects(compute.api(request("plans/current", "POST", {}), { ...env, STOCK_COMP_PYTHON_API_URL: "https://engine.onrender.com" }), e => e.status === 503);
});
test("compute response-body timeout gives a bounded timeout with retry guidance", async () => {
  const { api } = harness(() => new Response(new ReadableStream({ start(controller) { controller.error(new DOMException("private details", "AbortError")); } })));
  await assert.rejects(api(request("plans/current", "POST", {}), { ...env, STOCK_COMP_PYTHON_API_URL: "https://engine.onrender.com" }), e => e.status === 504 && e.message.includes("refresh") && !e.message.includes("private details"));
});
test("export rejects cumulative size before returning a partial archive", async () => {
  let pages = 0;
  const { api } = harness(() => { pages++; return [{ id: "row", payload: "x".repeat(1_000_000) }]; });
  await assert.rejects(api(request("account-export"), env), e => e.status === 413 && e.message.includes("No partial"));
  assert.ok(pages < 11);
});
