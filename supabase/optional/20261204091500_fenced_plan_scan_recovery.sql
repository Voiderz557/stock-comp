-- Optional, after the multiple-portfolios migration. Only plan-job RPCs use this schema.
begin;
create schema plan_scan_private;
revoke all on schema plan_scan_private from public, anon, authenticated, service_role;

create table plan_scan_private.jobs (
  id uuid primary key default gen_random_uuid(),
  owner_id uuid not null,
  account_id uuid not null,
  version bigint not null check (version > 0),
  settings jsonb not null,
  base_plan uuid,
  request_ids uuid[] not null check (cardinality(request_ids) between 1 and 16),
  attempt integer not null default 1 check (attempt between 1 and 2),
  worker_token uuid,
  lease_until timestamptz,
  started timestamptz not null default clock_timestamp(),
  finished timestamptz,
  status text not null default 'RUNNING' check (status in ('RUNNING','FAILED','SUCCEEDED')),
  stage text not null default 'Starting market scan',
  detail text not null default '',
  error text,
  plan_id uuid,
  foreign key (account_id, owner_id) references public.competition_accounts(id, user_id) on delete cascade
);
create unique index plan_scan_single_worker on plan_scan_private.jobs ((true)) where worker_token is not null;
revoke all on plan_scan_private.jobs from public, anon, authenticated, service_role;
alter table plan_scan_private.jobs enable row level security;

create function plan_scan_private.progress(j plan_scan_private.jobs)
returns jsonb language sql stable set search_path = '' as $$
  with state as (select j.status = 'RUNNING' and j.lease_until <= statement_timestamp() as interrupted)
  select jsonb_build_object('id', j.id, 'status', case when interrupted then 'FAILED' else j.status end,
    'stage', case when interrupted then 'Scan interrupted' else j.stage end,
    'detail', case when interrupted then '' else j.detail end,
    'error', case when interrupted then 'Scan interrupted. Refresh saved plans and retry the scan.' else j.error end,
    'elapsed_seconds', round(greatest(0, extract(epoch from
      (coalesce(j.finished, least(j.lease_until, statement_timestamp()), statement_timestamp()) - j.started))), 1))
  from state
$$;

create function public.plan_scan_lookup(p_owner uuid, p_job uuid)
returns jsonb language sql stable security definer set search_path = '' as $$
  select jsonb_build_object('progress', plan_scan_private.progress(j), 'account_id', j.account_id,
                            'version', j.version, 'plan_id', j.plan_id)
  from plan_scan_private.jobs j where j.id = p_job and j.owner_id = p_owner
    and greatest(j.finished, j.lease_until) > statement_timestamp() - interval '15 minutes'
$$;

create function public.plan_scan_owner_active(p_owner uuid)
returns boolean language sql stable security definer set search_path = '' as $$
  select exists(select from plan_scan_private.jobs where owner_id = p_owner and lease_until > statement_timestamp())
$$;

create function public.plan_scan_claim(p_owner uuid, p_request uuid, p_account uuid, p_version bigint,
                                      p_settings jsonb, p_base_plan uuid, p_token uuid, p_can_run boolean)
returns jsonb language plpgsql security definer set search_path = '' set lock_timeout = '3s' as $$
declare
  j plan_scan_private.jobs;
  occupied plan_scan_private.jobs;
  stamp timestamptz;
  account_version bigint;
  latest uuid;
begin
  if p_owner is null or p_request is null or p_account is null or p_token is null or p_version is null
     or jsonb_typeof(p_settings) is distinct from 'array' or jsonb_array_length(p_settings) <> 4
     or octet_length(p_settings::text) > 500 then
    raise exception 'Invalid scan admission arguments.';
  end if;
  -- The system has one compute slot. Serialize its admission, renewal and final fenced write.
  perform pg_advisory_xact_lock(160412, 90401);
  stamp := clock_timestamp();
  delete from plan_scan_private.jobs where greatest(finished, lease_until) <= stamp - interval '15 minutes';
  select * into j from plan_scan_private.jobs where owner_id = p_owner and p_request = any(request_ids);
  if j.id is not null then
    if (j.account_id, j.version, j.settings) is distinct from (p_account, p_version, p_settings) then
      return '{"error":"conflict"}';
    end if;
    if j.status <> 'RUNNING' or j.lease_until > stamp or j.attempt >= 2
       or j.started + interval '10 minutes' <= stamp then
      return jsonb_build_object('progress', plan_scan_private.progress(j), 'claimed', false);
    end if;
  end if;
  select * into occupied from plan_scan_private.jobs where lease_until > stamp;
  if occupied.id is not null then
    if j.id is null and occupied.status = 'RUNNING' and occupied.owner_id = p_owner
       and (occupied.account_id, occupied.version, occupied.settings, occupied.base_plan)
           is not distinct from (p_account, p_version, p_settings, p_base_plan) then
      if cardinality(occupied.request_ids) >= 16 then return '{"error":"quota"}'; end if;
      update plan_scan_private.jobs set request_ids = array_append(request_ids, p_request) where id = occupied.id;
      return jsonb_build_object('progress', plan_scan_private.progress(occupied), 'claimed', false);
    end if;
    return '{"error":"busy"}';
  end if;
  if p_can_run is not true then return '{"error":"busy"}'; end if;

  select portfolio_version into account_version from public.competition_accounts
    where id = p_account and user_id = p_owner for update;
  if not found then return '{"error":"missing"}'; end if;
  select id into latest from public.plans where account_id = p_account and user_id = p_owner
    order by generated_at desc, created_at desc limit 1;
  if account_version <> p_version or latest is distinct from p_base_plan
     or (j.id is not null and j.base_plan is distinct from latest) then return '{"error":"stale"}'; end if;
  stamp := clock_timestamp();
  -- Leave abandoned jobs discoverable by request ID but retire the expired fencing token.
  update plan_scan_private.jobs set worker_token = null where worker_token is not null and lease_until <= stamp;
  if j.id is null then
    if (select count(*) from plan_scan_private.jobs) >= 50
       or (select count(*) from plan_scan_private.jobs where owner_id = p_owner) >= 10 then
      return '{"error":"quota"}';
    end if;
    -- A fresh scan supersedes prior abandoned attempts for this portfolio, even at the same version.
    update plan_scan_private.jobs set status = 'FAILED', stage = 'Scan superseded', detail = '',
      error = 'A newer scan was started for this portfolio.', finished = stamp, worker_token = null, lease_until = null
      where account_id = p_account and status = 'RUNNING';
    insert into plan_scan_private.jobs(owner_id, account_id, version, settings, base_plan, request_ids, worker_token, lease_until)
      values(p_owner, p_account, p_version, p_settings, p_base_plan, array[p_request], p_token, stamp + interval '60 seconds')
      returning * into j;
  else
    update plan_scan_private.jobs set attempt = attempt + 1, stage = 'Restarting interrupted scan', detail = '',
      worker_token = p_token, lease_until = stamp + interval '60 seconds' where id = j.id returning * into j;
  end if;
  return jsonb_build_object('progress', plan_scan_private.progress(j), 'claimed', true,
    'remaining_seconds', greatest(0, extract(epoch from j.started + interval '10 minutes' - clock_timestamp())));
