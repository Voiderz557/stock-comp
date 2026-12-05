import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import { readdirSync, readFileSync } from "node:fs";
import test from "node:test";
import { PGlite } from "@electric-sql/pglite";
import { pgcrypto } from "@electric-sql/pglite/contrib/pgcrypto";

const migrations = new URL("../../supabase/migrations/", import.meta.url);
const watch = "20261030160000_holding_watch.sql";
const deployedThrough = "20261201130000_hybrid_research_spend.sql";
const scopedWatch = "20261204193000_scoped_holding_watch.sql";

function migrate(db, name) {
  return db.exec(readFileSync(new URL(name, migrations), "utf8"));
}

async function deployedDatabase(t) {
  const db = new PGlite({ extensions: { pgcrypto } });
  t.after(() => db.close());
  await db.exec(`create role anon; create role authenticated; create role service_role bypassrls;
    create schema auth;
    create table auth.users(id uuid primary key, raw_user_meta_data jsonb default '{}',
      email text, email_confirmed_at timestamptz);
    create function auth.uid() returns uuid language sql stable as $$
      select nullif(current_setting('request.jwt.claim.sub', true), '')::uuid $$;
    grant usage on schema auth to authenticated;`);
  // The watch migration predates multiple portfolios but was absent from the deployed schema.
  for (const name of readdirSync(migrations).sort()) {
    if (name.endsWith(".sql") && name <= deployedThrough && name !== watch) await migrate(db, name);
  }
  const owner = randomUUID();
  await db.query("insert into auth.users(id) values ($1)", [owner]);
  await db.query("select set_config('request.jwt.claim.sub', $1, false)", [owner]);
  const { rows: [account] } = await db.query(
    "select public.create_portfolio('Fixture',10000,10000,now(),gen_random_uuid()) as id");
  return { db, owner, accountId: account.id };
}

test("activity upgrades the deployed schema and preserves authenticated legacy paper fills", async t => {
  const { db, owner, accountId } = await deployedDatabase(t);
  const liveWriter = "public.record_live_paper_action(uuid,numeric,bigint,text,text,text,text,text)";
  const legacyWriter = "public.record_recommendation_paper_action(uuid,numeric,bigint,text)";
  const permissions = async () => (await db.query(`select to_regprocedure($1) is null as live_absent,
    has_function_privilege('authenticated', $2, 'EXECUTE') as owner_can_fill,
    has_function_privilege('anon', $2, 'EXECUTE') as anon_can_fill`, [liveWriter, legacyWriter])).rows[0];
  const expected = { live_absent: true, owner_can_fill: true, anon_can_fill: false };
  assert.deepEqual(await permissions(), expected);
  await migrate(db, "20261205100000_activity_history.sql");
  assert.deepEqual(await permissions(), expected);

  const { rows: [plan] } = await db.query(`insert into public.plans
    (user_id,account_id,market_as_of,portfolio_version,strategy_name,status)
    values ($1,$2,current_date,1,'Fixture','CURRENT') returning id`, [owner, accountId]);
  const { rows: [rec] } = await db.query(`insert into public.recommendations
    (user_id,plan_id,ticker,recommended_action,score,signal,reason,factor_details,rank,last_price,price_as_of)
    values ($1,$2,'AAPL','BUY',80,'BUY','Fixture','{"Proposed Quantity":2}',1,100,current_date) returning id`,
    [owner, plan.id]);
  await db.exec("set role authenticated");
  const fill = () => db.query("select public.record_recommendation_paper_action($1,2,1,'fixture-retry') as id", [rec.id]);
  const first = await fill();
  assert.deepEqual((await fill()).rows, first.rows);
  assert.deepEqual((await db.query("select id, price_source from public.paper_actions")).rows,
    [{ id: first.rows[0].id, price_source: "SAVED_DAILY_CLOSE_ESTIMATE" }]);
  assert.deepEqual((await db.query(`select cash::int, snapshot_cause from public.portfolio_snapshots
    where account_id=$1 order by portfolio_version`, [accountId])).rows, [
    { cash: 10000, snapshot_cause: null },
    { cash: 9800, snapshot_cause: "PAPER_FILL" },
  ]);
});

test("scoped watch preserves pending mail on rollback and upgrades an empty queue", async t => {
  const { db, owner, accountId } = await deployedDatabase(t);
  await migrate(db, watch);
  await migrate(db, "20261204183000_advisory_watch_events.sql");
  await db.query("insert into public.holding_watch_settings(user_id,enabled) values ($1,true)", [owner]);
  const { rows: [alert] } = await db.query(`insert into public.holding_watch_alerts
    (user_id,account_id,portfolio_version,ticker,market_date,review,email_status)
    values ($1,$2,1,'AAPL',current_date,'{}','pending') returning id`, [owner, accountId]);
  const statuses = async () => (await db.query("select id, email_status from public.holding_watch_alerts")).rows;
  await assert.rejects(migrate(db, scopedWatch), /requires an empty pending email queue/);
  await db.exec("rollback");
  assert.deepEqual(await statuses(), [{ id: alert.id, email_status: "pending" }]);
  assert.deepEqual((await db.query(`select column_name from information_schema.columns
    where table_schema='public' and table_name='holding_watch_settings' and column_name='account_id'`)).rows, []);

  await db.query("update public.holding_watch_alerts set email_status='cancelled' where id=$1", [alert.id]);
  await migrate(db, scopedWatch);
  assert.deepEqual(await statuses(), [{ id: alert.id, email_status: "cancelled" }]);
  assert.deepEqual((await db.query("select user_id, account_id, enabled from public.holding_watch_settings")).rows,
    [{ user_id: owner, account_id: null, enabled: true }]);
  assert.deepEqual((await db.query("select public.holding_watch_accounts() as accounts")).rows[0].accounts, []);
});
