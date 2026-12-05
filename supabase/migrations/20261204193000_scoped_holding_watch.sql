begin;

-- Keep legacy user-wide history exportable. A portfolio enters the scheduler only
-- after an explicit scoped save. A new portfolio has no preference row.
alter table public.holding_watch_settings
  drop constraint holding_watch_settings_pkey,
  add column id uuid not null default gen_random_uuid() primary key,
  add column account_id uuid unique,
  add foreign key (account_id,user_id) references public.competition_accounts(id,user_id) on delete cascade;
create index watch_settings_owner on public.holding_watch_settings(user_id);
-- Hold the queue stable through commit while checking for legacy pending mail.
lock table public.holding_watch_alerts in share mode;
do $$
begin
  if exists (select 1 from public.holding_watch_alerts where email_status = 'pending') then
    raise exception 'Scoped holding watch requires an empty pending email queue.'
      using hint = 'Pause the legacy worker and review pending alerts before retrying the migration.';
  end if;
end $$;

-- An older Python service must not be able to change consent through an unscoped RPC.
revoke execute on function public.configure_holding_watch(uuid,boolean,boolean,text) from service_role;
revoke execute on function public.configure_watch_preferences(uuid,boolean,boolean,text,text[]) from service_role;

create function public.configure_portfolio_watch(p_user_id uuid,p_account_id uuid,p_enabled boolean,p_email_enabled boolean,p_email text,p_muted text[])
returns void language plpgsql security definer set search_path='' as $$
begin
  perform 1 from public.competition_accounts where id=p_account_id and user_id=p_user_id for update;
  if not found then raise exception 'Portfolio unavailable'; end if;
  if p_email_enabled and (not p_enabled or p_email is null or length(p_email)>254 or
    not exists(select 1 from auth.users where id=p_user_id and email=p_email and email_confirmed_at is not null)) then
    raise exception 'Verified email and enabled monitoring are required';
  end if;
  if p_muted is not null and (cardinality(p_muted)>7 or array_position(p_muted,null) is not null or
      not p_muted <@ array['sell_review','price_move','volume_surge','signal_change','data_gap','stale_plan','capacity']) then
    raise exception 'Invalid notification classes';
  end if;
  insert into public.holding_watch_settings as s(user_id,account_id,enabled,email_enabled,email_address,muted_classes)
    values(p_user_id,p_account_id,p_enabled,p_email_enabled,case when p_email_enabled then p_email end,coalesce(p_muted,'{}'))
    on conflict(account_id) do update set enabled=excluded.enabled,email_enabled=excluded.email_enabled,
      email_address=excluded.email_address,muted_classes=coalesce(p_muted,s.muted_classes),updated_at=now();
  if not p_enabled or not p_email_enabled or 'sell_review'=any(p_muted) then
    update public.holding_watch_alerts set email_status='cancelled' where user_id=p_user_id and account_id=p_account_id and email_status='pending';
  end if;
end $$;
revoke all on function public.configure_portfolio_watch(uuid,uuid,boolean,boolean,text,text[]) from public,anon,authenticated;
grant execute on function public.configure_portfolio_watch(uuid,uuid,boolean,boolean,text,text[]) to service_role;

create or replace function public.holding_watch_accounts() returns jsonb language sql security definer set search_path='' as $$
  select coalesce(jsonb_agg(x.payload),'[]') from (
    select jsonb_build_object('user_id',a.user_id,'account_id',a.id,
      'account',jsonb_build_object('portfolio_version',a.portfolio_version,'starting_capital',a.starting_capital,
        'cash',a.cash,'snapshot_as_of',a.snapshot_as_of),
      'positions',coalesce((select jsonb_agg(jsonb_build_object('ticker',p.ticker,'side',p.direction,'quantity',p.quantity))
        from public.positions p where p.account_id=a.id and p.status='OPEN'),'[]'),
      'plan',(select jsonb_build_object('id',p.id,'status',p.status,'portfolio_version',p.portfolio_version,'market_as_of',p.market_as_of)
        from public.plans p where p.account_id=a.id order by p.generated_at desc,p.id desc limit 1),
      'previous_reviews',case when c.checked_at>=s.enabled_since then c.last_report->'reviews' end) payload
    from public.holding_watch_settings s join public.competition_accounts a on a.id=s.account_id and a.user_id=s.user_id
    left join public.holding_watch_checks c on c.account_id=a.id where s.enabled
    order by c.checked_at nulls first,a.id limit 20
  ) x;
$$;

create or replace function public.save_holding_watch_review(p_user_id uuid,p_account_id uuid,p_version bigint,p_report jsonb)
returns boolean language plpgsql security definer set search_path='' as $$
declare s public.holding_watch_settings%rowtype; r jsonb; e jsonb; stamp timestamptz;
  events jsonb := coalesce(p_report->'events','[]'); day date; kind text;
