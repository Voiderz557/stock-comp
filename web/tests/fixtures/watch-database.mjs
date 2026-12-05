// Stdio fixture for the Python scheduler integration test. This database is in memory.
import { readFileSync, readdirSync } from "node:fs";
import { createInterface } from "node:readline";
import { PGlite } from "@electric-sql/pglite";
import { pgcrypto } from "@electric-sql/pglite/contrib/pgcrypto";

const db = new PGlite({extensions: {pgcrypto}});
await db.exec(`create role anon; create role authenticated; create role service_role bypassrls;
  create schema auth;
  create table auth.users(id uuid primary key, raw_user_meta_data jsonb default '{}', email text, email_confirmed_at timestamptz);
  create function auth.uid() returns uuid language sql stable as $$ select current_setting('request.jwt.claim.sub',true)::uuid $$;
  grant usage on schema auth to authenticated;`);
const migrations = new URL("../../../supabase/migrations/", import.meta.url);
for (const file of readdirSync(migrations).filter(f => f.endsWith(".sql")).sort()) {
  await db.exec(readFileSync(new URL(file, migrations), "utf8"));
}
for await (const line of createInterface({input: process.stdin})) {
  const {sql, params} = JSON.parse(line);
  try { console.log(JSON.stringify({rows: (await db.query(sql, params)).rows})); }
  catch (e) { console.log(JSON.stringify({error: e.message})); }
}
await db.close();
