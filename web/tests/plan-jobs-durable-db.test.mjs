import assert from "node:assert/strict";
import {randomUUID} from "node:crypto";
import {readFileSync, readdirSync} from "node:fs";
import test from "node:test";
import {PGlite} from "@electric-sql/pglite";

const owner = randomUUID(), other = randomUUID();
const migration = new URL("../../supabase/optional/20261204091500_fenced_plan_scan_recovery.sql", import.meta.url);
async function setup(t) {
  const db = new PGlite(); // In-memory only; neither credentials nor a database URL are consulted.
  t.after(() => db.close());
  const scalar = async (sql, args = []) => (await db.query("select " + sql + " as result", args)).rows[0].result;
  await db.exec(`create role anon; create role authenticated; create role service_role;
    create schema auth; create table auth.users(id uuid primary key, raw_user_meta_data jsonb default '{}');
    create function auth.uid() returns uuid language sql stable as $$
      select nullif(current_setting('request.jwt.claim.sub',true),'')::uuid $$;
    grant usage on schema auth to authenticated;
    insert into auth.users(id) values ('${owner}'), ('${other}');`);
  const dir = new URL("../../supabase/migrations/", import.meta.url);
  for (const name of readdirSync(dir).filter(n => n.endsWith(".sql") && n <= "20261103160000_multiple_portfolios.sql").sort()) {
    await db.exec(readFileSync(new URL(name, dir), "utf8").replace("create extension if not exists pgcrypto;", ""));
  }
  await db.exec(readFileSync(migration, "utf8"));
  const account = randomUUID(), second = randomUUID(), foreign = randomUUID();
  for (const [id, who] of [[account, owner], [second, owner], [foreign, other]]) {
    await db.query("insert into public.competition_accounts(id,user_id,cash,starting_capital,snapshot_as_of) values($1,$2,100,100,now())", [id, who]);
  }
  await db.exec("set role service_role");
  const inputs = {owner, account, version: 1, settings: ["Momentum V2", 100, 5, "BROAD"], base: null, canRun: true};
  const claim = (params = {}) => {
    const p = {...inputs, request: randomUUID(), token: randomUUID(), ...params};
    return scalar("public.plan_scan_claim($1,$2,$3,$4,$5,$6,$7,$8)",
      [p.owner, p.request, p.account, p.version, JSON.stringify(p.settings), p.base, p.token, p.canRun]);
  };
  const payload = {expected_portfolio_version: 1, strategy_name: "Momentum V2", market_as_of: "2024-01-01T00:00:00Z",
    summary: "Fixture", portfolio_snapshot: {account_id: account}, regime: {}, recommendations: [], warnings: []};
  const update = (id, token, op, body = null, who = owner) => scalar("public.plan_scan_update($1,$2,$3,$4,'Building','Progress',$5)",
    [who, id, token, op, body && JSON.stringify(body)]);
  const lookup = (id, who = owner) => scalar("public.plan_scan_lookup($1,$2)", [who, id]);
  async function admin(sql, args) {
    await db.exec("reset role");
    try { return await db.query(sql, args); } finally { await db.exec("set role service_role"); }
  }
  const expire = id => admin("update plan_scan_private.jobs set lease_until = now() - interval '2 seconds' where id=$1", [id]);
  return {db, account, second, foreign, claim, update, lookup, expire, admin, scalar, payload};
}

test("shared admission binds owner, account, version, settings and retry aliases", async t => {
  const {db, second, foreign, claim, update, lookup, scalar} = await setup(t);
  const token = randomUUID(), request = randomUUID(), alias = randomUUID();
  assert.equal((await claim({owner: other})).error, "missing");
  const first = await claim({request, token}), id = first.progress.id;
  assert.equal(first.claimed, true);
  assert.ok(first.remaining_seconds > 0 && first.remaining_seconds <= 600);
  assert.deepEqual(Object.keys(first.progress).sort(), ["detail","elapsed_seconds","error","id","stage","status"]);
  assert.equal(await lookup(id, other), null);
  assert.equal(await scalar("public.plan_scan_owner_active($1)", [owner]), true);
  assert.equal(await scalar("public.plan_scan_owner_active($1)", [other]), false);
  for (const params of [{account: second}, {version: 2}, {settings: ["Other", 100, 5, "BROAD"]}]) {
    assert.equal((await claim({request, ...params})).error, "conflict");
  }
  assert.equal((await claim({owner: other, account: foreign})).error, "busy");
  assert.equal((await claim({request: alias})).progress.id, id);
  assert.equal((await claim({request: alias})).claimed, false);
  assert.equal(await update(id, randomUUID(), "fail"), "lost");
  assert.equal(await update(id, token, "fail", null, other), "lost");
  assert.equal(await update(id, token, "pulse"), "ok");
  assert.equal((await lookup(id)).progress.stage, "Building");
  assert.equal(await update(id, token, "drain"), "ok");
  assert.equal((await lookup(id)).progress.status, "FAILED");
  assert.equal((await claim()).error, "busy");
  assert.equal(await update(id, token, "fail"), "ok");
  assert.equal((await claim({request: alias})).progress.status, "FAILED");
  for (const role of ["authenticated", "anon"]) {
    await db.exec("reset role; set role " + role);
    await assert.rejects(lookup(id), /permission denied/i);
    await assert.rejects(claim(), /permission denied/i);
    await assert.rejects(update(id, token, "commit"), /permission denied/i);
    await assert.rejects(db.query("select * from plan_scan_private.jobs"), /permission denied/i);
  }
});