end;
$$;

create function public.plan_scan_update(p_owner uuid, p_job uuid, p_token uuid, p_op text,
    p_stage text default '', p_detail text default '', p_payload jsonb default null)
returns text language plpgsql security definer set search_path = '' set lock_timeout = '3s' as $$
declare
  j plan_scan_private.jobs;
  latest uuid;
  saved uuid;
  account_version bigint;
  stamp timestamptz;
begin
  perform pg_advisory_xact_lock(160412, 90401);
  select * into j from plan_scan_private.jobs
    where id = p_job and owner_id = p_owner and worker_token = p_token for update;
  stamp := clock_timestamp();
  if not found or j.lease_until <= stamp then return 'lost'; end if;
  if p_op = 'fail' then
    update plan_scan_private.jobs set status = 'FAILED', stage = left(p_stage,120), detail = '',
      error = left(p_detail,300), finished = coalesce(finished, stamp), worker_token = null, lease_until = null where id = j.id;
  elsif p_op in ('pulse','drain') then
    if p_op = 'drain' or j.finished is not null or j.started + interval '10 minutes' <= stamp then
      update plan_scan_private.jobs set status = 'FAILED', stage = 'Scan time limit reached', detail = '',
        error = 'The scan exceeded its safety limit. No new plan was saved.', finished = coalesce(finished, stamp),
        lease_until = stamp + interval '60 seconds' where id = j.id;
    else
      update plan_scan_private.jobs set stage = left(p_stage,120), detail = left(p_detail,300),
        lease_until = stamp + interval '60 seconds' where id = j.id;
    end if;
  elsif p_op = 'commit' then
    -- The normal writer takes this same account lock. Check the starting plan as well as the portfolio version.
    select portfolio_version into account_version from public.competition_accounts
      where id = j.account_id and user_id = p_owner for update;
    select id into latest from public.plans where account_id = j.account_id and user_id = p_owner
      order by generated_at desc, created_at desc limit 1;
    stamp := clock_timestamp();
    if j.status <> 'RUNNING' or least(j.lease_until, j.started + interval '10 minutes') <= stamp
       or latest is distinct from j.base_plan or account_version is distinct from j.version
       or (p_payload->>'expected_portfolio_version')::bigint is distinct from j.version
       or p_payload #>> '{portfolio_snapshot,account_id}' is distinct from j.account_id::text then return 'stale'; end if;
    saved := public.save_generated_trading_plan(p_owner, j.version, p_payload->>'strategy_name',
      (p_payload->>'market_as_of')::timestamptz, p_payload->>'summary', p_payload->'portfolio_snapshot',
      p_payload->'regime', p_payload->'warnings', p_payload->'recommendations');
    update plan_scan_private.jobs set status = 'SUCCEEDED', stage = 'Plan saved',
      detail = 'Reloading the saved account under your current session.', plan_id = saved,
      finished = clock_timestamp(), worker_token = null, lease_until = null where id = j.id;
  else
    raise exception 'Unknown scan operation.';
  end if;
  return 'ok';
end;
$$;

revoke all on function public.plan_scan_lookup(uuid,uuid), public.plan_scan_owner_active(uuid),
  public.plan_scan_claim(uuid,uuid,uuid,bigint,jsonb,uuid,uuid,boolean),
  public.plan_scan_update(uuid,uuid,uuid,text,text,text,jsonb) from public, anon, authenticated;
grant execute on function public.plan_scan_lookup(uuid,uuid), public.plan_scan_owner_active(uuid),
  public.plan_scan_claim(uuid,uuid,uuid,bigint,jsonb,uuid,uuid,boolean),
  public.plan_scan_update(uuid,uuid,uuid,text,text,text,jsonb) to service_role;
commit;
