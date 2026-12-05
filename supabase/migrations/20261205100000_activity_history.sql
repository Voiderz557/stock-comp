begin;

-- Nullable on upgrade. Both the authenticated export and portfolio activity reader
-- already select these owner-protected rows. No historical cause or time is inferred.
alter table public.plans add column invalidated_at timestamptz;
alter table public.portfolio_snapshots
  add column snapshot_cause text check (snapshot_cause in (
    'PORTFOLIO_CREATED', 'SNAPSHOT_REPLACED', 'EDITOR_SAVE', 'CSV_IMPORT', 'PORTFOLIO_RESET', 'PAPER_FILL'
  )),
  add column replacement_backup boolean;
alter table public.portfolio_snapshots alter column created_at set default clock_timestamp();

-- The fixed function-local setting is restored on return (also on errors).
-- These single-purpose writers supply their cause for the duration of their call.
-- Authenticated callers have no direct snapshot INSERT privilege.
alter table public.portfolio_snapshots alter column snapshot_cause
  set default nullif(current_setting('stock_comp.snapshot_cause', true), '');
alter function public.create_portfolio(text,numeric,numeric,timestamptz,uuid)
  set stock_comp.snapshot_cause = 'PORTFOLIO_CREATED';
-- Some hosts use only the legacy paper-fill writer.
do $$
begin
  if pg_catalog.to_regprocedure('public.record_live_paper_action(uuid,numeric,bigint,text,text,text,text,text)') is not null then
    alter function public.record_live_paper_action(uuid,numeric,bigint,text,text,text,text,text)
      set stock_comp.snapshot_cause = 'PAPER_FILL';
  end if;
end $$;
alter function public.record_recommendation_paper_action(uuid,numeric,bigint,text)
  set stock_comp.snapshot_cause = 'PAPER_FILL';

-- Capture the actual row transition after acquiring the writer's lock. Transaction
-- start, market date and quote time can all precede this event.
create function private.stamp_plan_invalidation() returns trigger
language plpgsql security invoker set search_path = '' as $$
begin
  new.invalidated_at := clock_timestamp();
  new.stale_at := new.invalidated_at;
  return new;
end;
$$;
revoke all on function private.stamp_plan_invalidation() from public, anon, authenticated, service_role;
create trigger stamp_plan_invalidation before update of status on public.plans
  for each row when (old.status = 'CURRENT' and new.status <> 'CURRENT')
  execute function private.stamp_plan_invalidation();

create or replace function public.update_competition_account_snapshot(
  p_name text,
  p_starting_capital numeric,
  p_cash numeric,
  p_snapshot_as_of timestamptz,
  p_positions jsonb,
  p_expected_portfolio_version bigint,
  p_snapshot_cause text
)
returns uuid
language plpgsql
security definer
set search_path = ''
as $$
declare
  selected_account public.competition_accounts%rowtype;
  prior_snapshot public.portfolio_snapshots%rowtype;
  prior_positions jsonb;
  item jsonb;
  normalized_ticker text;
  normalized_direction text;
  position_count integer;
