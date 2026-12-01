begin;

create schema if not exists private;

-- Serialization only. Budget configuration comes from the trusted backend.
create table private.hybrid_research_guard (
  singleton boolean primary key check (singleton),
  revision bigint not null default 0
);
insert into private.hybrid_research_guard(singleton) values (true);

-- Standard text tokens at the default service tier, in billionths of a
-- dollar per token. Snapshot the tariff at reservation time for settlement.
create table private.hybrid_research_tariffs (
  model text primary key,
  input_nanos integer not null check (input_nanos > 0),
  output_nanos integer not null check (output_nanos > 0)
);
insert into private.hybrid_research_tariffs values ('gpt-4.1-mini',400,1600), ('gpt-4.1',2000,8000);

create table private.hybrid_research_attempts (
  id uuid primary key,
  cache_key text not null,
  started_at timestamptz not null,
  model text not null,
  input_bound integer not null,
  output_bound integer not null,
  daily_limit bigint not null,
  monthly_limit bigint not null,
  rpm_limit integer not null,
  input_nanos integer not null,
  output_nanos integer not null,
  -- Always includes the full hold until definitive usage or rejection.
  charged_nanos bigint not null check (charged_nanos >= 0),
  state text not null check (state in ('reserved','metered','ambiguous','rejected')),
  input_tokens bigint,
  output_tokens bigint,
  cached jsonb
);
create unique index hybrid_research_pending_key on private.hybrid_research_attempts(cache_key) where state='reserved';
create index hybrid_research_cache_key on private.hybrid_research_attempts(cache_key) where cached is not null;
create index hybrid_research_started on private.hybrid_research_attempts(started_at);

alter table private.hybrid_research_guard enable row level security;
alter table private.hybrid_research_tariffs enable row level security;
alter table private.hybrid_research_attempts enable row level security;
revoke all on private.hybrid_research_guard, private.hybrid_research_tariffs, private.hybrid_research_attempts
  from public, anon, authenticated, service_role;

create function public.hybrid_research_reserve(
  p_id uuid, p_key text, p_model text, p_input_bound integer, p_output_bound integer,
  p_input_nanos integer, p_output_nanos integer, p_daily_nanos bigint, p_monthly_nanos bigint, p_rpm integer
) returns jsonb language plpgsql security definer set search_path = '' set timezone = 'UTC0' as $$
declare
  tariff private.hybrid_research_tariffs%rowtype;
  prior private.hybrid_research_attempts%rowtype;
  stamp timestamptz;
  projection bigint;
  daily numeric;
  monthly numeric;
  rpm_used bigint;
  day_cap bigint;
  month_cap bigint;
  minute_cap integer;
  cached_result jsonb;
begin
  if p_id is null or p_key is null or p_key !~ '^[0-9a-f]{64}$'
     or p_input_bound is null or p_input_bound not between 2048 and 30048
     or p_output_bound is distinct from 1800 or p_daily_nanos is null or p_daily_nanos <= 0
     or p_monthly_nanos is null or p_monthly_nanos <= 0 or p_rpm is null or p_rpm not between 1 and 60 then
    raise exception 'Invalid research reservation';
  end if;
  -- A real write also prevents stale-snapshot admission under repeatable read.
  update private.hybrid_research_guard set revision=revision+1 where singleton;
  if not found then raise exception 'Research ledger unavailable'; end if;
  stamp := clock_timestamp();
  select * into tariff from private.hybrid_research_tariffs where model=p_model;
  if not found or tariff.input_nanos is distinct from p_input_nanos or tariff.output_nanos is distinct from p_output_nanos then
    return jsonb_build_object('blocked','unapproved_model_price');
  end if;
  select * into prior from private.hybrid_research_attempts where id=p_id;
  if found then
    if prior.state='reserved' and prior.started_at > stamp - interval '5 minutes'
       and (prior.cache_key,prior.model,prior.input_bound,prior.output_bound,prior.input_nanos,prior.output_nanos,
            prior.daily_limit,prior.monthly_limit,prior.rpm_limit)
         = (p_key,p_model,p_input_bound,p_output_bound,p_input_nanos,p_output_nanos,p_daily_nanos,p_monthly_nanos,p_rpm) then
      return jsonb_build_object('reservation',p_id);
    end if;
    raise exception 'Conflicting research reservation replay';
  end if;
  select cached into cached_result from private.hybrid_research_attempts where cache_key=p_key and cached is not null limit 1;
  if found then return jsonb_build_object('cached',cached_result); end if;

  -- A crashed worker may have dispatched. Retire its deduplication lock only;
  -- its full charge persists in the original UTC spend window.
  update private.hybrid_research_attempts set state='ambiguous'
    where cache_key=p_key and state='reserved' and started_at <= stamp - interval '5 minutes';
  if exists (select from private.hybrid_research_attempts where cache_key=p_key and state='reserved') then
    return jsonb_build_object('blocked','request_in_flight');
  end if;
  projection := p_input_bound::bigint * tariff.input_nanos + p_output_bound::bigint * tariff.output_nanos;
  -- An instance with a looser configuration cannot raise another instance's
  -- admitted ceiling during the same UTC day/month or rolling minute.
  select coalesce(sum(charged_nanos) filter (where started_at >= date_trunc('day',stamp)),0),
         coalesce(sum(charged_nanos),0),
         least(p_daily_nanos,min(daily_limit) filter (where started_at >= date_trunc('day',stamp))),
         least(p_monthly_nanos,min(monthly_limit)) into daily, monthly, day_cap, month_cap
    from private.hybrid_research_attempts where started_at >= date_trunc('month',stamp);
  select count(*),least(p_rpm,min(rpm_limit)) into rpm_used,minute_cap
    from private.hybrid_research_attempts where started_at > stamp - interval '1 minute';
  if daily + projection > day_cap then
    return jsonb_build_object('blocked','daily_budget_exhausted');
  elsif monthly + projection > month_cap then
    return jsonb_build_object('blocked','monthly_budget_exhausted');
  elsif rpm_used >= minute_cap then
    return jsonb_build_object('blocked','rate_limit_exhausted');
  end if;
  insert into private.hybrid_research_attempts
    (id,cache_key,started_at,model,input_bound,output_bound,input_nanos,output_nanos,charged_nanos,state,
     daily_limit,monthly_limit,rpm_limit)
    values (p_id,p_key,stamp,p_model,p_input_bound,p_output_bound,tariff.input_nanos,tariff.output_nanos,projection,'reserved',
            p_daily_nanos,p_monthly_nanos,p_rpm);
  return jsonb_build_object('reservation',p_id);
