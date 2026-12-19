-- =====================================================================================
-- Mainboard IPO Model Research Score - Supabase PostgreSQL schema (model_v1.0)
-- Run once in the Supabase SQL editor (or `psql -f db/schema.sql`).
--   * Mainboard only: the board enum has a single value, so SME rows cannot be inserted.
--   * No GMP anywhere: there is no column for it, by design.
--   * FINAL_D3_1515 verdicts are immutable (trigger) and tamper-evident: the stored
--     sha256_hash must equal sha256(hashed_payload) (CHECK constraint, built-in sha256()).
--   * heartbeat_log receives a real INSERT from GitHub Actions daily, which keeps the
--     free-tier project from pausing after 7 days of inactivity.
--   * The mobile app reads via Supabase REST with the anon key + user JWT; RLS limits reads
--     to the <=15 emails in allowed_testers. All writes use the service-role key (GitHub
--     Actions secret), which bypasses RLS. Never ship the service-role key in the APK.
-- =====================================================================================

begin;

-- ------------------------------------------------------------------------------ enums
do $$ begin create type public.board_t as enum ('MAINBOARD'); exception when duplicate_object then null; end $$;
do $$ begin create type public.route_t as enum ('REG_6_1', 'REG_6_2'); exception when duplicate_object then null; end $$;
do $$ begin create type public.sector_class_t as enum ('NON_FINANCIAL', 'BFSI'); exception when duplicate_object then null; end $$;
do $$ begin create type public.ipo_status_t as enum ('UPCOMING', 'OPEN', 'CLOSED', 'LISTED', 'WITHDRAWN'); exception when duplicate_object then null; end $$;
do $$ begin create type public.snapshot_t as enum ('PRELIM', 'FINAL_D3_1515'); exception when duplicate_object then null; end $$;
do $$ begin create type public.mode_t as enum ('DEFAULT', 'SNIPER'); exception when duplicate_object then null; end $$;
do $$ begin create type public.verdict_t as enum ('HIGH_CONFIDENCE_APPLY', 'NEUTRAL_SKIP', 'AVOID'); exception when duplicate_object then null; end $$;
do $$ begin create type public.sub_source_t as enum ('NSE', 'BSE', 'MANUAL', 'HISTORICAL'); exception when duplicate_object then null; end $$;
do $$ begin create type public.anchor_tier_t as enum ('T1', 'T2', 'T3', 'UNKNOWN'); exception when duplicate_object then null; end $$;

-- ------------------------------------------------------------------------- 1. ipos
create table if not exists public.ipos (
  id                 text primary key,                         -- e.g. 'SKYWAYS-2026'
  isin               text unique,
  nse_symbol         text,
  bse_code           text,
  company            text not null,
  board              public.board_t not null default 'MAINBOARD',
  route              public.route_t not null default 'REG_6_1',
  sector             text,
  sector_class       public.sector_class_t not null default 'NON_FINANCIAL',
  price_low          numeric(12,2) check (price_low > 0),
  price_high         numeric(12,2) not null check (price_high > 0),
  lot_size           integer check (lot_size > 0),
  issue_size_cr      numeric(14,2) check (issue_size_cr > 0),
  fresh_cr           numeric(14,2) check (fresh_cr >= 0),
  ofs_cr             numeric(14,2) check (ofs_cr >= 0),
  post_issue_shares  numeric(20,0) check (post_issue_shares > 0),
  open_date          date,
  close_date         date,
  listing_date       date,
  status             public.ipo_status_t not null default 'UPCOMING',
  abridged_url       text,
  rhp_url            text,
  created_at         timestamptz not null default now(),
  updated_at         timestamptz not null default now(),
  constraint price_band_order check (price_low is null or price_low <= price_high),
  constraint fresh_ofs_reconcile check (
    fresh_cr is null or ofs_cr is null or issue_size_cr is null
    or abs(fresh_cr + ofs_cr - issue_size_cr) <= 0.02 * issue_size_cr + 0.01),
  constraint dates_order check (close_date is null or open_date is null or close_date >= open_date)
);
create index if not exists ipos_status_idx on public.ipos (status, close_date);

-- ----------------------------------------------- 2. document extractions (raw + cited)
create table if not exists public.rhp_extractions (
  id              bigserial primary key,
  ipo_id          text not null references public.ipos(id) on delete cascade,
  doc_type        text not null check (doc_type in ('ABRIDGED', 'RHP_SECTIONS', 'ANCHOR_NOTICE')),
  doc_url         text,
  doc_sha256      char(64) not null check (doc_sha256 ~ '^[0-9a-f]{64}$'),
  fundamentals    jsonb,            -- ipo_engine.models.Fundamentals (raw numbers + citations)
  valuation       jsonb,            -- ipo_engine.models.Valuation (peer raw EPS/LTP etc.)
  citations       jsonb not null default '{}'::jsonb,   -- field -> page number
  needs_review    text[] not null default '{}',
  llm_provider    text check (llm_provider in ('gemini', 'groq', 'openrouter', 'none')),
  llm_model       text,
  parser_version  text not null,
  extracted_at    timestamptz not null default now(),
  unique (ipo_id, doc_type, doc_sha256)
);