begin
  if p_snapshot_cause is null or p_snapshot_cause not in ('SNAPSHOT_REPLACED', 'EDITOR_SAVE', 'CSV_IMPORT', 'PORTFOLIO_RESET') then
    raise exception 'Invalid snapshot cause.';
  end if;
  if p_snapshot_cause = 'PORTFOLIO_RESET' and (p_positions is distinct from '[]'::jsonb or p_cash is distinct from p_starting_capital) then
    raise exception 'A reset requires cash equal to starting capital and no positions.';
  end if;
  select * into selected_account
  from public.competition_accounts
  where user_id = (select auth.uid()) and id = public.selected_portfolio_id()
  for update;

  if selected_account.id is null then
    raise exception 'No competition account exists.';
  end if;
  if p_expected_portfolio_version is null or p_expected_portfolio_version <> selected_account.portfolio_version then
    raise exception using
      errcode = '40001',
      message = 'Portfolio changed since this form was loaded. Refresh and review the latest account before saving.';
  end if;
  if nullif(btrim(p_name), '') is null or char_length(btrim(p_name)) > 120 then
    raise exception 'Account name must contain 1 to 120 characters.';
  end if;
  if p_starting_capital < 0 or p_cash < 0 then
    raise exception 'Capital and cash cannot be negative.';
  end if;
  if p_snapshot_as_of is null then
    raise exception 'Snapshot date is required.';
  end if;
  if jsonb_typeof(p_positions) <> 'array' then
    raise exception 'Positions must be a JSON array.';
  end if;
  if jsonb_array_length(p_positions) > 200 then
    raise exception 'A snapshot may contain at most 200 positions.';
  end if;

  for item in select value from jsonb_array_elements(p_positions)
  loop
    normalized_ticker := upper(btrim(item ->> 'ticker'));
    normalized_direction := upper(btrim(item ->> 'side'));
    if normalized_ticker !~ '^[A-Z0-9.\-]{1,16}$' then
      raise exception 'Each ticker must contain 1 to 16 valid symbol characters.';
    end if;
    if normalized_direction not in ('LONG', 'SHORT') then
      raise exception 'Each position side must be LONG or SHORT.';
    end if;
    if coalesce((item ->> 'quantity')::numeric, 0) <= 0 then
      raise exception 'Each position quantity must be greater than zero.';
    end if;
    if nullif(item ->> 'average_price', '') is null and nullif(item ->> 'exact_cost_basis', '') is null then
      raise exception 'Each position needs an average price or exact cost basis.';
    end if;
    if coalesce(nullif(item ->> 'average_price', '')::numeric, 0) < 0
       or coalesce(nullif(item ->> 'exact_cost_basis', '')::numeric, 0) < 0 then
      raise exception 'Position cost values cannot be negative.';
    end if;
  end loop;

  select count(*) into position_count
  from (
    select upper(btrim(value ->> 'ticker')), upper(btrim(value ->> 'side'))
    from jsonb_array_elements(p_positions)
    group by 1, 2
    having count(*) > 1
  ) duplicates;
  if position_count > 0 then
    raise exception 'Duplicate ticker and side combinations are not allowed.';
  end if;

  select coalesce(jsonb_agg(jsonb_build_object(
    'ticker', ticker, 'side', direction, 'quantity', quantity,
    'average_price', average_price, 'exact_cost_basis', exact_cost_basis,
    'source', source
  ) order by ticker, direction), '[]'::jsonb)
  into prior_positions
  from public.positions
  where user_id = (select auth.uid()) and account_id = selected_account.id and status = 'OPEN';

  select * into prior_snapshot
  from public.portfolio_snapshots
  where user_id = (select auth.uid()) and account_id = selected_account.id
  order by portfolio_version desc nulls last, created_at desc
  limit 1;

  insert into public.portfolio_snapshots (
    user_id, account_id, as_of, cash, portfolio_value, long_exposure,
    short_exposure, unrealized_pnl, positions_snapshot, warnings, portfolio_version, snapshot_cause, replacement_backup
  ) values (
    (select auth.uid()), selected_account.id, selected_account.snapshot_as_of, selected_account.cash,
    prior_snapshot.portfolio_value, prior_snapshot.long_exposure,
    prior_snapshot.short_exposure, prior_snapshot.unrealized_pnl,
    prior_positions, jsonb_build_array('Backup created before account snapshot replacement.'),
    selected_account.portfolio_version, p_snapshot_cause, true
  );

  update public.plans
  set status = 'STALE', stale_at = timezone('utc', now()),
      stale_reason = 'Portfolio account snapshot was updated.'
  where user_id = (select auth.uid()) and account_id = selected_account.id and status = 'CURRENT';

  update public.positions
  set status = 'REPLACED', replaced_at = clock_timestamp()
  where user_id = (select auth.uid()) and account_id = selected_account.id and status = 'OPEN';

  insert into public.positions (
    user_id, account_id, ticker, direction, quantity, average_price,
    exact_cost_basis, status, source
  )
  select
    (select auth.uid()), selected_account.id,
    upper(btrim(value ->> 'ticker')), upper(btrim(value ->> 'side')),
    (value ->> 'quantity')::numeric,
    nullif(value ->> 'average_price', '')::numeric,
    nullif(value ->> 'exact_cost_basis', '')::numeric,
    'OPEN', 'ACCOUNT_SNAPSHOT'
  from jsonb_array_elements(p_positions);

  update public.competition_accounts
  set name = btrim(p_name), starting_capital = p_starting_capital,
      cash = p_cash, snapshot_as_of = p_snapshot_as_of,
      portfolio_version = portfolio_version + 1
  where id = selected_account.id and user_id = (select auth.uid());

  insert into public.portfolio_snapshots (
    user_id, account_id, as_of, cash, portfolio_value, long_exposure,
    short_exposure, unrealized_pnl, positions_snapshot, warnings, portfolio_version, snapshot_cause, replacement_backup
  ) values (
    (select auth.uid()), selected_account.id, p_snapshot_as_of, p_cash,
    case when jsonb_array_length(p_positions) = 0 then p_cash else null end,
    case when jsonb_array_length(p_positions) = 0 then 0 else null end,
    case when jsonb_array_length(p_positions) = 0 then 0 else null end,
    null, p_positions,
    case when jsonb_array_length(p_positions) = 0 then '[]'::jsonb
         else jsonb_build_array('Current prices are required before portfolio value and P&L can be calculated.') end,
    selected_account.portfolio_version + 1, p_snapshot_cause, false
  );

  return selected_account.id;