begin
  perform 1 from public.competition_accounts where id=p_account_id and user_id=p_user_id and portfolio_version=p_version for update;
  if not found then return false; end if;
  select * into s from public.holding_watch_settings where account_id=p_account_id and user_id=p_user_id for update;
  stamp := coalesce((p_report->>'checked_at')::timestamptz,clock_timestamp());
  if not coalesce(s.enabled,false) or stamp<s.enabled_since or stamp>clock_timestamp()+interval '1 minute'
      or exists(select 1 from public.holding_watch_checks where account_id=p_account_id and checked_at>stamp)
      then return false; end if;
  if p_report ? 'plan_id' and (p_report->>'plan_id')::uuid is distinct from (select id from public.plans
      where account_id=p_account_id order by generated_at desc,id desc limit 1) then return false; end if;
  if (p_report->>'portfolio_version')::bigint is distinct from p_version or jsonb_typeof(events)<>'array'
      or jsonb_array_length(events)>260 or (not (p_report ? 'error') and
      (jsonb_typeof(p_report->'reviews') is distinct from 'array' or jsonb_array_length(p_report->'reviews')>50))
      then raise exception 'Invalid holding check'; end if;
  if p_report ? 'error' then
    insert into public.holding_watch_checks as c(account_id,user_id,checked_at,last_error,email_available)
      values(p_account_id,p_user_id,stamp,'Scheduled check failed. Current holding evidence is unavailable.',coalesce((p_report->>'email_available')::boolean,false))
      on conflict(account_id) do update set checked_at=excluded.checked_at,last_error=excluded.last_error,email_available=excluded.email_available;
    return true;
  end if;
  for r in select value from jsonb_array_elements(p_report->'reviews') loop
    if r->>'status'='REVIEW_SELL' and not ('sell_review'=any(s.muted_classes)) and exists(select 1 from public.positions
        where account_id=p_account_id and status='OPEN' and direction='LONG' and ticker=r->>'ticker') then
      day := (r->>'market_date')::date;
      if day is null or day>current_date or day<current_date-4 then raise exception 'Invalid price date'; end if;
      -- Keep older-version history intact and recognize pre-migration sell alerts.
      if not exists(select 1 from public.holding_watch_alerts where account_id=p_account_id and ticker=r->>'ticker'
          and event_class='sell_review' and market_date=day) then
        insert into public.holding_watch_alerts(user_id,account_id,portfolio_version,ticker,market_date,review,email_status,event_key,source_as_of,checked_at)
          values(p_user_id,p_account_id,p_version,r->>'ticker',day,r,case when s.email_enabled then 'pending' else 'not_requested' end,
            day::text,(r->>'price_as_of')::timestamptz,stamp) on conflict do nothing;
      end if;
    end if;
  end loop;
  for e in select value from jsonb_array_elements(events) loop
    kind := e->>'event_class';
    if kind is null or kind not in ('price_move','volume_surge','signal_change','data_gap','stale_plan','capacity')
      or coalesce(length(e->>'key'),0) not between 1 and 100 or coalesce(length(e->>'reason'),0) not between 1 and 2000
      then raise exception 'Invalid advisory'; end if;
    if kind=any(s.muted_classes) then continue; end if;
    if kind in ('stale_plan','capacity') then
      if e->>'ticker' is not null then raise exception 'Unexpected portfolio event ticker'; end if;
    elsif not exists(select 1 from public.positions where account_id=p_account_id and status='OPEN' and ticker=e->>'ticker')
      then continue; end if;
    insert into public.holding_watch_alerts(user_id,account_id,portfolio_version,ticker,market_date,review,email_status,event_class,event_key,source_as_of,checked_at)
      values(p_user_id,p_account_id,p_version,e->>'ticker',(e->>'source_as_of')::timestamptz::date,e,'not_requested',kind,e->>'key',
        (e->>'source_as_of')::timestamptz,stamp) on conflict do nothing;
  end loop;
  insert into public.holding_watch_checks as c(account_id,user_id,checked_at,last_scheduled_at,last_report,email_available)
    values(p_account_id,p_user_id,stamp,case when p_report->>'trigger'='schedule' then stamp end,
      p_report-'events',coalesce((p_report->>'email_available')::boolean,false))
    on conflict(account_id) do update set checked_at=excluded.checked_at,last_report=excluded.last_report,last_error=null,
      last_scheduled_at=coalesce(excluded.last_scheduled_at,c.last_scheduled_at),email_available=excluded.email_available;
  return true;
end $$;

create or replace function public.claim_holding_watch_email(p_alert_id uuid)
returns jsonb language plpgsql security definer set search_path='' as $$
declare a public.holding_watch_alerts%rowtype; recipient text;
begin
  -- Take settings before alert row, matching preference writes and review saves.
  perform 1 from public.holding_watch_settings where account_id=(select account_id from public.holding_watch_alerts where id=p_alert_id) for update;
  select * into a from public.holding_watch_alerts where id=p_alert_id and email_status='pending' for update;
  if not found then return null; end if;
  select s.email_address into recipient from public.holding_watch_settings s
    join public.competition_accounts c on c.id=a.account_id and c.user_id=s.user_id
    join public.holding_watch_checks h on h.account_id=c.id
    join auth.users u on u.id=s.user_id and u.email=s.email_address and u.email_confirmed_at is not null
    where s.account_id=a.account_id and s.user_id=a.user_id and s.enabled and s.email_enabled and not ('sell_review'=any(s.muted_classes))
      and a.event_class='sell_review' and c.portfolio_version=a.portfolio_version and a.created_at>=s.enabled_since
      and a.created_at>now()-interval '20 hours' and h.last_error is null and h.checked_at>=s.enabled_since
      and exists(select 1 from jsonb_array_elements(h.last_report->'reviews') r where r->>'ticker'=a.ticker
        and r->>'status'='REVIEW_SELL' and r->>'market_date'=a.market_date::text)
      and exists(select 1 from public.positions p where p.account_id=c.id and p.ticker=a.ticker and p.status='OPEN' and p.direction='LONG');
  if recipient is null then
    update public.holding_watch_alerts set email_status='cancelled' where id=a.id; return null;
  end if;
  update public.holding_watch_alerts set email_status='attempted',email_attempted_at=now() where id=a.id;
  return jsonb_build_object('id',a.id,'email',recipient,'review',a.review);
end $$;
commit;
