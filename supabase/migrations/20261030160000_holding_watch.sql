begin;

-- Alert-only state. These routines never write positions, cash, plans or trades.
create table public.holding_watch_settings (
  user_id uuid primary key references auth.users(id) on delete cascade,
  enabled boolean not null default false,
  email_enabled boolean not null default false,
  email_address text,
  updated_at timestamptz not null default now(),
  last_checked_at timestamptz,
  last_error text,
  last_report jsonb
);
create table public.holding_watch_alerts (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references auth.users(id) on delete cascade,
  account_id uuid not null references public.competition_accounts(id) on delete cascade,
  portfolio_version bigint not null,
  ticker text not null,
  market_date date not null,
  created_at timestamptz not null default now(),
  review jsonb not null,
  email_status text not null check (email_status in ('not_requested','pending','attempted','accepted','failed','unknown','cancelled')),
  email_attempted_at timestamptz,
  unique (user_id, account_id, portfolio_version, ticker, market_date)
);
alter table public.holding_watch_settings enable row level security;
alter table public.holding_watch_alerts enable row level security;
create policy watch_settings_read on public.holding_watch_settings for select to authenticated using (user_id = (select auth.uid()));
create policy watch_alerts_read on public.holding_watch_alerts for select to authenticated using (user_id = (select auth.uid()));
revoke all on public.holding_watch_settings, public.holding_watch_alerts from authenticated;
grant select on public.holding_watch_settings, public.holding_watch_alerts to authenticated;
grant all on public.holding_watch_settings, public.holding_watch_alerts to service_role;
revoke all on public.holding_watch_settings, public.holding_watch_alerts from anon;

create function public.configure_holding_watch(p_user_id uuid, p_enabled boolean, p_email_enabled boolean, p_email text)
returns void language plpgsql security definer set search_path = '' as $$
begin
  if p_email_enabled and (not p_enabled or p_email is null or length(p_email) > 254 or p_email !~ '^[^[:space:]@]+@[^[:space:]@]+\.[^[:space:]@]+$') then
    raise exception 'Verified email and enabled monitoring are required';
  end if;
  insert into public.holding_watch_settings(user_id,enabled,email_enabled,email_address)
    values(p_user_id,p_enabled,p_email_enabled,case when p_email_enabled then p_email else null end)
    on conflict(user_id) do update set enabled=excluded.enabled, email_enabled=excluded.email_enabled,
      email_address=excluded.email_address, updated_at=now();
  if not p_enabled or not p_email_enabled then
    update public.holding_watch_alerts set email_status='cancelled' where user_id=p_user_id and email_status='pending';
  end if;
end $$;

create function public.holding_watch_accounts()
returns jsonb language sql security definer set search_path = '' as $$
  select coalesce(jsonb_agg(x.payload),'[]'::jsonb) from (
    select jsonb_build_object('user_id',a.user_id,'account_id',a.id,
      'account',jsonb_build_object('portfolio_version',a.portfolio_version),
      'positions',coalesce((select jsonb_agg(jsonb_build_object('ticker',p.ticker,'side',p.direction))
        from public.positions p where p.account_id=a.id and p.user_id=a.user_id and p.status='OPEN'),'[]'::jsonb)) payload
    from public.holding_watch_settings s join public.competition_accounts a on a.user_id=s.user_id
    where s.enabled order by s.last_checked_at nulls first, a.id limit 20
  ) x;
$$;

create function public.save_holding_watch_review(p_user_id uuid, p_account_id uuid, p_version bigint, p_report jsonb)
returns boolean language plpgsql security definer set search_path = '' as $$
declare a public.competition_accounts%rowtype; s public.holding_watch_settings%rowtype; r jsonb;
begin
  select * into a from public.competition_accounts where id=p_account_id and user_id=p_user_id for update;
  if a.id is null or a.portfolio_version <> p_version then return false; end if;
  select * into s from public.holding_watch_settings where user_id=p_user_id for update;
  if not coalesce(s.enabled,false) then return false; end if;
  if jsonb_typeof(p_report->'reviews') is distinct from 'array'
    or (p_report->>'portfolio_version')::bigint is distinct from p_version then raise exception 'Invalid review'; end if;
  if jsonb_array_length(p_report->'reviews') > 50 then raise exception 'Invalid review'; end if;
  for r in select value from jsonb_array_elements(p_report->'reviews') loop
    if r->>'status' = 'REVIEW_SELL' and exists(select 1 from public.positions p where p.account_id=a.id and p.user_id=p_user_id
        and p.status='OPEN' and p.direction='LONG' and p.ticker=r->>'ticker') then
      if (r->>'market_date')::date > current_date or (r->>'market_date')::date < current_date - 4 then raise exception 'Invalid price date'; end if;
      insert into public.holding_watch_alerts(user_id,account_id,portfolio_version,ticker,market_date,review,email_status)
        values(p_user_id,a.id,p_version,r->>'ticker',(r->>'market_date')::date,r,
          case when s.email_enabled then 'pending' else 'not_requested' end)
        on conflict(user_id,account_id,portfolio_version,ticker,market_date) do nothing;
    end if;
  end loop;
  update public.holding_watch_settings set last_checked_at=now(),last_error=null,last_report=p_report where user_id=p_user_id;
  return true;
end $$;

-- Atomic claim: never automatically retry an uncertain send. The provider key
-- is a second safeguard; accepted means queued by provider, not inbox delivery.
create function public.claim_holding_watch_email(p_alert_id uuid)
returns jsonb language plpgsql security definer set search_path = '' as $$
declare a public.holding_watch_alerts%rowtype; recipient text;
begin
  select * into a from public.holding_watch_alerts where id=p_alert_id and email_status='pending' for update;
  if a.id is null then return null; end if;
  select s.email_address into recipient from public.holding_watch_settings s
    join public.competition_accounts c on c.id=a.account_id and c.user_id=s.user_id
    join auth.users u on u.id=s.user_id and u.email=s.email_address and u.email_confirmed_at is not null
    where s.user_id=a.user_id and s.enabled and s.email_enabled and c.portfolio_version=a.portfolio_version
    and a.created_at > now()-interval '20 hours'
    and s.last_error is null
    and exists(select 1 from jsonb_array_elements(s.last_report->'reviews') r
      where r->>'ticker'=a.ticker and r->>'status'='REVIEW_SELL' and r->>'market_date'=a.market_date::text)
    and exists(select 1 from public.positions p where p.account_id=c.id and p.user_id=c.user_id and p.ticker=a.ticker and p.status='OPEN' and p.direction='LONG');
  if recipient is null then
    update public.holding_watch_alerts set email_status='cancelled' where id=a.id; return null;
  end if;
  update public.holding_watch_alerts set email_status='attempted',email_attempted_at=now() where id=a.id;
  return jsonb_build_object('id',a.id,'email',recipient,'review',a.review);
end $$;

revoke all on function public.configure_holding_watch(uuid,boolean,boolean,text) from public,anon,authenticated;
revoke all on function public.holding_watch_accounts() from public,anon,authenticated;
revoke all on function public.save_holding_watch_review(uuid,uuid,bigint,jsonb) from public,anon,authenticated;
revoke all on function public.claim_holding_watch_email(uuid) from public,anon,authenticated;
grant execute on function public.configure_holding_watch(uuid,boolean,boolean,text) to service_role;
grant execute on function public.holding_watch_accounts() to service_role;
grant execute on function public.save_holding_watch_review(uuid,uuid,bigint,jsonb) to service_role;
grant execute on function public.claim_holding_watch_email(uuid) to service_role;
commit;