-- ------------------------------------------------------------------ 3. anchor book
create table if not exists public.anchor_books (
  ipo_id              text primary key references public.ipos(id) on delete cascade,
  has_anchor_portion  boolean not null default true,
  anchor_price        numeric(12,2) check (anchor_price > 0),
  total_cr            numeric(14,2) check (total_cr >= 0),
  notice_url          text,
  published_at        timestamptz
);
create table if not exists public.anchor_entries (
  id          bigserial primary key,
  ipo_id      text not null references public.anchor_books(ipo_id) on delete cascade,
  name        text not null,
  amount_cr   numeric(14,2) not null check (amount_cr > 0),
  category    text not null check (category in ('MF','INSURER','PENSION','FPI','SOVEREIGN','AIF','BANK','BODY_CORPORATE','OTHER')),
  tier        public.anchor_tier_t not null,
  family      text not null
);
create index if not exists anchor_entries_ipo_idx on public.anchor_entries (ipo_id);

-- ------------------------------------------------------- 4. subscription snapshots
create table if not exists public.subscription_snapshots (
  id                  bigserial primary key,
  ipo_id              text not null references public.ipos(id) on delete cascade,
  captured_at         timestamptz not null,
  source              public.sub_source_t not null,
  qib_x               numeric(10,2) not null check (qib_x >= 0),   -- ex-anchor
  nii_x               numeric(10,2) check (nii_x >= 0),
  bnii_x              numeric(10,2) check (bnii_x >= 0),
  snii_x              numeric(10,2) check (snii_x >= 0),
  retail_x            numeric(10,2) check (retail_x >= 0),
  total_x             numeric(10,2) not null check (total_x >= 0),
  app_count           bigint check (app_count >= 0),
  raw_payload_sha256  char(64),
  entered_by          text not null default 'poller',               -- 'poller' | 'manual:<email>'
  created_at          timestamptz not null default now(),
  unique (ipo_id, captured_at, source)
);
create index if not exists sub_snaps_ipo_time_idx on public.subscription_snapshots (ipo_id, captured_at desc);

-- ---------------------------------------------------------------- 5. macro regime
create table if not exists public.macro_regime_daily (
  as_of                  date primary key,                 -- T-1 close used for decisions on T
  nifty_close            numeric(12,2),
  nifty_dma50            numeric(12,2),
  nifty_dma200           numeric(12,2),
  nifty_5d_ret_pct       numeric(8,3),
  india_vix              numeric(8,3),
  midcap150_20d_ret_pct  numeric(8,3),
  trailing_hit_rate      numeric(5,4) check (trailing_hit_rate between 0 and 1),
  trailing_n             integer not null default 0,
  regime                 text check (regime in ('GREEN', 'AMBER', 'RED', 'UNKNOWN')),
  created_at             timestamptz not null default now()
);

-- ------------------------------------------------------ 6. verdicts (frozen + hashed)
create table if not exists public.score_verdicts (
  id                  bigserial primary key,
  ipo_id              text not null references public.ipos(id),
  model_version       text not null,
  mode                public.mode_t not null,
  snapshot_type       public.snapshot_t not null,
  decision_at         timestamptz not null,
  p_subscription      numeric(6,2) not null,
  p_valuation         numeric(6,2) not null,
  p_anchor            numeric(6,2) not null,
  p_fundamentals      numeric(6,2) not null,
  p_macro             numeric(6,2) not null,
  divergence_penalty  numeric(5,2) not null default 0,
  total_score         numeric(6,2) not null check (total_score between 0 and 100),
  regime              text not null,
  vetoes              jsonb not null default '[]'::jsonb,
  gates_failed        jsonb not null default '[]'::jsonb,
  verdict             public.verdict_t not null,
  input_json          jsonb not null,               -- full EngineInput, for re-scoring
  result_json         jsonb not null,               -- full ScoreResult, for the app
  hashed_payload      text not null,                -- exact canonical JSON that was hashed
  input_hash          char(64) not null check (input_hash ~ '^[0-9a-f]{64}$'),
  config_hash         char(64) not null check (config_hash ~ '^[0-9a-f]{64}$'),
  sha256_hash         char(64) not null unique check (sha256_hash ~ '^[0-9a-f]{64}$'),
  created_at          timestamptz not null default now(),
  constraint hash_matches_payload check (sha256_hash = encode(sha256(convert_to(hashed_payload, 'UTF8')), 'hex')),
  constraint final_not_before_1515 check (
    snapshot_type <> 'FINAL_D3_1515'
    or (decision_at at time zone 'Asia/Kolkata')::time >= time '15:15'),
  constraint vetoed_means_avoid check (jsonb_array_length(vetoes) = 0 or verdict = 'AVOID')
);
create unique index if not exists score_verdicts_one_final
  on public.score_verdicts (ipo_id, model_version, mode) where snapshot_type = 'FINAL_D3_1515';