end;
$$;

create function public.hybrid_research_settle(
  p_id uuid, p_state text, p_input_tokens bigint, p_output_tokens bigint, p_cached jsonb
) returns boolean language plpgsql security definer set search_path = '' as $$
declare
  attempt private.hybrid_research_attempts%rowtype;
  charge bigint;
begin
  if p_state is null or p_state not in ('metered','ambiguous','rejected')
     or (p_state='metered' and (p_input_tokens is null or p_output_tokens is null or p_input_tokens < 0 or p_output_tokens < 0))
     or (p_state<>'metered' and (p_input_tokens is not null or p_output_tokens is not null))
     or (p_cached is not null and (p_state='rejected' or jsonb_typeof(p_cached)<>'object'
       or not (p_cached ?& array['raw','generated_at']) or length(p_cached::text)>128000)) then
    raise exception 'Invalid research settlement';
  end if;
  perform 1 from private.hybrid_research_guard where singleton for update;
  select * into strict attempt from private.hybrid_research_attempts where id=p_id for update;
  if attempt.state <> 'reserved' then
    if (attempt.state, attempt.input_tokens, attempt.output_tokens, attempt.cached)
       is not distinct from (p_state, p_input_tokens, p_output_tokens, p_cached) then return true; end if;
    raise exception 'Conflicting research settlement replay';
  end if;
  charge := case p_state when 'rejected' then 0 when 'metered' then
    p_input_tokens*attempt.input_nanos + p_output_tokens*attempt.output_nanos else attempt.charged_nanos end;
  update private.hybrid_research_attempts set state=p_state, charged_nanos=charge,
    input_tokens=p_input_tokens, output_tokens=p_output_tokens, cached=p_cached where id=p_id;
  return true;
end;
$$;

create function public.hybrid_research_usage() returns jsonb language sql stable security definer
set search_path = '' set timezone = 'UTC0' as $$
  select jsonb_build_object(
    'daily_usd', coalesce(sum(charged_nanos) filter (where started_at >= date_trunc('day',now())),0)/1000000000,
    'monthly_usd', coalesce(sum(charged_nanos) filter (where started_at >= date_trunc('month',now())),0)/1000000000,
    'requests_last_minute',count(*) filter (where started_at > now()-interval '1 minute'),
    'in_flight', count(*) filter (where state='reserved'),
    'input_tokens',coalesce(sum(input_tokens) filter (where started_at >= date_trunc('month',now())),0),
    'output_tokens',coalesce(sum(output_tokens) filter (where started_at >= date_trunc('month',now())),0))
  from private.hybrid_research_attempts;
$$;

revoke all on function public.hybrid_research_reserve(uuid,text,text,integer,integer,integer,integer,bigint,bigint,integer),
  public.hybrid_research_settle(uuid,text,bigint,bigint,jsonb), public.hybrid_research_usage()
  from public, anon, authenticated, service_role;
grant execute on function public.hybrid_research_reserve(uuid,text,text,integer,integer,integer,integer,bigint,bigint,integer),
  public.hybrid_research_settle(uuid,text,bigint,bigint,jsonb), public.hybrid_research_usage() to service_role;
commit;