test("restart reclaims the same job once, fences a late worker and atomically commits one plan", async t => {
  const {claim, update, lookup, expire, admin, payload} = await setup(t);
  const request = randomUUID(), old = randomUUID(), fresh = randomUUID();
  const {progress: {id}} = await claim({request, token: old});
  await expire(id);
  assert.equal((await lookup(id)).progress.status, "FAILED");
  assert.equal(await update(id, old, "commit", payload), "lost");
  const resumed = await claim({request, token: fresh});
  assert.equal(resumed.claimed, true);
  assert.equal(resumed.progress.id, id);
  for (const op of ["pulse", "drain", "fail", "commit"]) assert.equal(await update(id, old, op, payload), "lost");
  // A failed trusted insert rolls back both history and job completion.
  await assert.rejects(update(id, fresh, "commit", {...payload, recommendations: [{action: "INVALID"}]}));
  assert.equal((await lookup(id)).progress.status, "RUNNING");
  assert.equal((await admin("select count(*)::int as n from public.plans")).rows[0].n, 0);
  assert.equal(await update(id, fresh, "commit", payload), "ok");
  const done = await lookup(id);
  assert.equal(done.progress.status, "SUCCEEDED");
  assert.equal(done.plan_id, (await admin("select id from public.plans")).rows[0].id);
  assert.equal(await update(id, fresh, "commit", payload), "lost");
  assert.equal(await update(id, fresh, "fail"), "lost"); // lost commit response cannot undo success
  assert.equal((await claim({request, base: done.plan_id})).claimed, false);
  assert.equal((await admin("select count(*)::int as n from public.plans")).rows[0].n, 1);
});

test("save rejects a changed version, wrong target, expired deadline and same-version replacement plan", async t => {
  const {claim, update, expire, admin, payload, account, second, scalar} = await setup(t);
  const request = randomUUID(), token = randomUUID(), {progress: {id}} = await claim({request, token});
  assert.equal(await update(id, token, "commit", {...payload, expected_portfolio_version: 2}), "stale");
  assert.equal(await update(id, token, "commit", {...payload, portfolio_snapshot: {account_id: second}}), "stale");
  await admin("update public.competition_accounts set portfolio_version=2 where id=$1", [account]);
  assert.equal(await update(id, token, "commit", payload), "stale");
  await admin("update public.competition_accounts set portfolio_version=1 where id=$1", [account]);
  const newer = await scalar("public.save_generated_trading_plan($1,1,'Baseline',now(),'Independent writer',$2,'{}','[]','[]')",
    [owner, JSON.stringify({account_id: account})]);
  assert.equal(await update(id, token, "commit", payload), "stale");
  await expire(id);
  assert.equal((await claim({request, base: newer})).error, "stale");
  const next = await claim({token, base: newer});
  assert.equal((await claim({request})).progress.stage, "Scan superseded");
  await admin("update plan_scan_private.jobs set started=now()-interval '11 minutes' where id=$1", [next.progress.id]);
  assert.equal(await update(next.progress.id, token, "commit", payload), "stale");
  assert.equal((await admin("select id,status from public.plans")).rows[0].id, newer);
});

test("recovery attempts, aliases, retained jobs and owner throughput are bounded", async t => {
  const {claim, update, expire, lookup, admin} = await setup(t);
  const request = randomUUID(), {progress: {id}} = await claim({request});
  for (let i = 1; i < 16; i++) assert.equal((await claim()).progress.id, id);
  assert.equal((await claim()).error, "quota");
  await expire(id);
  assert.equal((await claim({request})).claimed, true);
  await expire(id);
  assert.equal((await claim({request})).claimed, false);
  for (let i = 1; i < 10; i++) {
    const token = randomUUID(), next = await claim({token});
    assert.equal(await update(next.progress.id, token, "fail"), "ok");
  }
  assert.equal((await claim()).error, "quota");
  assert.equal((await claim({request})).progress.id, id);
  await admin("update plan_scan_private.jobs set finished=now()-interval '16 minutes'");
  assert.equal(await lookup(id), null);
  assert.equal((await claim()).claimed, true);
  assert.equal((await admin("select count(*)::int as n from plan_scan_private.jobs")).rows[0].n, 1);
});

test("global quota spans accounts and portfolio deletion cleans up owned scan records", async t => {
  const {claim, admin, account} = await setup(t);
  // Five different owners have completed ten scans each inside the retention window.
  await admin(`with owners as (
        insert into auth.users(id) select gen_random_uuid() from generate_series(1,5) returning id
      ), accounts as (
        insert into public.competition_accounts(user_id,cash,starting_capital,snapshot_as_of)
        select id,100,100,now() from owners returning user_id,id
      ) insert into plan_scan_private.jobs(owner_id,account_id,version,settings,request_ids,finished,status)
        select user_id,id,1,'["Baseline",100,5,"BROAD"]',array[gen_random_uuid()],now(),'FAILED'
        from accounts cross join generate_series(1,10)`);
  assert.equal((await claim()).error, "quota");
  await admin("update plan_scan_private.jobs set finished=now()-interval '16 minutes' where id=(select id from plan_scan_private.jobs limit 1)");
  const {progress: {id}} = await claim();
  await admin("delete from public.competition_accounts where id=$1", [account]);
  assert.equal((await admin("select count(*)::int as n from plan_scan_private.jobs where id=$1", [id])).rows[0].n, 0);
  assert.equal((await admin("select count(*)::int as n from plan_scan_private.jobs")).rows[0].n, 49);
});
