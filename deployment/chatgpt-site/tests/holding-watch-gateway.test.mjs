import assert from "node:assert/strict";
import test from "node:test";
import {createApi, publicConfig} from "../worker/api.mjs";

const owner = "11111111-1111-4111-8111-111111111111";
const account = "22222222-2222-4222-8222-222222222222";
const other = "33333333-3333-4333-8333-333333333333";
const env = {STOCK_COMP_SUPABASE_URL: "https://auth.example.test", STOCK_COMP_SUPABASE_PUBLISHABLE_KEY: "sb_publishable_fixture",
  STOCK_COMP_PYTHON_API_URL: "https://compute.example.test", STOCK_COMP_HOLDING_WATCH_UI_ENABLED: "true"};
const user = {id: owner, email: "test@example.invalid", email_confirmed_at: "2026-12-01T00:00:00Z"};
const prefs = {enabled: true, email_enabled: true, muted_classes: ["price_move"]};
const route = "/v1/holding-watch/scoped";
const status = {account_id: account, health: "disabled", settings: {enabled: false, email_enabled: false, muted_classes: []},
  alerts: [], research_enabled: true, schedule: "Weekdays", schedule_configured: false};
function fixture({identity = user, owned = account, report = status} = {}) {
  const calls = [];
  const api = createApi({fetcher: async (address, options) => {
    const url = new URL(address);
    calls.push({url, options});
    assert.equal(options.redirect, "manual");
    if (url.pathname === "/auth/v1/user") return Response.json(identity);
    if (url.pathname === "/rest/v1/rpc/selected_portfolio_id") return Response.json(owned);
    assert.equal(url.href, "https://compute.example.test" + route);
    return report instanceof Response ? report : Response.json(report);
  }});
  function request(input, options = {}) {
    const headers = {Authorization: "Bearer fixture", "X-Portfolio-Id": account, "Content-Type": "application/json", Cookie: "private", ...options.headers};
    if (!headers.Authorization) delete headers.Authorization;
    if (!headers["X-Portfolio-Id"]) delete headers["X-Portfolio-Id"];
    return api(new Request("https://site.example.test/api" + route, {headers, method: input ? "PUT" : "GET",
      body: input ? JSON.stringify(input) : undefined}), options.env ?? env);
  }
  return {request, calls};
}

test("watch rollout defaults off and config discovery never enrolls a portfolio", async () => {
  for (const overrides of [{STOCK_COMP_HOLDING_WATCH_UI_ENABLED: undefined}, {STOCK_COMP_HOLDING_WATCH_UI_ENABLED: "false"},
    {STOCK_COMP_PYTHON_API_URL: ""}, {STOCK_COMP_SUPABASE_PUBLISHABLE_KEY: ""}]) {
    const disabled = {...env, ...overrides};
    assert.equal(publicConfig(disabled).holding_watch_available, false);
    const h = fixture();
    for (const body of [null, prefs]) await assert.rejects(h.request(body, {env: disabled}), e => e.status === 503);
    assert.ok(h.calls.every(c => c.url.pathname === "/auth/v1/user"));
  }
  const api = createApi({fetcher: () => assert.fail("Public config cannot contact a provider")});
  assert.equal((await api(new Request("https://site.example.test/api/v1/config"), env)).holding_watch_available, true);
});

test("watch reads and explicit email consent forward only the token, selected portfolio and preferences", async () => {
  const h = fixture();
  assert.equal((await h.request()).research_enabled, false);
  await h.request(prefs);
  assert.deepEqual(h.calls.map(c => c.url.pathname), ["/auth/v1/user","/rest/v1/rpc/selected_portfolio_id",route,
    "/auth/v1/user","/rest/v1/rpc/selected_portfolio_id",route]);
  for (const c of [h.calls[1],h.calls[4]]) {
    assert.equal(c.options.headers["X-Portfolio-Id"], account);
    assert.equal(c.options.headers.Authorization, "Bearer fixture");
    assert.equal(c.options.body, "{}");
  }
  for (const c of [h.calls[2],h.calls[5]]) assert.deepEqual(c.options.headers,
    {Authorization:"Bearer fixture","Content-Type":"application/json","X-Portfolio-Id":account});
  assert.equal(h.calls[2].options.method, "GET"); assert.equal(h.calls[2].options.body, undefined);
  assert.equal(h.calls[5].options.method, "PUT"); assert.deepEqual(JSON.parse(h.calls[5].options.body), prefs);
});