create index if not exists score_verdicts_ipo_idx on public.score_verdicts (ipo_id, decision_at desc);

create or replace function public.forbid_final_verdict_changes() returns trigger
language plpgsql as $$
begin
  if old.snapshot_type = 'FINAL_D3_1515' then
    raise exception 'score_verdicts id=% (%): FINAL_D3_1515 verdicts are immutable', old.id, old.ipo_id
      using errcode = 'P0001';
  end if;
  if tg_op = 'DELETE' then return old; end if;
  return new;
end $$;

create or replace function public.forbid_truncate() returns trigger
language plpgsql as $$
begin
  raise exception '% cannot be truncated (audit ledger)', tg_table_name using errcode = 'P0001';
end $$;

drop trigger if exists trg_verdicts_immutable on public.score_verdicts;
create trigger trg_verdicts_immutable before update or delete on public.score_verdicts
  for each row execute function public.forbid_final_verdict_changes();
drop trigger if exists trg_verdicts_no_truncate on public.score_verdicts;
create trigger trg_verdicts_no_truncate before truncate on public.score_verdicts
  for each statement execute function public.forbid_truncate();

-- ---------------------------------------------------------------- 7. listing outcomes
create table if not exists public.listing_outcomes (
  ipo_id          text primary key references public.ipos(id),
  listing_date    date not null,
  issue_price     numeric(12,2) not null check (issue_price > 0),
  listing_open    numeric(12,2) not null check (listing_open > 0),   -- SPOS equilibrium open
  listing_close   numeric(12,2) check (listing_close > 0),
  open_gain_pct   numeric(9,4) generated always as (round(100 * (listing_open / issue_price - 1), 4)) stored,
  close_gain_pct  numeric(9,4) generated always as (round(100 * (listing_close / issue_price - 1), 4)) stored,
  hit_open        boolean generated always as (listing_open >= issue_price) stored,           -- primary label
  hit_friction    boolean generated always as (listing_open >= issue_price * 1.015) stored,   -- +1.5% costs
  source          text not null check (source in ('NSE_BHAVCOPY', 'BSE_BHAVCOPY', 'MANUAL')),
  recorded_at     timestamptz not null default now()
);

-- -------------------------------------------------- 8. heartbeat (anti-pause, 7 days)
create table if not exists public.heartbeat_log (
  id       bigserial primary key,
  ping_at  timestamptz not null default now(),
  source   text not null default 'github-actions',
  run_id   text,
  note     text
);
create or replace function public.prune_heartbeats(keep_days integer default 90) returns integer
language sql as $$
  with d as (delete from public.heartbeat_log where ping_at < now() - make_interval(days => keep_days) returning 1)
  select count(*)::int from d;
$$;

-- --------------------------------------------------------- 9. testers + device tokens
create table if not exists public.allowed_testers (
  email     text primary key check (email = lower(email) and position('@' in email) > 1),
  active    boolean not null default true,
  added_at  timestamptz not null default now(),
  acknowledged_disclaimer_at timestamptz
);
create or replace function public.enforce_tester_cap() returns trigger
language plpgsql as $$
begin
  if (select count(*) from public.allowed_testers where active) > 15 then
    raise exception 'allowed_testers: at most 15 active testers (invite-only trial)' using errcode = 'P0001';
  end if;
  return null;
end $$;
drop trigger if exists trg_tester_cap on public.allowed_testers;
create constraint trigger trg_tester_cap after insert or update on public.allowed_testers
  deferrable initially immediate for each row execute function public.enforce_tester_cap();

create table if not exists public.device_tokens (
  id          bigserial primary key,
  user_id     uuid not null,                      -- auth.users.id
  fcm_token   text not null unique,
  platform    text not null default 'android' check (platform in ('android', 'ios')),
  created_at  timestamptz not null default now(),
  last_seen   timestamptz not null default now()
);

