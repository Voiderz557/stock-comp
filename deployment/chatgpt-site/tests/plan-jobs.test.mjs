import assert from "node:assert/strict";
import test from "node:test";
import { createApi } from "../worker/api.mjs";

const id = "11111111-1111-4111-8111-111111111111";
const env = { STOCK_COMP_SUPABASE_URL: "https://storage.example.com",
  STOCK_COMP_SUPABASE_PUBLISHABLE_KEY: "sb_publishable_test",
  STOCK_COMP_PYTHON_API_URL: "https://compute.example.com" };
function request(path, body, token = "verified-test-session") {
  return new Request(`https://site.example.com/api/v1/${path}`, {
    method: body ? "POST" : "GET", headers: { ...(token ? { Authorization: `Bearer ${token}` } : {}),
      "Content-Type": "application/json", Cookie: "private-site-cookie" },
    ...(body ? { body: JSON.stringify(body) } : {}),
  });
}
test("job start and UUID status routes forward only the caller token", async () => {
  const calls = [];
  const api = createApi({ fetcher: async (url, options) => {
    calls.push({ url, options });
    if (url.endsWith("/auth/v1/user")) return Response.json({ id });
    assert.equal(new Headers(options.headers).get("cookie"), null);
    assert.equal(options.headers.Authorization, "Bearer verified-test-session");
    assert.equal(options.redirect, "manual");
    return Response.json({ id, status: "RUNNING" });
  } });
  const input = { request_id: id, strategy: "Momentum V2" };
  assert.equal((await api(request("plan-jobs", input), env)).id, id);
  assert.equal((await api(request(`plan-jobs/${id}`), env)).id, id);
  assert.equal(calls[1].url, "https://compute.example.com/v1/plan-jobs");
  assert.equal(calls[3].url, `https://compute.example.com/v1/plan-jobs/${id}`);
  assert.deepEqual(JSON.parse(calls[1].options.body), input);
});
test("job routes require authentication and reject arbitrary status destinations", async () => {
  const api = createApi({ fetcher: async url => {
    assert.ok(url.endsWith("/auth/v1/user"));
    return Response.json({ id });
  } });
  await assert.rejects(api(request(`plan-jobs/${id}`, undefined, null), env), e => e.status === 401);
  await assert.rejects(api(request("plan-jobs/not-a-uuid"), env), e => e.status === 404);
});
test("polling and reclaiming an interrupted scan preserve its portfolio and original request", async () => {
  const portfolio = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee";
  const job = "22222222-2222-4222-8222-222222222222";
  const input = { request_id: id, strategy: "Momentum V2", expected_portfolio_version: 3 };
  const engineCalls = [];
  const api = createApi({ fetcher: async (target, options) => {
    if (target.endsWith("/auth/v1/user")) return Response.json({ id });
    assert.deepEqual(options.headers, {
      Authorization: "Bearer verified-test-session", "Content-Type": "application/json", "X-Portfolio-Id": portfolio,
    });
    engineCalls.push([target, options.method, options.body && JSON.parse(options.body)]);
    return Response.json(options.method === "POST" ? {id:job, status:"RUNNING"}
      : {id:job, status:"FAILED", stage:"Scan interrupted"});
  }});
  for (const [path, body] of [["plan-jobs", input], ["plan-jobs/" + job], ["plan-jobs", input]]) {
    const req = request(path, body);
    req.headers.set("X-Portfolio-Id", portfolio.toUpperCase());
    const progress = await api(req, env);
    assert.equal(progress.id, job);
    if (!body) assert.equal(progress.stage, "Scan interrupted");
  }
  const start = [env.STOCK_COMP_PYTHON_API_URL + "/v1/plan-jobs", "POST", input];
  assert.deepEqual(engineCalls, [start, [start[0] + "/" + job, "GET", undefined], start]);
});
test("proxy 524 is an explicit unconfirmed timeout, not generic success", async () => {
  const api = createApi({ fetcher: async url => url.endsWith("/auth/v1/user")
    ? Response.json({ id }) : new Response("provider debug body", { status: 524 }) });
  await assert.rejects(api(request("plan-jobs", { request_id: id }), env),
    e => e.status === 504 && /hosting proxy timed out/.test(e.message) && !e.message.includes("debug"));
});