test("wrong scope, anonymous sessions, unverified email and injected preference fields never reach compute", async () => {
  for (const [setup, input, options, expected] of [
    [{}, null, {headers:{Authorization:null}}, 401], [{}, prefs, {headers:{"X-Portfolio-Id":null}}, 422],
    [{}, prefs, {headers:{"X-Portfolio-Id":"invalid"}}, 422], [{owned:other}, prefs, {}, 403],
    [{identity:{...user,is_anonymous:true}}, prefs, {}, 403], [{identity:{...user,email_confirmed_at:null}}, prefs, {}, 403],
    [{}, {...prefs,email:user.email}, {},422], [{}, {...prefs,account_id:other}, {},422], [{}, {...prefs,enabled:false}, {},422],
    [{}, {...prefs,email_enabled:"true"}, {},422], [{}, {...prefs,muted_classes:["bad"]}, {},422],
  ]) {
    const h = fixture(setup);
    await assert.rejects(h.request(input, options), e => e.status === expected);
    assert.ok(h.calls.every(c => c.url.hostname === "auth.example.test"));
  }
  const unverified = fixture({identity:{...user,email_confirmed_at:null}});
  await unverified.request({...prefs,email_enabled:false});
  assert.equal(unverified.calls.at(-1).options.method, "PUT");
});

test("old, unavailable and differently scoped watcher backends cannot return active status", async () => {
  for (const report of [{settings:{enabled:true}}, {...status,account_id:other}, new Response("missing",{status:404}),
    new Response("offline",{status:503}), new Response(null,{status:302,headers:{Location:"https://unrelated.example.test"}})]) {
    const h = fixture({report});
    await assert.rejects(h.request(), e => e.status >= 500);
    assert.equal(h.calls.filter(c => c.url.hostname === "compute.example.test").length, 1);
  }
});

test("watch research needs both capability checks and an explicit bounded Explain request", async () => {
  const enabled = {...env, STOCK_COMP_ALPACA_SECONDARY_USER_ID:owner, STOCK_COMP_NEWS_OPENAI_ENABLED:"true"};
  const h = fixture();
  assert.equal((await h.request(null, {env:enabled})).research_enabled, true);
  assert.ok(h.calls.every(({url}) => !url.pathname.includes("qualitative")));
  const disabled = fixture({report:{...status, research_enabled:false}});
  assert.equal((await disabled.request(null, {env:enabled})).research_enabled, false);

  const forwards = [];
  const api = createApi({now:() => Date.parse("2026-12-04T12:00:00Z"), fetcher:async (address, options) => {
    if (address.endsWith("/auth/v1/user")) return Response.json(user);
    forwards.push({address, options});
    return Response.json({status:"ok", cached:true});
  }});
  const votes = {as_of:"2026-12-03", BUY:0, SELL:1, WAIT:2, AVOID:1};
  function explain(body, config) {
    return api(new Request("https://site.example.test/api/v1/research/headlines/BRK-B", {
      method:"POST", headers:{Authorization:"Bearer fixture", "Content-Type":"application/json",
        "X-Portfolio-Id":account, Cookie:"site-only"}, body:JSON.stringify(body),
    }), config);
  }
  const body = {action:"explain", votes};
  for (const [config, reason] of [[env, "access_denied"], [{...enabled, STOCK_COMP_NEWS_OPENAI_ENABLED:"false"}, "ai_disabled"]]) {
    assert.equal((await explain(body, config)).reason, reason);
  }
  for (const invalid of [{...body, account_id:account}, {...body, votes:{...votes, BUY:21}},
      {...body, votes:{...votes, as_of:"2026-02-31"}}]) {
    await assert.rejects(explain(invalid, enabled), e => e.status === 422);
  }
  assert.equal(forwards.length, 0);
  assert.deepEqual(await explain(body, enabled), {status:"ok", cached:true});
  assert.equal(forwards.length, 1);
  const [{address, options}] = forwards;
  assert.equal(address, "https://compute.example.test/v1/research/qualitative/BRK-B");
  assert.equal(options.method, "POST");
  assert.deepEqual(options.headers, {Authorization:"Bearer fixture", "Content-Type":"application/json"});
  assert.deepEqual(JSON.parse(options.body), body);
});