-- ------------------------------------------------------------- 10. tracker views
create or replace view public.v_final_ledger with (security_invoker = true) as
select v.ipo_id, i.company, v.mode, v.model_version, v.decision_at, v.total_score, v.verdict, v.vetoes,
       v.sha256_hash, o.listing_date, o.open_gain_pct, o.close_gain_pct, o.hit_open, o.hit_friction
from public.score_verdicts v
join public.ipos i on i.id = v.ipo_id
left join public.listing_outcomes o on o.ipo_id = v.ipo_id
where v.snapshot_type = 'FINAL_D3_1515';

-- Live precision of APPLY signals with a Wilson 95% interval (z = 1.96), per mode/version.
create or replace view public.v_live_precision with (security_invoker = true) as
with s as (
  select mode, model_version,
         count(*) filter (where verdict = 'HIGH_CONFIDENCE_APPLY' and hit_open is not null) as n_apply,
         count(*) filter (where verdict = 'HIGH_CONFIDENCE_APPLY' and hit_open) as tp,
         count(*) filter (where verdict <> 'HIGH_CONFIDENCE_APPLY' and hit_open = false) as tn,
         count(*) filter (where verdict = 'HIGH_CONFIDENCE_APPLY' and hit_open = false) as fp,
         count(*) filter (where hit_open is not null) as n_listed,
         min(open_gain_pct) filter (where verdict = 'HIGH_CONFIDENCE_APPLY') as worst_apply_open_pct
  from public.v_final_ledger group by mode, model_version
)
select mode, model_version, n_listed, n_apply, tp, fp,
       round(tp::numeric / nullif(n_apply, 0), 4) as precision,
       round(((tp::numeric / nullif(n_apply,0)) + 1.9208 / n_apply
              - 1.96 * sqrt((tp::numeric / nullif(n_apply,0)) * (1 - tp::numeric / nullif(n_apply,0)) / n_apply
                            + 0.9604 / (n_apply::numeric * n_apply))) / (1 + 3.8416 / n_apply), 4) as wilson_lo,
       round(((tp::numeric / nullif(n_apply,0)) + 1.9208 / n_apply
              + 1.96 * sqrt((tp::numeric / nullif(n_apply,0)) * (1 - tp::numeric / nullif(n_apply,0)) / n_apply
                            + 0.9604 / (n_apply::numeric * n_apply))) / (1 + 3.8416 / n_apply), 4) as wilson_hi,
       round(fp::numeric / nullif(fp + tn, 0), 4) as false_positive_rate,
       worst_apply_open_pct
from s;

-- ------------------------------------------------------------------ 11. RLS
create or replace function public.is_tester() returns boolean
language sql stable security definer set search_path = public as $$
  select exists (
    select 1 from public.allowed_testers t
    where t.active and t.email = lower(coalesce(auth.jwt() ->> 'email', ''))
  );
$$;
revoke all on function public.is_tester() from public;
grant execute on function public.is_tester() to authenticated;

alter table public.ipos                   enable row level security;
alter table public.rhp_extractions        enable row level security;
alter table public.anchor_books           enable row level security;
alter table public.anchor_entries         enable row level security;
alter table public.subscription_snapshots enable row level security;
alter table public.macro_regime_daily     enable row level security;
alter table public.score_verdicts         enable row level security;
alter table public.listing_outcomes       enable row level security;
alter table public.heartbeat_log          enable row level security;
alter table public.allowed_testers        enable row level security;
alter table public.device_tokens          enable row level security;

do $$
declare t text;
begin
  foreach t in array array['ipos','rhp_extractions','anchor_books','anchor_entries','subscription_snapshots',
                           'macro_regime_daily','score_verdicts','listing_outcomes'] loop
    execute format('drop policy if exists tester_read on public.%I', t);
    execute format('create policy tester_read on public.%I for select to authenticated using (public.is_tester())', t);
    execute format('revoke all on public.%I from anon', t);
    execute format('revoke insert, update, delete, truncate on public.%I from authenticated', t);
    execute format('grant select on public.%I to authenticated', t);
  end loop;
end $$;

-- testers may manage only their own push tokens
drop policy if exists own_tokens on public.device_tokens;
create policy own_tokens on public.device_tokens for all to authenticated
  using (user_id = auth.uid() and public.is_tester())
  with check (user_id = auth.uid() and public.is_tester());
revoke all on public.device_tokens from anon;
grant select, insert, update, delete on public.device_tokens to authenticated;
grant usage, select on sequence public.device_tokens_id_seq to authenticated;

-- heartbeat_log and allowed_testers: no client access at all (service role only)
revoke all on public.heartbeat_log, public.allowed_testers from anon, authenticated;

revoke all on public.v_final_ledger, public.v_live_precision from anon;
grant select on public.v_final_ledger, public.v_live_precision to authenticated;

commit;