end;
$$;

revoke all on function public.update_competition_account_snapshot(text,numeric,numeric,timestamptz,jsonb,bigint,text) from public, anon, service_role;
grant execute on function public.update_competition_account_snapshot(text,numeric,numeric,timestamptz,jsonb,bigint,text) to authenticated;

-- Existing callers identify a replacement but do not declare how the draft was made.
create or replace function public.update_competition_account_snapshot(
  p_name text, p_starting_capital numeric, p_cash numeric, p_snapshot_as_of timestamptz,
  p_positions jsonb, p_expected_portfolio_version bigint
) returns uuid language sql security invoker set search_path = ''
return public.update_competition_account_snapshot(p_name, p_starting_capital, p_cash,
  p_snapshot_as_of, p_positions, p_expected_portfolio_version, 'SNAPSHOT_REPLACED');

create index plans_portfolio_history_page on public.plans (user_id, account_id, generated_at desc, id desc);

create or replace function public.get_account_plan_history(p_limit integer, p_start_plan_id uuid)
returns jsonb
language plpgsql
security invoker
stable
set search_path = ''
as $$
declare
  selected_account_id uuid;
  history_json jsonb;
  before_time timestamptz;
begin
  if p_limit is null or p_limit < 1 or p_limit > 50 then
    raise exception 'History limit must be between 1 and 50.';
  end if;
  select id into selected_account_id from public.competition_accounts
  where user_id = (select auth.uid()) and id = public.selected_portfolio_id();
  if selected_account_id is null then return '[]'::jsonb; end if;

  if p_start_plan_id is not null then
    select generated_at into before_time from public.plans
    where id = p_start_plan_id and account_id = selected_account_id and user_id = (select auth.uid());
    if not found then raise exception 'Journal cursor unavailable for this portfolio.'; end if;
  end if;

  select coalesce(jsonb_agg(jsonb_build_object(
    'id', p.id, 'generated_at', p.generated_at, 'market_as_of', p.market_as_of,
    'portfolio_version', p.portfolio_version, 'strategy', p.strategy_name,
    'status', p.status, 'invalidated_at', p.invalidated_at, 'stale_reason', p.stale_reason, 'summary', p.summary, 'warnings', p.warnings,
    'cash_at_generation', p.portfolio_snapshot -> 'cash',
    'recommendations', coalesce((
      select jsonb_agg(jsonb_build_object(
        'id', r.id, 'ticker', r.ticker, 'action', r.recommended_action, 'signal', r.signal,
        'score', r.score, 'reason', r.reason, 'rank', r.rank, 'status', r.status
      ) order by r.rank, r.id)
      from public.recommendations r
      where r.user_id = (select auth.uid()) and r.plan_id = p.id
    ), '[]'::jsonb)
  ) order by p.generated_at desc, p.id desc), '[]'::jsonb) into history_json
  from (
    select id, generated_at, market_as_of, portfolio_version, strategy_name,
           status, invalidated_at, stale_reason, summary, warnings, portfolio_snapshot
    from public.plans
    where user_id = (select auth.uid()) and account_id = selected_account_id
      and (p_start_plan_id is null or (generated_at, id) <= (before_time, p_start_plan_id))
    order by generated_at desc, id desc limit p_limit
  ) p;
  return history_json;
end;
$$;

revoke all on function public.get_account_plan_history(integer,uuid) from public, anon, service_role;
grant execute on function public.get_account_plan_history(integer,uuid) to authenticated;

create or replace function public.get_account_plan_history(p_limit integer default 20)
returns jsonb language sql stable security invoker set search_path = ''
return public.get_account_plan_history(p_limit, null::uuid);

commit;
